import hashlib
import io
import json
import logging
import os
import unicodedata
import zipfile
from contextlib import contextmanager
from datetime import date
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlparse

import requests
from dateutil.relativedelta import relativedelta
from django.db import IntegrityError, connections, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormImport,
    RxNormRelationship,
    RxNormRelease,
    RxNormSearchName,
)

RELEASES_URL = "https://uts-ws.nlm.nih.gov/releases"
DOWNLOAD_API_URL = "https://uts-ws.nlm.nih.gov/download"
RELEASE_TYPE = "RxNorm Full Monthly Release"
CANONICAL_TTYS = {"IN", "PIN", "MIN", "BN", "SCD", "SBD"}
GRAPH_TTYS = CANONICAL_TTYS | {"SCDC"}
ALIAS_TTYS = {"SY", "TMSY", "PSN"}
ALL_TTYS = CANONICAL_TTYS | ALIAS_TTYS
GRAPH_RELATIONSHIPS = {
    ("BN", "tradename_of", "IN"),
    ("BN", "has_precise_ingredient", "PIN"),
    ("MIN", "has_part", "IN"),
    ("MIN", "has_part", "PIN"),
    ("PIN", "form_of", "IN"),
    ("SCD", "has_ingredients", "MIN"),
    ("SCD", "consists_of", "SCDC"),
    ("SBD", "consists_of", "SCDC"),
    ("SBD", "has_ingredient", "BN"),
    ("SBD", "tradename_of", "SCD"),
    ("SCDC", "has_ingredient", "IN"),
    ("SCDC", "has_precise_ingredient", "PIN"),
}
MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_RRF_BYTES = 4 * 1024**3
MAX_TOTAL_UNCOMPRESSED_BYTES = 16 * 1024**3
BATCH_SIZE = 1000
ADVISORY_LOCK_ID = 0x52584E4F524D
RRF_FIELD_COUNT = 18
logger = logging.getLogger(__name__)


class RxNormImportError(Exception):
    pass


class RxNormImportBusyError(RxNormImportError):
    pass


def _parse_release_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise RxNormImportError(
            "NLM returned an invalid release date."
        ) from None


def discover_current_release(session=requests):
    try:
        response = session.get(
            RELEASES_URL,
            params={
                "releaseType": "rxnorm-full-monthly-release",
                "current": "true",
            },
            timeout=(10, 30),
        )
    except requests.RequestException:
        raise RxNormImportError(
            "Could not contact the NLM release API."
        ) from None
    if response.status_code != 200:
        raise RxNormImportError(
            f"NLM release API returned HTTP {response.status_code}."
        )
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        raise RxNormImportError(
            "NLM returned invalid release metadata."
        ) from None
    if not isinstance(payload, list):
        raise RxNormImportError("NLM returned an unexpected release response.")
    current_releases = [
        item
        for item in payload
        if isinstance(item, dict) and item.get("current") is True
    ]
    if len(current_releases) != 1:
        raise RxNormImportError(
            "NLM did not identify exactly one current full monthly release."
        )
    item = current_releases[0]
    if item.get("releaseType") != RELEASE_TYPE:
        raise RxNormImportError("NLM returned an unexpected release type.")
    release_id = item.get("releaseVersion")
    release_date = item.get("releaseDate")
    filename = item.get("fileName")
    download_url = item.get("downloadUrl")
    if not all(
        isinstance(value, str) and value
        for value in (
            release_id,
            release_date,
            filename,
            download_url,
        )
    ):
        raise RxNormImportError("NLM release metadata is incomplete.")
    if _parse_release_date(release_id) != _parse_release_date(release_date):
        raise RxNormImportError("NLM release identity and date do not match.")
    parsed_url = urlparse(download_url)
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != "download.nlm.nih.gov"
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.port not in (None, 443)
        or not parsed_url.path.startswith("/umls/kss/rxnorm/")
        or PurePosixPath(parsed_url.path).name != filename
    ):
        raise RxNormImportError("NLM returned an unexpected download URL.")
    return {
        "source_identifier": release_id,
        "source_date": _parse_release_date(release_date),
        "filename": filename,
        "download_url": download_url,
        "identity_source": "NLM release API",
        "identity_parsing_rule": (
            "releaseVersion and releaseDate from the current full monthly "
            "release API response"
        ),
    }


