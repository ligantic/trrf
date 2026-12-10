from unittest.mock import patch

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from registry.groups.models import CustomUser

from rdrf.forms.navigation.quick_links import LinkDefs, QuickLinks
from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormImport,
    RxNormRelationship,
    RxNormRelease,
    RxNormSearchName,
)


class RxNormSchemaTests(TestCase):
    def setUp(self):
        self.release = RxNormRelease.objects.create(
            source_identifier="2026-11",
            identity_source="release API",
            checksum_sha256="a" * 64,
        )
        self.other_release = RxNormRelease.objects.create(
            source_identifier="2026-11",
            identity_source="release API",
            checksum_sha256="a" * 64,
        )
        self.concept = RxNormConcept.objects.create(
            release=self.release,
            rxcui="123",
            canonical_name="example",
            tty="IN",
        )

    def test_identifiers_are_unique_within_not_across_snapshots(self):
        RxNormConcept.objects.create(
            release=self.other_release,
            rxcui="123",
            canonical_name="example",
            tty="IN",
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            RxNormConcept.objects.create(
                release=self.release,
                rxcui="123",
                canonical_name="different",
                tty="BN",
            )
        RxNormSearchName.objects.create(
            release=self.release,
            concept=self.concept,
            rxaui="456",
            name="example",
            tty="IN",
            normalized_name="example",
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            RxNormSearchName.objects.create(
                release=self.release,
                concept=self.concept,
                rxaui="456",
                name="alias",
                tty="SY",
                normalized_name="alias",
            )

    def test_search_name_rejects_a_concept_from_another_release(self):
        name = RxNormSearchName(
            release=self.other_release,
            concept=self.concept,
            rxaui="456",
            name="example",
            tty="IN",
            normalized_name="example",
        )
        with self.assertRaises(ValidationError):
            name.full_clean()

    def test_relationship_rejects_concepts_from_different_releases(self):
        other = RxNormConcept.objects.create(
            release=self.other_release,
            rxcui="456",
            canonical_name="other",
            tty="BN",
        )
        relationship = RxNormRelationship(
            release=self.release,
            source=other,
            target=self.concept,
            rela="tradename_of",
            rui="1",
        )
        with self.assertRaises(ValidationError):
            relationship.full_clean()

    def test_active_pointer_is_a_singleton(self):
        RxNormActiveRelease.objects.create(release=self.release)
        with self.assertRaises(IntegrityError), transaction.atomic():
            RxNormActiveRelease.objects.create(
                id=2, release=self.other_release
            )


class RxNormAdminTests(TestCase):
    @override_settings(DESIGN_MODE=False)
    def test_admin_links_are_present_in_normal_mode(self):
        links = QuickLinks([]).admin_page_links()
        for link in (
            LinkDefs.RxNormReleases,
            LinkDefs.RxNormImports,
            LinkDefs.RxNormConcepts,
            LinkDefs.RxNormSearchNames,
            LinkDefs.RxNormActiveRelease,
        ):
            self.assertIn(link, links)

    def test_models_are_read_only_and_require_view_permission(self):
        request = RequestFactory().get("/")
        request.user = CustomUser(
            is_active=True, is_staff=True, is_superuser=True
        )
        for model in (
            RxNormRelease,
            RxNormImport,
            RxNormConcept,
            RxNormSearchName,
            RxNormActiveRelease,
        ):
            model_admin = admin.site._registry[model]
            self.assertTrue(model_admin.has_view_permission(request))
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))
        request.user = CustomUser.objects.create(
            username="rxnorm-staff", is_active=True, is_staff=True
        )
        for model in (
            RxNormRelease,
            RxNormImport,
            RxNormConcept,
            RxNormSearchName,
            RxNormActiveRelease,
        ):
            self.assertFalse(
                admin.site._registry[model].has_view_permission(request)
            )

    def test_admin_pages_allow_viewing_but_not_adding(self):
        user = CustomUser.objects.create(
            username="rxnorm-admin",
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(
            user, backend="django.contrib.auth.backends.ModelBackend"
        )
        for name in (
            "rxnormrelease",
            "rxnormimport",
            "rxnormconcept",
            "rxnormsearchname",
            "rxnormactiverelease",
        ):
            with self.subTest(model=name):
                self.assertEqual(
                    self.client.get(
                        reverse(f"admin:rdrf_{name}_changelist")
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    self.client.post(
                        reverse(f"admin:rdrf_{name}_add"), {}
                    ).status_code,
                    403,
                )

    @patch("rdrf.admin.subprocess.Popen")
    def test_superuser_can_queue_a_detached_import_from_admin(self, popen):
        user = CustomUser.objects.create(
            username="rxnorm-importer",
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(
            user, backend="django.contrib.auth.backends.ModelBackend"
        )
        changelist = reverse("admin:rdrf_rxnormimport_changelist")
        response = self.client.get(changelist)
        self.assertContains(
            response, "Download and import current RxNorm release"
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("admin:rdrf_rxnormimport_run"))

        self.assertRedirects(response, changelist)
        import_record = RxNormImport.objects.get(
            status=RxNormImport.Status.PENDING
        )
        command = popen.call_args.args[0]
        self.assertEqual(command[-2:], ["--import-id", str(import_record.pk)])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    @patch("rdrf.admin.subprocess.Popen", side_effect=OSError("launch failed"))
    def test_failed_process_launch_is_visible_in_the_import_history(
        self, popen
    ):
        user = CustomUser.objects.create(
            username="rxnorm-launch-failure",
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(
            user, backend="django.contrib.auth.backends.ModelBackend"
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("admin:rdrf_rxnormimport_run"))

        self.assertEqual(response.status_code, 302)
        import_record = RxNormImport.objects.get()
        self.assertEqual(import_record.status, RxNormImport.Status.FAILED)
        self.assertIn("Could not start", import_record.error_summary)

    def test_staff_user_cannot_trigger_an_import(self):
        user = CustomUser.objects.create(
            username="rxnorm-non-superuser",
            is_active=True,
            is_staff=True,
        )
        self.client.force_login(
            user, backend="django.contrib.auth.backends.ModelBackend"
        )

        response = self.client.post(reverse("admin:rdrf_rxnormimport_run"))

        self.assertEqual(response.status_code, 403)
        self.assertFalse(RxNormImport.objects.exists())
