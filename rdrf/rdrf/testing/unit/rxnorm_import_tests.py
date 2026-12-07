import os
import tempfile
import zipfile
from datetime import date
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormImport,
    RxNormRelease,
    RxNormSearchName,
)
from rdrf.services.rxnorm_import import RxNormImportError, import_archive


def rrf_row(rxcui, rxaui, tty, name, sab="RXNORM", language="ENG", status="N"):
    fields = [
        rxcui,
        language,
        "",
        "",
        "",
        "",
        "",
        rxaui,
        "",
        "",
        "",
        sab,
        tty,
        "",
        name,
        "",
        status,
        "",
    ]
    return "|".join(fields) + "|"


def make_archive(rows):
    temporary_directory = tempfile.TemporaryDirectory()
    path = os.path.join(temporary_directory.name, "rxnorm.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "RxNorm_full_11022026/rrf/RXNCONSO.RRF",
            "\r\n".join(rows),
        )
        archive.writestr(
            "RxNorm_full_11022026/prescribe/rrf/RXNCONSO.RRF",
            "not the full-release dataset",
        )
    return temporary_directory, path


class RxNormImportTests(TestCase):
    def setUp(self):
        self.metadata = {
            "source_identifier": "2026-11-02",
            "source_date": date(2026, 11, 2),
            "identity_source": "test fixture",
            "identity_parsing_rule": "test metadata",
        }

    def _import_record(self):
        return RxNormImport.objects.create(
            mode=RxNormImport.Mode.FULL_REBUILD,
            status=RxNormImport.Status.RUNNING,
        )

    def test_import_stages_canonical_names_and_aliases_before_activation(self):
        temporary_directory, path = make_archive(
            [
                rrf_row("123", "456", "SY", "Clobazam"),
                rrf_row("123", "123", "IN", "clobazam"),
                rrf_row("999", "999", "IN", "suppressed", status="O"),
                rrf_row("888", "888", "IN", "other source", sab="MTHSPL"),
            ]
        )
        self.addCleanup(temporary_directory.cleanup)
        import_record = self._import_record()

        release = import_archive(
            path,
            "a" * 64,
            self.metadata,
            import_record,
        )

        self.assertEqual(release.status, RxNormRelease.Status.ACTIVE)
        self.assertEqual(release.concepts.count(), 1)
        self.assertEqual(release.search_names.count(), 2)
        self.assertEqual(
            release.search_names.get(rxaui="456").normalized_name,
            "clobazam",
        )
        self.assertEqual(
            RxNormActiveRelease.objects.get(pk=1).release_id, release.pk
        )
        self.assertEqual(import_record.status, RxNormImport.Status.SUCCEEDED)

    def test_invalid_archive_preserves_active_release(self):
        good_directory, good_path = make_archive(
            [rrf_row("123", "123", "IN", "clobazam")]
        )
        self.addCleanup(good_directory.cleanup)
        active_release = import_archive(
            good_path,
            "a" * 64,
            self.metadata,
            self._import_record(),
        )

        bad_directory, bad_path = make_archive(["not an RRF row"])
        self.addCleanup(bad_directory.cleanup)
        invalid_metadata = {
            **self.metadata,
            "source_identifier": "2026-11-02-invalid",
        }
        failed_import = self._import_record()
        with self.assertRaises(RxNormImportError):
            import_archive(
                bad_path,
                "b" * 64,
                invalid_metadata,
                failed_import,
            )

        self.assertEqual(
            RxNormActiveRelease.objects.get(pk=1).release_id,
            active_release.pk,
        )
        self.assertEqual(failed_import.status, RxNormImport.Status.FAILED)
        self.assertIn("line 1", failed_import.error_summary)
        failed_release = RxNormRelease.objects.get(
            source_identifier="2026-11-02-invalid"
        )
        self.assertEqual(failed_release.status, RxNormRelease.Status.FAILED)
        self.assertFalse(
            RxNormConcept.objects.filter(release=failed_release).exists()
        )
        self.assertFalse(
            RxNormSearchName.objects.filter(release=failed_release).exists()
        )

    def test_management_command_imports_an_operator_supplied_zip(self):
        temporary_directory, path = make_archive(
            [rrf_row("123", "123", "IN", "clobazam")]
        )
        self.addCleanup(temporary_directory.cleanup)
        import_record = RxNormImport.objects.create(
            mode=RxNormImport.Mode.FULL_REBUILD,
            status=RxNormImport.Status.PENDING,
        )

        call_command(
            "import_rxnorm",
            "--import-id",
            str(import_record.pk),
            "--file",
            path,
            "--release-id",
            "2026-11-02",
            "--release-date",
            "2026-11-02",
            stdout=StringIO(),
        )
        call_command(
            "import_rxnorm",
            "--file",
            path,
            "--release-id",
            "2026-11-02",
            "--release-date",
            "2026-11-02",
            stdout=StringIO(),
        )

        release = RxNormRelease.objects.get(source_identifier="2026-11-02")
        self.assertEqual(release.status, RxNormRelease.Status.ACTIVE)
        self.assertEqual(
            RxNormRelease.objects.filter(
                source_identifier="2026-11-02"
            ).count(),
            1,
        )
        imports = RxNormImport.objects.filter(release=release)
        self.assertEqual(imports.count(), 2)
        self.assertTrue(
            all(
                item.status == RxNormImport.Status.SUCCEEDED for item in imports
            )
        )

        changed_directory, changed_path = make_archive(
            [rrf_row("123", "123", "IN", "renamed name")]
        )
        self.addCleanup(changed_directory.cleanup)
        with self.assertRaises(CommandError):
            call_command(
                "import_rxnorm",
                "--file",
                changed_path,
                "--release-id",
                "2026-11-02",
                "--release-date",
                "2026-11-02",
                stdout=StringIO(),
            )
        self.assertEqual(
            RxNormActiveRelease.objects.get(pk=1).release_id, release.pk
        )
        self.assertIn(
            "checksum differs",
            RxNormImport.objects.order_by("-pk").first().error_summary,
        )