def download_release(
    metadata, api_key, destination, max_bytes=MAX_ARCHIVE_BYTES
):
    if not api_key:
        raise RxNormImportError("NLM_API_KEY is not configured.")
    try:
        response = requests.get(
            DOWNLOAD_API_URL,
            params={"url": metadata["download_url"], "apiKey": api_key},
            stream=True,
            allow_redirects=False,
            timeout=(10, 120),
        )
    except requests.RequestException:
        raise RxNormImportError(
            "Could not request the NLM release download."
        ) from None

    if response.is_redirect:
        target = urljoin(DOWNLOAD_API_URL, response.headers.get("Location", ""))
        parsed_target = urlparse(target)
        if (
            parsed_target.scheme != "https"
            or parsed_target.hostname != "download.nlm.nih.gov"
            or parsed_target.username is not None
            or parsed_target.password is not None
            or parsed_target.port not in (None, 443)
        ):
            response.close()
            raise RxNormImportError(
                "NLM returned an unexpected download redirect."
            )
        response.close()
        try:
            response = requests.get(
                target,
                stream=True,
                allow_redirects=False,
                timeout=(10, 120),
            )
        except requests.RequestException:
            raise RxNormImportError(
                "Could not fetch the NLM release archive."
            ) from None

    if response.status_code != 200:
        status = response.status_code
        response.close()
        raise RxNormImportError(f"NLM download failed with HTTP {status}.")

    digest = hashlib.sha256()
    size = 0
    try:
        with response, open(destination, "wb") as archive_file:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise RxNormImportError(
                        "NLM release archive exceeds the configured size limit."
                    )
                digest.update(chunk)
                archive_file.write(chunk)
    except requests.RequestException:
        raise RxNormImportError(
            "NLM release download was interrupted."
        ) from None
    if size == 0:
        raise RxNormImportError("NLM returned an empty release archive.")
    return digest.hexdigest()


def sha256_file(path):
    if os.path.getsize(path) > MAX_ARCHIVE_BYTES:
        raise RxNormImportError(
            "Release archive exceeds the configured size limit."
        )
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_rrf_member(archive, filename):
    members = []
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if ".." in path.parts or path.is_absolute():
            raise RxNormImportError("Archive contains an unsafe member path.")
        if (
            len(path.parts) >= 2
            and path.parts[-2:] == ("rrf", filename)
            and "prescribe" not in {part.lower() for part in path.parts}
        ):
            members.append(info)
    if len(members) != 1:
        raise RxNormImportError(
            f"Archive must contain exactly one full-release rrf/{filename}."
        )
    member = members[0]
    if member.file_size > MAX_RRF_BYTES:
        raise RxNormImportError(
            f"{filename} exceeds the configured size limit."
        )
    if member.file_size and not member.compress_size:
        raise RxNormImportError(f"{filename} has an invalid compression size.")
    if member.compress_size and member.file_size / member.compress_size > 1000:
        raise RxNormImportError(f"{filename} compression ratio is excessive.")
    return member


def find_rxnconso_member(archive):
    return _find_rrf_member(archive, "RXNCONSO.RRF")


def _check_release_directory(member, release_date):
    path = PurePosixPath(member.filename)
    if len(path.parts) < 3:
        return
    directory = path.parts[-3]
    expected = f"RxNorm_full_{release_date:%m%d%Y}"
    if directory.startswith("RxNorm_full_") and directory != expected:
        raise RxNormImportError(
            "Archive directory does not match the verified release identity."
        )


