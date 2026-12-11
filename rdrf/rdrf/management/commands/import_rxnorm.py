import logging
import os
import tempfile
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, router, transaction
from django.utils import timezone

from rdrf.models.rxnorm import RxNormActiveRelease, RxNormImport, RxNormRelease
from rdrf.services.rxnorm_import import (
    RxNormImportBusyError,
    RxNormImportError,
    discover_current_release,
    download_release,
    import_archive,
    rxnorm_import_lock,
    select_import_mode,
    sha256_file,
)

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Download, stage, validate, and activate a full monthly RxNorm release"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--import-id",
            type=int,
            help="Resume a pending RxNorm import record created by the admin UI.",
        )
        parser.add_argument(
            "--file",
            help="Import a locally supplied full-release ZIP instead of downloading.",
        )
        parser.add_argument(
            "--release-id",
            help="Verified release identifier required with --file (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--release-date",
            help="Verified release date required with --file (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--full-rebuild",
            action="store_true",
            help="Build and activate a fresh snapshot even if this release is active.",
        )

    def handle(self, *args, **options):
        database = router.db_for_write(RxNormImport)
        local_file = options["file"]
        if local_file and not (
            options["release_id"] and options["release_date"]
        ):
            raise CommandError(
                "--file requires --release-id and --release-date from trusted "
                "release metadata."
            )
        if not local_file and (
            options["release_id"] or options["release_date"]
        ):
            raise CommandError(
                "--release-id and --release-date are only valid with --file."
            )
        if local_file:
            try:
                release_date = date.fromisoformat(options["release_date"])
            except ValueError:
                raise CommandError(
                    "--release-date must be YYYY-MM-DD."
                ) from None
            metadata = {
                "source_identifier": options["release_id"],
                "source_date": release_date,
                "identity_source": "operator supplied",
                "identity_parsing_rule": (
                    "release identity and date explicitly supplied by operator"
                ),
                "filename": os.path.basename(local_file),
            }
        else:
            metadata = None

        import_record = None
        queued_import = None
        if options["import_id"] is not None:
            try:
                queued_import = RxNormImport.objects.using(database).get(
                    pk=options["import_id"]
                )
            except RxNormImport.DoesNotExist:
                raise CommandError(
                    "The pending RxNorm import does not exist."
                ) from None
            if queued_import.status != RxNormImport.Status.PENDING:
                raise CommandError("The RxNorm import is not pending.")

        try:
            if local_file and not os.path.isfile(local_file):
                raise RxNormImportError("The supplied ZIP file does not exist.")
            with rxnorm_import_lock(database):
                self._mark_abandoned_imports(database, options["import_id"])
                if queued_import:
                    import_record = self._claim_pending_import(
                        queued_import.pk, database
                    )
                else:
                    now = timezone.now()
                    import_record = RxNormImport.objects.using(database).create(
                        mode=RxNormImport.Mode.FULL_REBUILD,
                        status=RxNormImport.Status.RUNNING,
                        received_at=now,
                        started_at=now,
                    )
                if metadata is None:
                    metadata = discover_current_release()
                mode = select_import_mode(
                    database, force_rebuild=options["full_rebuild"]
                )
                import_record.mode = mode
                import_record.save(using=database, update_fields=["mode"])

                active = (
                    RxNormActiveRelease.objects.using(database)
                    .select_related("release")
                    .filter(pk=1)
                    .first()
                )
                if (
                    active
                    and not local_file
                    and active.release.source_identifier
                    == metadata["source_identifier"]
                    and mode == RxNormImport.Mode.RECONCILIATION
                ):
                    self._mark_skipped(import_record, active.release, database)
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"RxNorm {metadata['source_identifier']} is already active."
                        )
                    )
                    return

                if local_file:
                    archive_path = local_file
                    checksum = sha256_file(archive_path)
                    self._check_checksum_conflict(metadata, checksum, database)
                    if (
                        active
                        and mode == RxNormImport.Mode.RECONCILIATION
                        and active.release.source_identifier
                        == metadata["source_identifier"]
                        and active.release.checksum_sha256 == checksum
                    ):
                        self._mark_skipped(
                            import_record, active.release, database
                        )
                        self.stdout.write(
                            self.style.SUCCESS(
                                f"RxNorm {metadata['source_identifier']} "
                                "is already active."
                            )
                        )
                        return
                    release = self._import(
                        archive_path,
                        checksum,
                        metadata,
                        import_record,
                        database,
                    )
                else:
                    with tempfile.TemporaryDirectory(
                        prefix="rdrf-rxnorm-"
                    ) as temp_dir:
                        archive_path = os.path.join(
                            temp_dir, metadata["filename"]
                        )
                        checksum = download_release(
                            metadata,
                            os.environ.get("NLM_API_KEY"),
                            archive_path,
                        )
                        self._check_checksum_conflict(
                            metadata, checksum, database
                        )
                        release = self._import(
                            archive_path,
                            checksum,
                            metadata,
                            import_record,
                            database,
                        )
        except RxNormImportBusyError as exc:
            logger.warning(
                "RxNorm import %s could not start: %s", options["import_id"], exc
            )
            raise CommandError(str(exc)) from exc
        except RxNormImportError as exc:
            if import_record:
                self._fail(import_record, database, str(exc))
            if queued_import:
                self._fail_pending(queued_import, database, str(exc))
            raise CommandError(str(exc)) from None
        except CommandError:
            raise
        except Exception:
            logger.exception(
                "Unexpected RxNorm command failure for import %s.",
                import_record.pk if import_record else options["import_id"],
            )
            message = (
                "RxNorm import failed unexpectedly; "
                "inspect server-side diagnostics."
            )
            if import_record:
                self._fail(import_record, database, message)
            if queued_import:
                self._fail_pending(queued_import, database, message)
            raise CommandError(message) from None
        self.stdout.write(
            self.style.SUCCESS(
                f"Activated RxNorm {release.source_identifier} "
                f"(snapshot {release.pk})."
            )
        )

    def _import(self, path, checksum, metadata, import_record, database):
        try:
            return import_archive(
                path,
                checksum,
                metadata,
                import_record,
                database,
                progress_callback=lambda phase, count: self._report_progress(
                    phase, count, import_record, database
                ),
            )
        except RxNormImportError as exc:
            raise CommandError(str(exc)) from None

    def _report_progress(self, phase, count, import_record, database):
        import_record.counts = {"phase": phase, "staged": count}
        import_record.save(using=database, update_fields=["counts"])
        self.stdout.write(f"Staged {count:,} RxNorm {phase}.")

    def _claim_pending_import(self, import_id, database):
        with transaction.atomic(using=database):
            import_record = (
                RxNormImport.objects.using(database)
                .select_for_update()
                .get(pk=import_id)
            )
            if import_record.status != RxNormImport.Status.PENDING:
                raise CommandError("The RxNorm import is no longer pending.")
            import_record.status = RxNormImport.Status.RUNNING
            import_record.started_at = timezone.now()
            import_record.save(
                using=database,
                update_fields=["status", "started_at"],
            )
        return import_record

    def _mark_abandoned_imports(self, database, current_import_id):
        if connections[database].vendor != "postgresql":
            return
        RxNormImport.objects.using(database).filter(
            status=RxNormImport.Status.RUNNING
        ).exclude(pk=current_import_id).update(
            status=RxNormImport.Status.FAILED,
            completed_at=timezone.now(),
            error_summary="A previous import process ended before completion.",
        )

    def _fail_pending(self, import_record, database, message):
        RxNormImport.objects.using(database).filter(
            pk=import_record.pk,
            status=RxNormImport.Status.PENDING,
        ).update(
            status=RxNormImport.Status.FAILED,
            completed_at=timezone.now(),
            error_summary=message,
        )
        raise CommandError(message)

    def _mark_skipped(self, import_record, release, database):
        import_record.release = release
        import_record.status = RxNormImport.Status.SUCCEEDED
        import_record.completed_at = timezone.now()
        import_record.counts = {"skipped": "release already active"}
        import_record.save(
            using=database,
            update_fields=[
                "release",
                "status",
                "completed_at",
                "counts",
            ],
        )

    def _check_checksum_conflict(self, metadata, checksum, database):
        existing = RxNormRelease.objects.using(database).filter(
            source_identifier=metadata["source_identifier"]
        )
        if existing.exclude(checksum_sha256=checksum).exists():
            raise RxNormImportError(
                "The downloaded checksum differs from a stored snapshot for "
                "this release identifier."
            )

    def _fail(self, import_record, database, message):
        import_record.status = RxNormImport.Status.FAILED
        import_record.completed_at = timezone.now()
        import_record.error_summary = message
        import_record.save(
            using=database,
            update_fields=["status", "completed_at", "error_summary"],
        )
        raise CommandError(message)
