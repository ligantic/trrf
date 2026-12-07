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
from django.utils import timezone

from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormImport,
    RxNormRelease,
    RxNormSearchName,
)

RELEASES_URL = "https://uts-ws.nlm.nih.gov/releases"
DOWNLOAD_API_URL = "https://uts-ws.nlm.nih.gov/download"
RELEASE_TYPE = "RxNorm Full Monthly Release"
CANONICAL_TTYS = {"IN", "PIN", "MIN", "BN", "SCD", "SBD"}
ALIAS_TTYS = {"SY", "TMSY", "PSN"}
ALL_TTYS = CANONICAL_TTYS | ALIAS_TTYS
MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_RRF_BYTES = 4 * 1024**3
MAX_TOTAL_UNCOMPRESSED_BYTES = 16 * 1024**3
BATCH_SIZE = 1000
ADVISORY_LOCK_ID = 0x52584E4F524D
RRF_FIELD_COUNT = 18
logger = logging.getLogger(__name__)


class RxNormImportError(Exception):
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


def find_rxnconso_member(archive):
    members = []
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if ".." in path.parts or path.is_absolute():
            raise RxNormImportError("Archive contains an unsafe member path.")
        if (
            len(path.parts) >= 2
            and path.parts[-2:] == ("rrf", "RXNCONSO.RRF")
            and "prescribe" not in {part.lower() for part in path.parts}
        ):
            members.append(info)
    if len(members) != 1:
        raise RxNormImportError(
            "Archive must contain exactly one full-release rrf/RXNCONSO.RRF."
        )
    member = members[0]
    if member.file_size > MAX_RRF_BYTES:
        raise RxNormImportError(
            "RXNCONSO.RRF exceeds the configured size limit."
        )
    if member.file_size and not member.compress_size:
        raise RxNormImportError("RXNCONSO.RRF has an invalid compression size.")
    if member.compress_size and member.file_size / member.compress_size > 1000:
        raise RxNormImportError("RXNCONSO.RRF compression ratio is excessive.")
    return member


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


def _row_fields(line, member_name, line_number):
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
    if len(fields) != RRF_FIELD_COUNT:
        raise RxNormImportError(
            f"{member_name}, line {line_number}: expected 18 fields, "
            f"found {len(fields)}."
        )
    return fields


def _selected(fields):
    return (
        fields[1] == "ENG"
        and fields[11] == "RXNORM"
        and fields[12] in ALL_TTYS
        and fields[16] == "N"
    )


def _normalized_name(name):
    return unicodedata.normalize("NFKC", name).strip().casefold()


def _iter_rows(archive, member):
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
                    _row_fields(line, member.filename, line_number),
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
    counts = {tty: 0 for tty in sorted(CANONICAL_TTYS)}
    staged_count = 0
    for rows in _batches(
        fields
        for _, fields in _iter_rows(archive, member)
        if _selected(fields) and fields[12] in CANONICAL_TTYS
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
            previous = concepts.get(rxcui)
            if previous:
                raise RxNormImportError(
                    f"{member.filename}: conflicting canonical rows for RXCUI "
                    f"{rxcui}."
                )
            concepts[rxcui] = (name, tty)
        existing_ids = list(concepts)
        if (
            RxNormConcept.objects.using(database)
            .filter(release=release, rxcui__in=existing_ids)
            .exists()
        ):
            raise RxNormImportError(
                f"{member.filename}: duplicate canonical RXCUI across rows."
            )
        try:
            RxNormConcept.objects.using(database).bulk_create(
                [
                    RxNormConcept(
                        release=release,
                        rxcui=rxcui,
                        canonical_name=name,
                        tty=tty,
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


def _stage_names(archive, member, release, database, progress_callback=None):
    counts = {tty: 0 for tty in sorted(ALL_TTYS)}
    staged_count = 0
    for rows in _batches(
        fields for _, fields in _iter_rows(archive, member) if _selected(fields)
    ):
        rxcuis = {fields[0] for fields in rows}
        concepts = dict(
            RxNormConcept.objects.using(database)
            .filter(release=release, rxcui__in=rxcuis)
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
            RxNormRelease.objects.using(database).filter(
                pk=pointer.release_id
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
            if not any(concept_counts.values()):
                raise RxNormImportError(
                    "RXNCONSO.RRF contains no eligible active RxNorm concepts."
                )
            name_counts = _stage_names(
                archive, member, release, database, progress_callback
            )
            canonical_name_count = sum(
                name_counts[tty] for tty in CANONICAL_TTYS
            )
            if canonical_name_count != sum(concept_counts.values()):
                raise RxNormImportError(
                    "Staged search names do not contain exactly one canonical "
                    "name per concept."
                )
            counts = {
                "concepts_by_tty": concept_counts,
                "names_by_tty": name_counts,
                "concept_count": sum(concept_counts.values()),
                "name_count": sum(name_counts.values()),
            }
            RxNormRelease.objects.using(database).filter(pk=release.pk).update(
                status=RxNormRelease.Status.READY
            )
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
        raise RxNormImportError("Another RxNorm import is already running.")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [ADVISORY_LOCK_ID])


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