def _row_fields(line, member_name, line_number, field_count=RRF_FIELD_COUNT):
    if "\x00" in line:
        raise RxNormImportError(
            f"{member_name}, line {line_number}: NUL byte found."
        )
    row = line.rstrip("\r\n")
    if not row.endswith("|"):
        raise RxNormImportError(
            f"{member_name}, line {line_number}: missing trailing pipe."
        )
    fields = row[:-1].split("|")
    if len(fields) != field_count:
        raise RxNormImportError(
            f"{member_name}, line {line_number}: expected {field_count} fields, "
            f"found {len(fields)}."
        )
    return fields


def _selected(fields):
    return (
        fields[1] == "ENG"
        and fields[11] == "RXNORM"
        and fields[12] in ALL_TTYS
        and fields[16] in ("N", "O")
    )


def _normalized_name(name):
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _iter_rows(archive, member, field_count=RRF_FIELD_COUNT):
    try:
        with (
            archive.open(member) as binary_file,
            io.TextIOWrapper(
                binary_file, encoding="utf-8", errors="strict"
            ) as text,
        ):
            for line_number, line in enumerate(text, 1):
                yield (
                    line_number,
                    _row_fields(
                        line, member.filename, line_number, field_count
                    ),
                )
    except UnicodeDecodeError:
        raise RxNormImportError(
            f"{member.filename}: invalid UTF-8 data."
        ) from None
    except (OSError, EOFError, zipfile.BadZipFile):
        raise RxNormImportError(
            f"{member.filename}: archive data could not be read."
        ) from None


def _batches(items, size=BATCH_SIZE):
    batch = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def _stage_concepts(archive, member, release, database, progress_callback=None):
    counts = {tty: 0 for tty in sorted(GRAPH_TTYS)}
    staged_count = 0
    for suppression in ("N", "O"):
        for rows in _batches(
            fields
            for _, fields in _iter_rows(archive, member)
            if (
                fields[1] == "ENG"
                and fields[11] == "RXNORM"
                and fields[12] in GRAPH_TTYS
                and fields[16] == suppression
            )
        ):
            concepts = {}
            for fields in rows:
                rxcui, rxaui, name, tty = (
                    fields[0],
                    fields[7],
                    fields[14],
                    fields[12],
                )
                if not rxcui or not rxaui or not name:
                    raise RxNormImportError(
                        f"{member.filename}: selected canonical atom is missing "
                        "an identifier or name."
                    )
                if rxcui in concepts:
                    if suppression == "N":
                        raise RxNormImportError(
                            f"{member.filename}: conflicting canonical rows for RXCUI "
                            f"{rxcui}."
                        )
                    continue
                concepts[rxcui] = (name, tty)
            existing_ids = set(
                RxNormConcept.objects.using(database)
                .filter(release=release, rxcui__in=concepts)
                .values_list("rxcui", flat=True)
            )
            if existing_ids and suppression == "N":
                raise RxNormImportError(
                    f"{member.filename}: duplicate canonical RXCUI across rows."
                )
            for rxcui in existing_ids:
                del concepts[rxcui]
            try:
                RxNormConcept.objects.using(database).bulk_create(
                    [
                        RxNormConcept(
                            release=release,
                            rxcui=rxcui,
                            canonical_name=name,
                            tty=tty,
                            suppression=suppression,
                        )
                        for rxcui, (name, tty) in concepts.items()
                    ],
                    batch_size=BATCH_SIZE,
                )
            except IntegrityError:
                raise RxNormImportError(
                    f"{member.filename}: duplicate canonical RXCUI detected."
                ) from None
            for _, tty in concepts.values():
                counts[tty] += 1
            staged_count += len(concepts)
            if progress_callback:
                progress_callback("concepts", staged_count)
    return counts


