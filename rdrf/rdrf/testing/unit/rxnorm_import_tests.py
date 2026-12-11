import os
import tempfile
import zipfile
from datetime import date
from io import StringIO

from django.core import signing
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, router
from django.test import TestCase

from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormImport,
    RxNormRelease,
    RxNormSearchName,
)
from rdrf.services.rxnorm_answers import search_with_snapshots
from rdrf.services.rxnorm_import import (
    ADVISORY_LOCK_ID,
    RxNormImportError,
    import_archive,
)
from rdrf.services.rxnorm_relationships import (
    RxNormRelationshipsUnavailable,
    related_ingredients,
)
from rdrf.services.rxnorm_search import RxNormSearchUnavailable, search_rxnorm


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


def relationship_row(source, target, rela, rui, sab="RXNORM", status=""):
    fields = [
        target,
        "",
        "CUI",
        "RO",
        source,
        "",
        "CUI",
        rela,
        rui,
        "",
        sab,
        "",
        "",
        "",
        status,
        "",
    ]
    return "|".join(fields) + "|"


def make_archive(rows, relationships=None):
    if relationships is None:
        relationships = [
            relationship_row("unselected", "unselected2", "consists_of", "R0")
        ]
    temporary_directory = tempfile.TemporaryDirectory()
    path = os.path.join(temporary_directory.name, "rxnorm.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "RxNorm_full_11022026/rrf/RXNREL.RRF",
            "\n".join(relationships),
        )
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
                rrf_row("999", "999", "IN", "suppressed", status="Y"),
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

    def test_imports_obsolete_names_with_status_and_prefers_active_concepts(self):
        temporary_directory, path = make_archive(
            [
                rrf_row("151794", "10", "BN", "Frisium", status="O"),
                rrf_row("151794", "11", "SY", "Frisium old", status="O"),
                rrf_row("2", "12", "BN", "old brand", status="O"),
                rrf_row("2", "13", "BN", "current brand"),
                rrf_row("3", "14", "BN", "editor suppressed", status="Y"),
                rrf_row("4", "15", "SBD", "non-prescribable", status="E"),
            ]
        )
        self.addCleanup(temporary_directory.cleanup)
        release = import_archive(
            path, "a" * 64, self.metadata, self._import_record()
        )
        frisium = search_rxnorm("Frisium")[0]
        self.assertEqual(frisium["rxcui"], "151794")
        self.assertEqual(frisium["suppression"], "O")
        self.assertEqual(frisium["matched_suppression"], "O")
        current = release.concepts.get(rxcui="2")
        self.assertEqual(
            (current.canonical_name, current.suppression),
            ("current brand", "N"),
        )
        old_alias = search_rxnorm("old brand")[0]
        self.assertEqual(old_alias["name"], "current brand")
        self.assertEqual(old_alias["matched_suppression"], "O")
        self.assertEqual(search_rxnorm("editor suppressed"), [])
        self.assertEqual(search_rxnorm("non-prescribable"), [])

        binding = {"user": 1}
        result = search_with_snapshots("Frisium", binding)[0]
        snapshot = signing.loads(
            result["token"], salt="rdrf.rxnorm.selection.v1"
        )["snapshot"]
        self.assertEqual(snapshot["concept"]["suppression"], "O")
        self.assertEqual(snapshot["matched_name"]["suppression"], "O")
        self.assertEqual(snapshot["relationships"], [])

    def test_import_does_not_activate_a_catalogue_with_only_obsolete_concepts(self):
        temporary_directory, path = make_archive(
            [rrf_row("151794", "10", "BN", "Frisium", status="O")]
        )
        self.addCleanup(temporary_directory.cleanup)
        with self.assertRaisesRegex(RxNormImportError, "no eligible active"):
            import_archive(path, "a" * 64, self.metadata, self._import_record())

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

    def test_imports_supported_directed_relationships_and_intermediates(self):
        temporary_directory, path = make_archive(
            [
                rrf_row("1", "1", "IN", "acetaminophen"),
                rrf_row("2", "2", "BN", "Tylenol"),
                rrf_row("3", "3", "SCDC", "acetaminophen 325 MG"),
                rrf_row("4", "4", "SBD", "acetaminophen 325 MG [Tylenol]"),
            ],
            [
                relationship_row("2", "1", "tradename_of", "R1"),
                relationship_row("4", "3", "consists_of", "R2"),
                relationship_row("3", "1", "has_ingredient", "R3"),
                relationship_row("2", "1", "tradename_of", "R4", status="O"),
            ],
        )
        self.addCleanup(temporary_directory.cleanup)
        release = import_archive(
            path, "a" * 64, self.metadata, self._import_record()
        )
        release.refresh_from_db()
        self.assertTrue(release.relationships_complete)
        self.assertEqual(release.relationships.count(), 3)
        relation = release.relationships.get(rui="R2")
        self.assertEqual(
            (relation.source.rxcui, relation.target.rxcui), ("4", "3")
        )
        self.assertFalse(
            release.search_names.filter(concept__rxcui="3").exists()
        )
        ingredients = related_ingredients(release.pk, "4")
        self.assertEqual([item["rxcui"] for item in ingredients], ["1"])
        self.assertEqual(
            [edge["rela"] for edge in ingredients[0]["path"]],
            ["consists_of", "has_ingredient"],
        )
        self.assertEqual(
            [item["rxcui"] for item in related_ingredients(release.pk, "2")],
            ["1"],
        )

    def test_incomplete_release_cannot_resolve_ingredients(self):
        release = RxNormRelease.objects.create(
            source_identifier="old",
            identity_source="test",
            checksum_sha256="a" * 64,
        )
        with self.assertRaises(RxNormRelationshipsUnavailable):
            related_ingredients(release.pk, "1")

    def test_missing_relationship_data_does_not_replace_active_release(self):
        good_directory, good_path = make_archive(
            [rrf_row("123", "123", "IN", "clobazam")]
        )
        self.addCleanup(good_directory.cleanup)
        active = import_archive(
            good_path, "a" * 64, self.metadata, self._import_record()
        )
        bad_directory, bad_path = make_archive(
            [rrf_row("123", "123", "IN", "clobazam")], relationships=[]
        )
        self.addCleanup(bad_directory.cleanup)
        with self.assertRaisesRegex(RxNormImportError, "no eligible"):
            import_archive(
                bad_path, "b" * 64, self.metadata, self._import_record()
            )
        self.assertEqual(
            RxNormActiveRelease.objects.get(pk=1).release_id, active.pk
        )

    def test_successful_import_prunes_superseded_catalog_but_keeps_metadata(
        self,
    ):
        first_directory, first_path = make_archive(
            [rrf_row("123", "123", "IN", "clobazam")]
        )
        self.addCleanup(first_directory.cleanup)
        previous = import_archive(
            first_path, "a" * 64, self.metadata, self._import_record()
        )
        previous.refresh_from_db()
        self.assertTrue(previous.catalog_data_retained)
        self.assertTrue(previous.concepts.exists())

        next_directory, next_path = make_archive(
            [rrf_row("456", "456", "IN", "lamotrigine")]
        )
        self.addCleanup(next_directory.cleanup)
        next_metadata = {
            **self.metadata,
            "source_identifier": "2026-12-01",
        }
        active = import_archive(
            next_path,
            "b" * 64,
            next_metadata,
            self._import_record(),
        )

        previous.refresh_from_db()
        self.assertEqual(previous.status, RxNormRelease.Status.SUPERSEDED)
        self.assertFalse(previous.catalog_data_retained)
        self.assertEqual(previous.counts["concept_count"], 1)
        self.assertFalse(previous.concepts.exists())
        self.assertFalse(previous.search_names.exists())
        self.assertFalse(previous.relationships.exists())
        self.assertTrue(active.catalog_data_retained)
        self.assertTrue(active.concepts.exists())

    def test_search_ranks_exact_aliases_and_preserves_distinct_concepts(self):
        temporary_directory, path = make_archive(
            [
                rrf_row("1", "1", "IN", "acetaminophen"),
                rrf_row("1", "2", "SY", "Panadol"),
                rrf_row("2", "3", "BN", "Panadol"),
                rrf_row("3", "4", "BN", "Panadol Extra"),
                rrf_row("4", "5", "SCDC", "Intermediate"),
                rrf_row("4", "6", "SY", "Panadol intermediate"),
            ]
        )
        self.addCleanup(temporary_directory.cleanup)
        release = import_archive(
            path, "a" * 64, self.metadata, self._import_record()
        )
        results = search_rxnorm("  Ｐａｎａｄｏｌ  ")
        self.assertEqual({item["rxcui"] for item in results[:2]}, {"1", "2"})
        self.assertEqual(results[2]["rxcui"], "3")
        self.assertTrue(
            all(item["release_id"] == release.pk for item in results)
        )
        self.assertEqual(len(search_rxnorm("panadol", limit=1)), 1)

    def test_search_requires_relationship_ready_active_release(self):
        with self.assertRaises(RxNormSearchUnavailable):
            search_rxnorm("example")

    def test_management_command_imports_an_operator_supplied_zip(self):
        temporary_directory, path = make_archive(
            [rrf_row("123", "123", "IN", "clobazam")]
        )
        self.addCleanup(temporary_directory.cleanup)
        import_record = RxNormImport.objects.create(
            mode=RxNormImport.Mode.FULL_REBUILD,
            status=RxNormImport.Status.PENDING,
        )
        abandoned = self._import_record()
        other_pending = RxNormImport.objects.create(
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
        abandoned.refresh_from_db()
        other_pending.refresh_from_db()
        self.assertEqual(abandoned.status, RxNormImport.Status.FAILED)
        self.assertEqual(other_pending.status, RxNormImport.Status.PENDING)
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

    def test_operator_can_reconcile_only_an_incomplete_import(self):
        for status in (RxNormImport.Status.PENDING, RxNormImport.Status.RUNNING):
            record = RxNormImport.objects.create(
                mode=RxNormImport.Mode.FULL_REBUILD, status=status
            )
            with self.assertRaisesRegex(CommandError, "confirm-no-processes"):
                call_command("reconcile_rxnorm_import", import_id=record.pk)
            record.refresh_from_db()
            self.assertEqual(record.status, status)

            call_command(
                "reconcile_rxnorm_import",
                import_id=record.pk,
                confirm_no_processes=True,
                stdout=StringIO(),
            )
            record.refresh_from_db()
            self.assertEqual(record.status, RxNormImport.Status.FAILED)
            self.assertIsNotNone(record.completed_at)
            self.assertIn("operator", record.error_summary)
            with self.assertRaisesRegex(CommandError, "already complete"):
                call_command(
                    "reconcile_rxnorm_import",
                    import_id=record.pk,
                    confirm_no_processes=True,
                )

    def test_reconciliation_refuses_an_active_import_lock(self):
        record = self._import_record()
        pending = RxNormImport.objects.create(
            mode=RxNormImport.Mode.FULL_REBUILD, status=RxNormImport.Status.PENDING
        )
        database = router.db_for_write(RxNormImport)
        other_connection = connections[database].copy()
        try:
            with other_connection.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [ADVISORY_LOCK_ID])
                self.assertTrue(cursor.fetchone()[0])
            with self.assertRaisesRegex(CommandError, "already running"):
                call_command(
                    "reconcile_rxnorm_import",
                    import_id=record.pk,
                    confirm_no_processes=True,
                )
            record.refresh_from_db()
            self.assertEqual(record.status, RxNormImport.Status.RUNNING)
            with self.assertRaisesRegex(CommandError, "already running"):
                call_command("import_rxnorm", import_id=pending.pk)
            pending.refresh_from_db()
            self.assertEqual(pending.status, RxNormImport.Status.PENDING)
        finally:
            other_connection.close()