def _stage_relationships(
    archive, member, release, database, progress_callback=None
):
    count = 0
    records_seen = 0
    for rows in _batches(
        (line_number, fields)
        for line_number, fields in _iter_rows(archive, member, field_count=16)
        if fields[10] == "RXNORM"
        and fields[14] in ("", "N")
        and fields[2] == fields[6] == "CUI"
        and fields[7] in {relation[1] for relation in GRAPH_RELATIONSHIPS}
    ):
        records_seen += len(rows)
        rxcuis = {fields[0] for _, fields in rows} | {
            fields[4] for _, fields in rows
        }
        concepts = {
            concept.rxcui: concept
            for concept in RxNormConcept.objects.using(database).filter(
                release=release, rxcui__in=rxcuis
            )
        }
        relationships = []
        for line_number, fields in rows:
            target = concepts.get(fields[0])
            source = concepts.get(fields[4])
            if source is None or target is None:
                continue
            if (source.tty, fields[7], target.tty) not in GRAPH_RELATIONSHIPS:
                continue
            if not fields[8]:
                raise RxNormImportError(
                    f"{member.filename}, line {line_number}: missing relationship identifier."
                )
            relationships.append(
                RxNormRelationship(
                    release=release,
                    source=source,
                    target=target,
                    rela=fields[7],
                    rui=fields[8],
                )
            )
        try:
            RxNormRelationship.objects.using(database).bulk_create(
                relationships, batch_size=BATCH_SIZE
            )
        except IntegrityError:
            raise RxNormImportError(
                f"{member.filename}: duplicate relationship identifier."
            ) from None
        count += len(relationships)
        if progress_callback:
            progress_callback("relationships", count)
    if not records_seen:
        raise RxNormImportError(
            f"{member.filename}: no eligible concept relationships found."
        )
    return count


def _stage_names(archive, member, release, database, progress_callback=None):
    counts = {tty: 0 for tty in sorted(ALL_TTYS)}
    staged_count = 0
    for rows in _batches(
        fields for _, fields in _iter_rows(archive, member) if _selected(fields)
    ):
        rxcuis = {fields[0] for fields in rows}
        concepts = dict(
            RxNormConcept.objects.using(database)
            .filter(release=release, rxcui__in=rxcuis, tty__in=CANONICAL_TTYS)
            .values_list("rxcui", "id")
        )
        names = []
        for fields in rows:
            rxcui, rxaui, name, tty = (
                fields[0],
                fields[7],
                fields[14],
                fields[12],
            )
            if not rxcui or not rxaui or not name:
                raise RxNormImportError(
                    f"{member.filename}: selected atom is missing an "
                    "identifier or name."
                )
            concept_id = concepts.get(rxcui)
            if concept_id is None:
                if tty in CANONICAL_TTYS:
                    raise RxNormImportError(
                        f"{member.filename}: canonical RXCUI {rxcui} "
                        "was not staged."
                    )
                continue
            names.append(
                RxNormSearchName(
                    release=release,
                    concept_id=concept_id,
                    rxaui=rxaui,
                    name=name,
                    tty=tty,
                    suppression=fields[16],
                    normalized_name=_normalized_name(name),
                )
            )
        if not names:
            continue
        rxauis = [item.rxaui for item in names]
        if (
            len(rxauis) != len(set(rxauis))
            or RxNormSearchName.objects.using(database)
            .filter(release=release, rxaui__in=rxauis)
            .exists()
        ):
            raise RxNormImportError(
                f"{member.filename}: duplicate RXAUI detected in selected atoms."
            )
        try:
            RxNormSearchName.objects.using(database).bulk_create(
                names, batch_size=BATCH_SIZE
            )
        except IntegrityError:
            raise RxNormImportError(
                f"{member.filename}: duplicate RXAUI detected in selected atoms."
            ) from None
        for item in names:
            counts[item.tty] += 1
        staged_count += len(names)
        if progress_callback:
            progress_callback("names", staged_count)
    return counts


def _activate_release(release, import_record, counts, database):
    now = timezone.now()
    with transaction.atomic(using=database):
        pointer = (
            RxNormActiveRelease.objects.using(database)
            .select_for_update()
            .filter(pk=1)
            .first()
        )
        if pointer:
            previous_release_id = pointer.release_id
            RxNormRelease.objects.using(database).filter(
                pk=previous_release_id
            ).update(status=RxNormRelease.Status.SUPERSEDED)
            pointer.release = release
            pointer.save(using=database, update_fields=["release"])
        else:
            RxNormActiveRelease.objects.using(database).create(
                id=1, release=release
            )
        release.status = RxNormRelease.Status.ACTIVE
        release.activated_at = now
        release.counts = counts
        release.save(
            using=database,
            update_fields=["status", "activated_at", "counts"],
        )
        import_record.counts = counts
        import_record.status = RxNormImport.Status.SUCCEEDED
        import_record.completed_at = now
        import_record.save(
            using=database,
            update_fields=["counts", "status", "completed_at"],
        )
        _prune_superseded_release_data(database, keep_release_id=release.pk)


def _prune_superseded_release_data(database, keep_release_id):
    superseded_ids = list(
        RxNormRelease.objects.using(database)
        .filter(status=RxNormRelease.Status.SUPERSEDED)
        .exclude(pk=keep_release_id)
        .filter(catalog_data_retained=True)
        .values_list("pk", flat=True)
    )
    if not superseded_ids:
        return
    RxNormSearchName.objects.using(database).filter(
        release_id__in=superseded_ids
    ).delete()
    RxNormConcept.objects.using(database).filter(
        release_id__in=superseded_ids
    ).delete()
    RxNormRelease.objects.using(database).filter(pk__in=superseded_ids).update(
        relationships_complete=False, catalog_data_retained=False
    )


def import_archive(
    path,
    checksum,
    metadata,
    import_record,
    database="default",
    progress_callback=None,
):
    release = None
    try:
        if os.path.getsize(path) > MAX_ARCHIVE_BYTES:
            raise RxNormImportError(
                "Release archive exceeds the configured size limit."
            )
        with zipfile.ZipFile(path) as archive:
            total_size = sum(info.file_size for info in archive.infolist())
            if total_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
                raise RxNormImportError(
                    "Archive exceeds the configured uncompressed size limit."
                )
            member = find_rxnconso_member(archive)
            relationship_member = _find_rrf_member(archive, "RXNREL.RRF")
            if (
                PurePosixPath(member.filename).parent
                != PurePosixPath(relationship_member.filename).parent
            ):
                raise RxNormImportError(
                    "RxNorm RRF files must belong to the same release."
                )
            _check_release_directory(member, metadata["source_date"])
            try:
                if archive.testzip() is not None:
                    raise RxNormImportError(
                        "Archive contains a corrupt member."
                    )
            except (OSError, EOFError, zipfile.BadZipFile):
                raise RxNormImportError("Release archive is corrupt.") from None

            release = RxNormRelease.objects.using(database).create(
                source_identifier=metadata["source_identifier"],
                source_date=metadata["source_date"],
                identity_source=metadata["identity_source"],
                identity_parsing_rule=metadata["identity_parsing_rule"],
                checksum_sha256=checksum,
                status=RxNormRelease.Status.STAGING,
            )
            import_record.release = release
            import_record.save(using=database, update_fields=["release"])
            concept_counts = _stage_concepts(
                archive, member, release, database, progress_callback
            )
            if not RxNormConcept.objects.using(database).filter(
                release=release, tty__in=CANONICAL_TTYS, suppression="N"
            ).exists():
                raise RxNormImportError(
                    "RXNCONSO.RRF contains no eligible active RxNorm concepts."
                )
            name_counts = _stage_names(
                archive, member, release, database, progress_callback
            )
            canonical_names = RxNormSearchName.objects.using(database).filter(
                release=release,
                concept_id=OuterRef("pk"),
                name=OuterRef("canonical_name"),
                tty=OuterRef("tty"),
                suppression=OuterRef("suppression"),
            )
            if RxNormConcept.objects.using(database).filter(
                release=release, tty__in=CANONICAL_TTYS
            ).filter(~Exists(canonical_names)).exists():
                raise RxNormImportError(
                    "Staged search names do not contain a canonical name "
                    "for every concept."
                )
            relationship_count = _stage_relationships(
                archive,
                relationship_member,
                release,
                database,
                progress_callback,
            )
            counts = {
                "concepts_by_tty": concept_counts,
                "names_by_tty": name_counts,
                "concept_count": sum(concept_counts.values()),
                "name_count": sum(name_counts.values()),
                "relationship_count": relationship_count,
            }
            RxNormRelease.objects.using(database).filter(pk=release.pk).update(
                status=RxNormRelease.Status.READY, relationships_complete=True
            )
            release.relationships_complete = True
            _activate_release(release, import_record, counts, database)
            return release
    except (zipfile.BadZipFile, OSError):
        error = RxNormImportError("Release archive could not be read.")
    except RxNormImportError as exc:
        error = exc
    except Exception:
        logger.exception(
            "Unexpected RxNorm import error for import %s.", import_record.pk
        )
        error = RxNormImportError(
            "RxNorm import failed unexpectedly; inspect server-side diagnostics."
        )

    if release is not None:
        RxNormSearchName.objects.using(database).filter(
            release=release
        ).delete()
        RxNormConcept.objects.using(database).filter(release=release).delete()
        RxNormRelease.objects.using(database).filter(pk=release.pk).update(
            status=RxNormRelease.Status.FAILED
        )
    import_record.status = RxNormImport.Status.FAILED
    import_record.completed_at = timezone.now()
    import_record.error_summary = str(error)
    import_record.save(
        using=database,
        update_fields=["status", "completed_at", "error_summary"],
    )
    raise error


@contextmanager
def rxnorm_import_lock(database="default"):
    connection = connections[database]
    if connection.vendor != "postgresql":
        yield
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [ADVISORY_LOCK_ID])
        acquired = cursor.fetchone()[0]
    if not acquired:
        raise RxNormImportBusyError("Another RxNorm import is already running.")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [ADVISORY_LOCK_ID])


def reconcile_abandoned_import(import_id, database="default"):
    if connections[database].vendor != "postgresql":
        raise RxNormImportError("Recovery requires PostgreSQL advisory locking.")
    with rxnorm_import_lock(database), transaction.atomic(using=database):
        updated = RxNormImport.objects.using(database).filter(
            pk=import_id,
            status__in=[RxNormImport.Status.PENDING, RxNormImport.Status.RUNNING],
        ).update(
            status=RxNormImport.Status.FAILED,
            completed_at=timezone.now(),
            error_summary="Marked abandoned by an operator after checking import processes.",
        )
        if not updated:
            raise RxNormImportError("Import does not exist or is already complete.")


def select_import_mode(database="default", force_rebuild=False):
    if force_rebuild:
        return RxNormImport.Mode.FULL_REBUILD
    active = (
        RxNormActiveRelease.objects.using(database)
        .select_related("release")
        .filter(pk=1)
        .first()
    )
    if not active:
        return RxNormImport.Mode.FULL_REBUILD
    now = timezone.now()
    last_full_rebuild = (
        RxNormImport.objects.using(database)
        .filter(
            status=RxNormImport.Status.SUCCEEDED,
            mode=RxNormImport.Mode.FULL_REBUILD,
            completed_at__isnull=False,
        )
        .order_by("-completed_at")
        .first()
    )
    cutoff = now - relativedelta(months=6)
    if (
        active.release.activated_at is None
        or active.release.activated_at < cutoff
    ):
        return RxNormImport.Mode.FULL_REBUILD
    if not last_full_rebuild or last_full_rebuild.completed_at < cutoff:
        return RxNormImport.Mode.FULL_REBUILD
    return RxNormImport.Mode.RECONCILIATION
