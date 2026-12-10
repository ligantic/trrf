"""CAP-07 Clinical Module Data Capture tests.

Covers:
- U-1 (PROPOSALS.md §4): per-file upload size validation on
  FileTypeRestrictedFileField — over-limit uploads are rejected with a
  friendly message showing the limit; under-limit uploads pass.
- REQ-07-01/REQ-07-02 template layer: the clinical form page renders with
  the left section rail (.rdrf-subnav-rail) with one entry per section
  targeting the section anchors, section cards (.rdrf-card), the
  reference-vs-capture block split, the form progress bar (.rdrf-progress),
  and multisection entries styled as nested cards.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TestCase, override_settings
from django.urls import reverse
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from registry.groups import GROUPS as RDRF_GROUPS
from registry.groups.models import CustomUser
from registry.patients.models import ParentGuardian, Patient
from registry.patients.models import (
    LongitudinalFollowupEntry,
    LongitudinalFollowupQueueState,
)

from rdrf.db.contexts_api import RDRFContextManager
from rdrf.db.dynamic_data import DynamicDataWrapper
from rdrf.forms.dynamic.fields import FileTypeRestrictedFileField
from rdrf.models.definition.models import (
    ClinicalData,
    CommonDataElement,
    ContextFormGroup,
    ContextFormGroupItem,
    LongitudinalFollowup,
    RDRFContext,
    Registry,
    RegistryForm,
    Section,
    WhitelistedFileExtension,
)
from rdrf.forms.components import RDRFContextLauncherComponent
from rdrf.forms.widgets.widgets import (
    CalculatedFieldWidget,
    CustomFileInput,
    DateWidget,
    DurationWidget,
    LookupWidget,
    PositiveIntegerInput,
    SignatureWidget,
    SliderWidget,
    TimeWidget,
)
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.rxnorm import (
    RxNormActiveRelease,
    RxNormConcept,
    RxNormImport,
    RxNormRelationship,
    RxNormRelease,
    RxNormSearchName,
)
from rdrf.services.rxnorm_import import _activate_release

AUTH_BACKEND = "django.contrib.auth.backends.ModelBackend"


class FileFieldMaxSizeValidationTest(TestCase):
    """U-1: FileTypeRestrictedFileField enforces MAX_UPLOAD_FILE_SIZE."""

    def setUp(self):
        WhitelistedFileExtension.objects.create(file_extension=".pdf")
        self.field = FileTypeRestrictedFileField(required=False)

    def _upload(self, size):
        return SimpleUploadedFile(
            "evidence.pdf", b"x" * size, content_type="application/pdf"
        )

    @override_settings(MAX_UPLOAD_FILE_SIZE=1024)
    def test_over_limit_upload_is_rejected_with_limit_in_message(self):
        with self.assertRaises(ValidationError) as ctx:
            self.field.clean(self._upload(1025))
        message = "".join(ctx.exception.messages)
        self.assertIn("too large", message)
        self.assertIn("1.0\xa0KB", message)  # the limit, human readable

    @override_settings(MAX_UPLOAD_FILE_SIZE=1024)
    def test_under_limit_upload_is_accepted(self):
        cleaned = self.field.clean(self._upload(1024))
        self.assertEqual(cleaned.name, "evidence.pdf")

    @override_settings(MAX_UPLOAD_FILE_SIZE=1024)
    def test_over_limit_and_bad_extension_reports_size_first(self):
        bad = SimpleUploadedFile("evidence.exe", b"x" * 2048)
        with self.assertRaises(ValidationError) as ctx:
            self.field.clean(bad)
        self.assertIn("too large", "".join(ctx.exception.messages))

    @override_settings(MAX_UPLOAD_FILE_SIZE=1024)
    def test_extension_whitelist_still_enforced_under_limit(self):
        bad = SimpleUploadedFile("evidence.exe", b"x" * 10)
        with self.assertRaises(ValidationError) as ctx:
            self.field.clean(bad)
        self.assertIn("not a supported file extension",
                      "".join(ctx.exception.messages))


class ClinicalFormPageTest(TestCase):
    """View-smoke test of the CAP-07 clinical form template uplift."""

    databases = ["default", "clinical"]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # When the clinical DB alias shares the default database (the local
        # test setup), clinical-model migrations are routed away from it and
        # rdrf_clinicaldata never gets created. The form view loads dynamic
        # data from it unconditionally, so create it here. DDL runs inside
        # the class-level atomic, so it is rolled back.
        connection = connections["clinical"]
        table_names = connection.introspection.table_names()
        if ClinicalData._meta.db_table not in table_names:
            with connection.schema_editor() as schema_editor:
                schema_editor.create_model(ClinicalData)

    def setUp(self):
        self.registry = Registry.objects.create(code="cap07")

        self.cde = CommonDataElement.objects.create(
            code="CAP07Q1",
            name="Reason for hospitalisation",
            abbreviated_name="Reason",
            datatype="string",
        )
        CommonDataElement.objects.create(
            code="CAP07Q2",
            name="Medication name",
            abbreviated_name="Medication",
            datatype="string",
        )
        Section.objects.create(
            code="CAP07SEC",
            display_name="Hospitalisations",
            abbreviated_name="Hosp",
            elements="CAP07Q1",
            allow_multiple=False,
        )
        Section.objects.create(
            code="CAP07MULTI",
            display_name="Medications",
            abbreviated_name="Meds",
            elements="CAP07Q2",
            allow_multiple=True,
        )
        self.form = RegistryForm.objects.create(
            name="ClinicalModule",
            registry=self.registry,
            abbreviated_name="Clinical",
            sections="CAP07SEC,CAP07MULTI",
        )
        # progress indicator derives from complete_form_cdes (REQ-07-01)
        self.form.complete_form_cdes.set([self.cde])

        self.user = CustomUser.objects.create(
            username=str(uuid.uuid4()), is_active=True
        )
        self.user.add_group(RDRF_GROUPS.PATIENT)
        self.user.registry.set([self.registry])

        self.patient = Patient.objects.create(
            consent=True,
            date_of_birth="2015-01-01",
            family_name="Capseven",
            given_names="Clinical",
            user=self.user,
        )
        self.patient.rdrf_registry.set([self.registry])

        context_manager = RDRFContextManager(self.registry)
        self.context = context_manager.get_or_create_default_context(
            self.patient
        )

        self.url = reverse(
            "registry_form",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                self.context.pk,
            ],
        )
        self.read_only_url = reverse(
            "registry_form_view",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                self.context.pk,
            ],
        )
        self.client.force_login(self.user, backend=AUTH_BACKEND)

    def _get_page(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _rxnorm_setup(self):
        cde = CommonDataElement.objects.get(code="CAP07Q2")
        cde.widget_name = "RxNormWidget"
        cde.save(update_fields=["widget_name"])
        release = RxNormRelease.objects.create(
            source_identifier="release-one",
            identity_source="test",
            checksum_sha256="a" * 64,
            status=RxNormRelease.Status.ACTIVE,
            relationships_complete=True,
        )
        RxNormActiveRelease.objects.create(release=release)
        ingredient = RxNormConcept.objects.create(
            release=release, rxcui="1", canonical_name="ingredient", tty="IN"
        )
        brand = RxNormConcept.objects.create(
            release=release, rxcui="2", canonical_name="Brand", tty="BN"
        )
        RxNormSearchName.objects.create(
            release=release,
            concept=brand,
            rxaui="2",
            name="Brand",
            normalized_name="brand",
            tty="BN",
        )
        RxNormRelationship.objects.create(
            release=release,
            source=brand,
            target=ingredient,
            rela="tradename_of",
            rui="r1",
        )
        return release

    def _rxnorm_search(self):
        url = reverse(
            "rxnorm_search",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                self.context.pk,
            ],
        )
        return self.client.post(
            url, {"q": "bra", "section": "CAP07MULTI", "cde": "CAP07Q2"}
        )

    def _rxnorm_post(self, rows, other="unchanged"):
        data = {
            "ClinicalModule____CAP07SEC____CAP07Q1": other,
            "formset_CAP07MULTI-TOTAL_FORMS": str(len(rows)),
            "formset_CAP07MULTI-INITIAL_FORMS": str(len(rows)),
            "formset_CAP07MULTI-MIN_NUM_FORMS": "0",
            "formset_CAP07MULTI-MAX_NUM_FORMS": "1000",
        }
        for index, row in enumerate(rows):
            name = f"formset_CAP07MULTI-{index}-ClinicalModule____CAP07MULTI____CAP07Q2"
            data[name] = row.get("text", "")
            data[name + "_rxnorm"] = row.get("token", "")
            if row.get("delete"):
                data[f"formset_CAP07MULTI-{index}-DELETE"] = "on"
        return self.client.post(self.url, data)

    def _rxnorm_rows(self):
        doc = DynamicDataWrapper(
            self.patient, rdrf_context_id=self.context.pk
        ).load_dynamic_data(self.registry.code, "cdes", flattened=False)
        sections = doc["forms"][0]["sections"]
        return next(s["cdes"] for s in sections if s["code"] == "CAP07MULTI")

    def test_rxnorm_widget_offers_free_text_in_suggestions(self):
        self._rxnorm_setup()
        page = self._get_page()
        self.assertIn("data-rdrf-rxnorm-results", page)
        self.assertIn('data-rdrf-rxnorm-status role="status"', page)
        self.assertNotIn("data-rdrf-rxnorm-free", page)

    def test_rxnorm_snapshot_survives_activation_and_repeatable_removal(self):
        old_release = self._rxnorm_setup()
        response = self._rxnorm_search()
        self.assertEqual(response.status_code, 200)
        token = response.json()["results"][0]["token"]
        new_release = RxNormRelease.objects.create(
            source_identifier="release-two",
            identity_source="test",
            checksum_sha256="b" * 64,
            status=RxNormRelease.Status.READY,
            relationships_complete=True,
        )
        attempt = RxNormImport.objects.create(
            mode=RxNormImport.Mode.FULL_REBUILD
        )
        _activate_release(new_release, attempt, {}, "default")
        self.assertFalse(old_release.concepts.exists())
        response = self._rxnorm_post(
            [{"text": "free text"}, {"text": "Brand", "token": token}]
        )
        self.assertEqual(response.status_code, 200)
        rows = self._rxnorm_rows()
        self.assertEqual(rows[0][0]["value"], "free text")
        self.assertNotIn("rxnorm", rows[0][0])
        snapshot = rows[1][0]["rxnorm"]
        self.assertEqual(snapshot["concept"]["rxcui"], "2")
        self.assertEqual(
            snapshot["release"]["source_identifier"], "release-one"
        )
        self.assertEqual(snapshot["relationships"][0]["target"]["rxcui"], "1")
        self._rxnorm_post(
            [{"text": "free text", "delete": True}, {"text": "Brand"}]
        )
        rows = self._rxnorm_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0]["rxnorm"], snapshot)

    def test_rxnorm_outage_blocks_changes_but_preserves_other_fields(self):
        release = self._rxnorm_setup()
        token = self._rxnorm_search().json()["results"][0]["token"]
        self._rxnorm_post([{"text": "Brand", "token": token}])
        original = self._rxnorm_rows()[0][0]
        release.relationships_complete = False
        release.save(update_fields=["relationships_complete"])
        self.assertEqual(self._rxnorm_search().status_code, 503)
        response = self._rxnorm_post([{"text": "Brand"}], other="updated")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._rxnorm_rows()[0][0], original)
        doc = DynamicDataWrapper(
            self.patient, rdrf_context_id=self.context.pk
        ).load_dynamic_data(self.registry.code, "cdes", flattened=True)
        self.assertEqual(
            doc["ClinicalModule____CAP07SEC____CAP07Q1"], "updated"
        )
        response = self._rxnorm_post([{"text": "different"}], other="not saved")
        self.assertContains(response, "This field cannot be changed")
        self.assertEqual(self._rxnorm_rows()[0][0], original)
        response = self._rxnorm_post([{"text": "Brand", "token": "free"}])
        self.assertContains(response, "This field cannot be changed")
        response = self._rxnorm_post([{"text": "Brand", "delete": True}])
        self.assertContains(response, "this row cannot be removed")
        response = self._rxnorm_post([])
        self.assertContains(response, "existing rows cannot be removed")
        self.assertEqual(self._rxnorm_rows()[0][0], original)

    def test_rxnorm_selection_is_authenticated_and_not_forgeable(self):
        self._rxnorm_setup()
        token = self._rxnorm_search().json()["results"][0]["token"]
        response = self._rxnorm_post([{"text": "different", "token": token}])
        self.assertContains(response, "selection is invalid")
        response = self._rxnorm_post(
            [{"text": "Brand", "token": token + "tampered"}]
        )
        self.assertContains(response, "selection is invalid")
        self._rxnorm_post([{"text": "Brand", "token": token}])
        self._rxnorm_post([{"text": "Brand", "token": "free"}])
        self.assertEqual(self._rxnorm_rows()[0][0]["value"], "Brand")
        self.assertNotIn("rxnorm", self._rxnorm_rows()[0][0])
        self.client.logout()
        self.assertIn(self._rxnorm_search().status_code, (302, 403))

    def test_rxnorm_single_section_and_cross_field_token(self):
        self._rxnorm_setup()
        self.cde.widget_name = "RxNormWidget"
        self.cde.save(update_fields=["widget_name"])
        url = reverse(
            "rxnorm_search",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                self.context.pk,
            ],
        )
        result = self.client.post(
            url, {"q": "bra", "section": "CAP07SEC", "cde": "CAP07Q1"}
        )
        token = result.json()["results"][0]["token"]
        response = self._rxnorm_post([{"text": "Brand", "token": token}])
        self.assertContains(response, "selection is invalid")
        data = {
            "ClinicalModule____CAP07SEC____CAP07Q1": "Brand",
            "ClinicalModule____CAP07SEC____CAP07Q1_rxnorm": token,
            "formset_CAP07MULTI-TOTAL_FORMS": "0",
            "formset_CAP07MULTI-INITIAL_FORMS": "0",
        }
        self.assertEqual(self.client.post(self.url, data).status_code, 200)
        document = DynamicDataWrapper(
            self.patient, rdrf_context_id=self.context.pk
        ).load_dynamic_data(self.registry.code, "cdes", flattened=False)
        section = next(
            s
            for s in document["forms"][0]["sections"]
            if s["code"] == "CAP07SEC"
        )
        self.assertEqual(section["cdes"][0]["value"], "Brand")
        self.assertEqual(section["cdes"][0]["rxnorm"]["concept"]["rxcui"], "2")
        data["ClinicalModule____CAP07SEC____CAP07Q1_rxnorm"] = ""
        self.client.post(self.url, data)
        document = DynamicDataWrapper(
            self.patient, rdrf_context_id=self.context.pk
        ).load_dynamic_data(self.registry.code, "cdes", flattened=False)
        section = next(
            s
            for s in document["forms"][0]["sections"]
            if s["code"] == "CAP07SEC"
        )
        self.assertEqual(section["cdes"][0]["rxnorm"]["concept"]["rxcui"], "2")

    def test_rxnorm_cde_configuration_rejects_non_string_and_range(self):
        self._rxnorm_setup()
        cde = CommonDataElement.objects.get(code="CAP07Q2")
        cde.datatype = "integer"
        with self.assertRaises(ValidationError):
            cde.full_clean()
        cde.datatype = "string"
        cde.allow_multiple = True
        with self.assertRaises(ValidationError):
            cde.full_clean()

    def test_rxnorm_search_rejects_unconfigured_field_and_foreign_context(self):
        self._rxnorm_setup()
        url = reverse(
            "rxnorm_search",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                self.context.pk,
            ],
        )
        response = self.client.post(
            url, {"q": "bra", "section": "CAP07SEC", "cde": "CAP07Q1"}
        )
        self.assertEqual(response.status_code, 403)
        other = Patient.objects.create(
            consent=True,
            date_of_birth="2014-01-01",
            family_name="Other",
            given_names="Patient",
        )
        other.rdrf_registry.set([self.registry])
        other_context = RDRFContextManager(
            self.registry
        ).get_or_create_default_context(other)
        url = reverse(
            "rxnorm_search",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                other_context.pk,
            ],
        )
        response = self.client.post(
            url, {"q": "bra", "section": "CAP07MULTI", "cde": "CAP07Q2"}
        )
        self.assertEqual(response.status_code, 403)

    def test_rxnorm_unrendered_field_survives_repeatable_section_save(self):
        release = self._rxnorm_setup()
        token = self._rxnorm_search().json()["results"][0]["token"]
        self._rxnorm_post([{"text": "Brand", "token": token}])
        original = self._rxnorm_rows()[0][0]
        CommonDataElement.objects.create(
            code="CAP07Q3",
            name="Other field",
            abbreviated_name="Other",
            datatype="string",
        )
        section = Section.objects.get(code="CAP07MULTI")
        section.elements = "CAP07Q2,CAP07Q3"
        section.save(update_fields=["elements"])
        from rdrf.views.form_view import create_form_class_for_section

        def hide_rxnorm(*args, **kwargs):
            form_class = create_form_class_for_section(*args, **kwargs)
            if form_class:
                for name, field in list(form_class.base_fields.items()):
                    if field.cde.code == "CAP07Q2":
                        del form_class.base_fields[name]
            return form_class

        data = {
            "ClinicalModule____CAP07SEC____CAP07Q1": "other",
            "formset_CAP07MULTI-TOTAL_FORMS": "1",
            "formset_CAP07MULTI-INITIAL_FORMS": "1",
            "formset_CAP07MULTI-0-ClinicalModule____CAP07MULTI____CAP07Q3": "updated",
        }
        release.relationships_complete = False
        release.save(update_fields=["relationships_complete"])
        with patch(
            "rdrf.views.form_view.create_form_class_for_section",
            side_effect=hide_rxnorm,
        ):
            response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, 200)
        row = self._rxnorm_rows()[0]
        self.assertEqual(
            next(c for c in row if c["code"] == "CAP07Q2"), original
        )
        self.assertEqual(
            next(c for c in row if c["code"] == "CAP07Q3")["value"], "updated"
        )

    def test_read_only_route_renders_without_creating_default_context(self):
        with patch.object(
            RDRFContextManager, "get_or_create_default_context"
        ) as get_or_create:
            response = self.client.get(self.read_only_url)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["read_only"])
        content = response.content.decode()
        self.assertIn('id="main-form"', content)
        self.assertIn('readonly="readonly"', content)
        self.assertContains(response, ">Back</a>")
        self.assertNotContains(response, "Cancel</a>")
        self.assertNotContains(response, "data-rdrf-module-nav")
        self.assertNotContains(response, "data-rdrf-module-nav-source")
        self.assertNotContains(response, "rdrf-form-progress-summary")
        self.assertNotContains(response, "role=\"progressbar\"")
        self.assertNotIn("Save and exit", content)
        self.assertNotIn("add_form(this,", content)
        self.assertNotIn("delete_form(this,", content)
        self.assertNotIn("Mark for deletion", content)
        self.assertEqual(response.context["delete_form_url"], "")
        self.assertNotContains(response, 'data-bs-target="#form_modal"')
        self.assertEqual(
            response.context["back_link"],
            f"{reverse('parent_historical_data', kwargs={'registry_code': self.registry.code})}?patient_id={self.patient.pk}",
        )
        get_or_create.assert_not_called()

    def test_read_only_route_renders_textarea_widget(self):
        self.cde.widget_name = "TextAreaWidget"
        self.cde.save(update_fields=["widget_name"])

        response = self.client.get(self.read_only_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<textarea")
        self.assertContains(response, 'readonly="readonly"')

    def test_read_only_longitudinal_route_allows_incomplete_direct_url(self):
        self.registry.add_feature(RegistryFeatures.CONTEXTS)
        self.registry.save(update_fields=["metadata_json"])
        default_group = ContextFormGroup.objects.create(
            registry=self.registry,
            code="CAP07_FIXED",
            name="Fixed forms",
            abbreviated_name="Fixed",
            is_default=True,
        )
        self.context.context_form_group = default_group
        self.context.save(update_fields=["context_form_group"])
        context_form_group = ContextFormGroup.objects.create(
            registry=self.registry,
            code="CAP07_LONGITUDINAL",
            name="Longitudinal forms",
            abbreviated_name="Longitudinal",
            context_type="M",
        )
        context_form_group.items.create(registry_form=self.form)
        context = RDRFContext.objects.create(
            registry=self.registry,
            context_form_group=context_form_group,
            object_id=self.patient.pk,
            content_type=ContentType.objects.get_for_model(self.patient),
        )
        url = reverse(
            "registry_form_view",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                context.pk,
            ],
        )

        with patch(
            "rdrf.views.form_view.FormProgress.get_form_progress",
            return_value=45,
        ):
            incomplete_response = self.client.get(url)
        self.assertEqual(incomplete_response.status_code, 200)
        self.assertTrue(incomplete_response.context["read_only"])

        with patch(
            "rdrf.views.form_view.FormProgress.get_form_progress",
            return_value=100,
        ):
            complete_response = self.client.get(url)
        self.assertEqual(complete_response.status_code, 200)

    def test_read_only_back_link_uses_only_same_origin_referers(self):
        same_origin_referer = (
            "http://testserver/ang/dashboard/historical-data"
            f"?patient_id={self.patient.pk}"
        )
        response = self.client.get(
            self.read_only_url,
            HTTP_REFERER=same_origin_referer,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["back_link"], same_origin_referer
        )

        response = self.client.get(
            self.read_only_url,
            HTTP_REFERER="https://example.invalid/",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["back_link"],
            f"{reverse('parent_historical_data', kwargs={'registry_code': self.registry.code})}?patient_id={self.patient.pk}",
        )

    def test_read_only_route_hides_previous_submission_switcher(self):
        from rdrf.views.form_view import FormView

        def add_previous_context(view, changes_since_version, patient, registry_code):
            view.has_previous_contexts = True
            view.previous_versions = [
                {"id": 999, "name": "Earlier submission"}
            ]
            return None, ""

        with patch.object(
            FormView, "fetch_previous_data", add_previous_context
        ):
            response = self.client.get(self.read_only_url)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["has_previous_data"])
        self.assertNotContains(response, "View Changes Since")
        self.assertNotContains(response, "Earlier submission")

    def test_read_only_route_hides_form_instructions_but_edit_route_keeps_them(
        self,
    ):
        instruction = "Please click the green 'Save' button before progressing."
        self.form.header = f"<p>{instruction}</p>"
        self.form.save(update_fields=["header"])

        read_only_response = self.client.get(self.read_only_url)
        self.assertEqual(read_only_response.status_code, 200)
        self.assertNotContains(read_only_response, instruction)

        edit_response = self.client.get(self.url)
        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, instruction)

    def test_read_only_field_history_has_no_restore_action(self):
        history_url = reverse(
            "registry_form_field_history_view",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                "CAP07SEC",
                self.context.pk,
                self.cde.code,
            ],
        )

        response = self.client.get(history_url)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["read_only"])
        self.assertNotContains(response, "Restore")
        self.assertContains(response, "cde-history-chart")

        repeatable_history_url = reverse(
            "registry_formset_field_history_view",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                "CAP07MULTI",
                self.context.pk,
                "CAP07Q2",
                0,
            ],
        )
        repeatable_response = self.client.get(repeatable_history_url)
        self.assertEqual(repeatable_response.status_code, 200)
        self.assertNotContains(repeatable_response, "Restore")

    def test_read_only_history_rejects_a_foreign_patient_context(self):
        other_patient = Patient.objects.create(
            consent=True,
            date_of_birth="2014-01-01",
            family_name="Other",
            given_names="Patient",
        )
        other_patient.rdrf_registry.set([self.registry])
        other_context = RDRFContextManager(
            self.registry
        ).get_or_create_default_context(other_patient)
        history_url = reverse(
            "registry_form_field_history_view",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                "CAP07SEC",
                other_context.pk,
                self.cde.code,
            ],
        )

        response = self.client.get(history_url)

        self.assertEqual(response.status_code, 404)

    def test_custom_widgets_render_read_only_values_without_edit_actions(self):
        attrs = {"id": "id_value", "readonly": "readonly"}
        date_html = DateWidget(attrs=attrs).render(
            "value", "2026-01-05", None
        )
        lookup_html = LookupWidget(attrs=attrs).render(
            "value", "saved", None
        )
        calculated_widget = CalculatedFieldWidget(
            script="<script>recalculate()</script>"
        )
        calculated_html = calculated_widget.render("value", "42", None)
        integer_html = PositiveIntegerInput(attrs=attrs).render(
            "ClinicalModule____CAP07SEC____CAP07Q1", 4, None
        )
        slider_html = SliderWidget(
            attrs={
                **attrs,
                "min": 1,
                "max": 10,
                "left_label": "Very Bad",
                "right_label": "Very Good",
            }
        ).render("value", 5, {"id": "id_value"})
        time_html = TimeWidget(attrs=attrs).render(
            "value", "09:15 AM", None
        )
        duration_html = DurationWidget(attrs=attrs).render(
            "value", "P1D", None
        )
        signature_html = SignatureWidget(attrs=attrs).render(
            "value", None, None
        )

        self.assertIn('readonly="readonly"', date_html)
        self.assertIn('readonly="readonly"', lookup_html)
        self.assertNotIn("lookup(", lookup_html)
        self.assertIn("recalculate()", calculated_html)
        calculated_widget._rdrf_read_only = True
        calculated_read_only_html = calculated_widget.render(
            "value", "42", None
        )
        self.assertNotIn("recalculate()", calculated_read_only_html)
        self.assertIn('readonly="readonly"', integer_html)
        self.assertIn('rdrf-cde-slider__label--start">Very Bad', slider_html)
        self.assertIn('rdrf-cde-slider__label--end">Very Good', slider_html)
        self.assertIn('type="hidden" id="id_value"', slider_html)
        self.assertIn('value="5" disabled="disabled"', slider_html)
        self.assertIn('"enabled": false', slider_html)
        self.assertNotIn('type="text"', slider_html)
        self.assertIn('readonly', time_html)
        self.assertIn('disabled', time_html)
        self.assertNotIn("setupTimeWidget", time_html)
        self.assertIn('name="value" class="time-widget"', time_html)
        self.assertIn('value="09:15 AM" disabled="disabled"', time_html)
        self.assertIn('type="number"', duration_html)
        self.assertIn('data-duration-unit="years"', duration_html)
        self.assertIn('disabled="disabled"', duration_html)
        self.assertNotIn('type="hidden"', duration_html)
        self.assertNotIn("setupDurationWidget", duration_html)
        self.assertNotIn("Clear signature", signature_html)
        self.assertIn("disable_signature();", signature_html)

        file_value = SimpleNamespace(
            name="evidence.pdf", url="/media/evidence.pdf"
        )
        with (
            patch.object(
                CustomFileInput,
                "get_filename",
                return_value="evidence.pdf",
            ),
            patch.object(
                CustomFileInput, "do_virus_check", return_value="clean"
            ),
        ):
            file_html = CustomFileInput().render(
                "evidence",
                file_value,
                {"id": "id_evidence", "disabled": "disabled"},
            )

        self.assertIn('href="/media/evidence.pdf"', file_html)
        self.assertNotIn('type="file"', file_html)
        self.assertNotIn("evidence-clear", file_html)

        from rdrf.forms.widgets.widgets import MultipleFileInput, ReadOnlySelect

        read_only_select_html = ReadOnlySelect(
            attrs={"disabled": "disabled"},
            choices=[("saved", "Saved choice")],
        ).render(
            "value",
            "saved",
            {"id": "id_value"},
        )
        self.assertIn('name="value"', read_only_select_html)
        self.assertIn('disabled="disabled"', read_only_select_html)

        multiple_file_html = MultipleFileInput(
            attrs={"disabled": "disabled"}
        ).render(
            "evidence",
            [file_value],
            {"id": "id_evidence"},
        )
        self.assertIn('name="evidence_0-index"', multiple_file_html)
        self.assertIn('disabled="disabled"', multiple_file_html)
        self.assertNotIn('type="file"', multiple_file_html)
        self.assertNotIn('evidence_0-clear', multiple_file_html)

        from django.template.loader import render_to_string

        xnat_html = render_to_string(
            "widgets/xnat_widget.html",
            {
                "id": "value",
                "value": "PROJECT;SUBJECT",
                "read_only": True,
                "project_id": "PROJECT",
                "subject_id": "SUBJECT",
                "consent_check": False,
                "xnat_enabled": False,
            },
        )
        self.assertIn('name="value"', xnat_html)
        self.assertIn('disabled="disabled"', xnat_html)

    def test_composite_and_registry_select_widgets_are_disabled(self):
        from rdrf.forms.widgets.widgets import (
            CountryWidget,
            OtherPleaseSpecifyWidget,
            ParameterisedSelectWidget,
            StateWidget,
        )

        attrs = {"disabled": "disabled"}
        render_attrs = {"id": "id_value"}
        country_html = CountryWidget(attrs=attrs).render(
            "value", "AU", render_attrs
        )
        state_html = StateWidget(attrs=attrs).render(
            "value", "AU-NSW", render_attrs
        )
        self.assertIn('disabled="disabled"', country_html)
        self.assertIn('disabled="disabled"', state_html)

        other_widget = OtherPleaseSpecifyWidget(
            main_choices=[("", "Unknown"), ("Other", "Other")],
            other_please_specify_value="Other",
            unset_value="",
            attrs=attrs,
        )
        other_html = other_widget.render("value", "Other", render_attrs)
        self.assertGreaterEqual(
            other_html.count('disabled="disabled"'), 2
        )

        class StaticParameterisedSelect(ParameterisedSelectWidget):
            def _get_items(self):
                return [("saved", "Saved value")]

        parameterised_html = StaticParameterisedSelect(
            widget_parameter="unused",
            widget_context={},
            attrs=attrs,
        ).render("value", "saved", render_attrs)
        self.assertIn('disabled="disabled"', parameterised_html)

    def test_read_only_route_rejects_post_and_delete(self):
        self.assertEqual(
            self.client.post(self.read_only_url).status_code, 405
        )
        self.assertEqual(
            self.client.delete(self.read_only_url).status_code, 405
        )

    def test_read_only_route_rejects_context_owned_by_another_patient(self):
        other_patient = Patient.objects.create(
            consent=True,
            date_of_birth="2014-01-01",
            family_name="Other",
            given_names="Patient",
        )
        other_patient.rdrf_registry.set([self.registry])
        other_context = RDRFContextManager(
            self.registry
        ).get_or_create_default_context(other_patient)
        foreign_context_url = reverse(
            "registry_form_view",
            args=[
                self.registry.code,
                self.form.pk,
                self.patient.pk,
                other_context.pk,
            ],
        )

        response = self.client.get(foreign_context_url)

        self.assertEqual(response.status_code, 302)

    def test_read_only_route_rejects_form_from_another_registry(self):
        other_registry = Registry.objects.create(code="cap07other")
        other_form = RegistryForm.objects.create(
            name="OtherModule",
            registry=other_registry,
            abbreviated_name="Other",
            sections="CAP07SEC",
        )
        foreign_form_url = reverse(
            "registry_form_view",
            args=[
                self.registry.code,
                other_form.pk,
                self.patient.pk,
                self.context.pk,
            ],
        )

        response = self.client.get(foreign_form_url)

        self.assertEqual(response.status_code, 404)

    def test_edit_route_remains_editable(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("read_only", False))

    def test_form_page_renders_section_rail_and_cards(self):
        content = self._get_page()

        # REQ-07-01: section rail with an entry per section, anchored to the
        # section card ids, and the horizontal module navigation shell.
        self.assertIn("rdrf-subnav-rail", content)
        self.assertIn('class="col-lg-3 d-none d-lg-block d-print-none"', content)
        self.assertIn("data-rdrf-module-nav", content)
        self.assertNotIn('id="sidebar"', content)
        self.assertNotIn('class="blur"', content)
        self.assertNotIn("toggleSidebar", content)
        self.assertNotIn("sidebar-button", content)
        self.assertIn('data-rdrf-module-nav-source', content)
        self.assertIn('class="col-12 rdrf-clinical-page"', content)
        self.assertRegex(
            content,
            r'(?s)class="card card-info trrf-page-header rdrf-clinical-page-header".*data-rdrf-module-nav',
        )
        self.assertRegex(
            content,
            r'(?s)data-rdrf-module-nav.*rdrf-clinical-summary.*rdrf-form-progress-summary',
        )
        self.assertIn(
            '<h1 class="rdrf-clinical-summary__title">Clinical Module</h1>',
            content,
        )
        self.assertIn('class="rdrf-form-progress-summary__value">0%</span>', content)
        self.assertIn('href="#section_CAP07SEC"', content)
        self.assertIn('href="#section_CAP07MULTI"', content)
        self.assertIn('id="section_CAP07SEC"', content)
        self.assertIn('id="section_CAP07MULTI"', content)

        # Section cards
        self.assertIn("rdrf-section-card", content)
        self.assertIn("rdrf-card__title-row", content)

        # REQ-07-02: editable fields render inside capture blocks
        self.assertIn("rdrf-capture-block", content)

    def test_form_page_renders_progress_bar(self):
        content = self._get_page()
        # complete_form_cdes configured => progress surfaced as rdrf-progress
        self.assertIn("rdrf-progress", content)
        self.assertIn('role="progressbar"', content)
        self.assertNotIn('id="show-cdes-btn"', content)
        self.assertNotIn('id="form-progress-cdes"', content)

    def test_parent_with_multiple_guardian_records_can_view_form(self):
        self.user.add_group(RDRF_GROUPS.PARENT)
        parent_for_patient = ParentGuardian.objects.create(user=self.user)
        parent_for_patient.patient.add(self.patient)
        ParentGuardian.objects.create(user=self.user)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["parent"], parent_for_patient)

    def test_parent_cannot_delete_context_from_form_page_or_endpoint(self):
        self.user.add_group(RDRF_GROUPS.PARENT)
        guardian = ParentGuardian.objects.create(user=self.user)
        guardian.patient.add(self.patient)
        context_group = ContextFormGroup.objects.create(
            registry=self.registry,
            context_type="M",
            code="CAP07_PARENT_DELETE",
            name="Parent delete test",
            abbreviated_name="Parent delete test",
        )
        ContextFormGroupItem.objects.create(
            context_form_group=context_group, registry_form=self.form
        )
        self.context.context_form_group = context_group
        self.context.save(update_fields=["context_form_group"])

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["delete_form_url"], "")
        self.assertNotContains(response, 'data-bs-target="#form_modal"')
        delete_response = self.client.delete(self.url)
        self.assertEqual(delete_response.status_code, 403)

    def test_section_rail_rendering_contract(self):
        content = self._get_page()

        # Keep the sub-navigation selector and section anchors stable while
        # the rail is extracted from the page template.
        self.assertIn('data-rdrf-subnav', content)
        self.assertIn('aria-label="Form sections"', content)
        self.assertIn('class="rdrf-clinical-rail__heading"', content)
        self.assertIn('class="rdrf-clinical-rail__items"', content)
        self.assertIn('href="#section_CAP07SEC"', content)
        self.assertIn('href="#section_CAP07MULTI"', content)

    def test_multisection_renders_nested_entry_cards_with_add_remove(self):
        content = self._get_page()
        self.assertIn("rdrf-multisection-entry", content)
        self.assertIn("rdrf-multisection-entry__toolbar", content)
        # Remove/Undo replace the old Mark for deletion checkbox; the DELETE
        # checkbox stays in a hidden wrapper so the server still receives it.
        self.assertIn("data-rdrf-formset-remove", content)
        self.assertIn("data-rdrf-formset-undo", content)
        self.assertIn('data-rdrf-formset-delete', content)
        self.assertNotIn("Mark for deletion", content)
        self.assertNotIn("delete_form(this,", content)
        # Add sits below the entries with a tooltip naming the target section
        self.assertIn("add_form(this,", content)
        self.assertIn('data-bs-toggle="tooltip"', content)
        self.assertNotIn('class="rdrf-clinical-section-label__add', content)

    def test_section_header_renders_as_supporting_text(self):
        Section.objects.filter(code="CAP07SEC").update(
            header="<p>Reasons in the last 12 months</p>"
        )
        content = self._get_page()
        self.assertIn(
            'class="rdrf-clinical-section-label__supporting-text"', content
        )
        self.assertIn("Reasons in the last 12 months", content)

    def test_no_reference_block_without_section_header(self):
        content = self._get_page()
        self.assertNotIn('class="rdrf-clinical-section-label__supporting-text"', content)

    def test_section_shell_rendering_contract(self):
        Section.objects.filter(code="CAP07SEC").update(
            header="<p>Section guidance</p>"
        )
        content = self._get_page()

        # Keep each section's anchor, title, configured supporting content,
        # and repeatable-section add hook stable while its visual shell is
        # rendered as a label-and-content composition.
        self.assertIn(
            'class="rdrf-section-card"', content
        )
        self.assertIn('data-name="CAP07SEC"', content)
        self.assertIn("Hospitalisations", content)
        self.assertIn("Section guidance", content)
        self.assertIn('class="rdrf-clinical-section-label__supporting-text"', content)
        self.assertIn('class="rdrf-section-card__body"', content)
        self.assertIn('class="rdrf-capture-block"', content)
        self.assertIn(
            "add_form(this, 'formset_CAP07MULTI')", content
        )

    def test_standard_field_rendering_contract(self):
        content = self._get_page()

        # Keep the standard CDE row's label, control and structural hooks
        # stable while the form renderer is split into partials.
        self.assertIn('class="row rdrf-cde-field invisibutton-container"', content)
        self.assertIn(
            'for="id_ClinicalModule____CAP07SEC____CAP07Q1"', content
        )
        self.assertIn("Reason for hospitalisation", content)
        self.assertIn('name="ClinicalModule____CAP07SEC____CAP07Q1"', content)
        self.assertIn('class="col-sm-3 col-form-label"', content)
        self.assertIn('class="col-sm-9 rdrf-cde-field__control"', content)

    def test_repeatable_field_rendering_contract(self):
        content = self._get_page()

        # Keep the repeatable section's management form, empty-form template,
        # and legacy add/remove hooks stable while its renderer is extracted.
        prefix = "formset_CAP07MULTI"
        self.assertIn(f'id="mgmt_{prefix}"', content)
        self.assertIn(f'id="empty_{prefix}"', content)
        self.assertIn(f'id="forms_{prefix}"', content)
        self.assertIn(
            f'name="{prefix}-__prefix__-ClinicalModule____CAP07MULTI____CAP07Q2"',
            content,
        )
        self.assertIn('class="rdrf-multisection-entry"', content)
        self.assertIn('class="rdrf-multisection-entry__fields"', content)
        self.assertIn('data-rdrf-formset-delete', content)
        self.assertNotIn(f"delete_form(this, '{prefix}')", content)
        # Add must follow the forms container, not sit in the section header
        self.assertLess(
            content.index(f'id="forms_{prefix}"'),
            content.index(f"add_form(this, '{prefix}')"),
        )

    def test_form_action_rendering_contract(self):
        content = self._get_page()

        self.assertIn('class="rdrf-form-actions rdrf-form-actions--top"', content)
        self.assertIn(
            'class="rdrf-form-actions rdrf-form-actions--footer"', content
        )
        self.assertEqual(content.count('id="submit-btn"'), 1)
        self.assertEqual(content.count('data-rdrf-submit-btn form="main-form"'), 2)
        self.assertIn('form="main-form"', content)
        self.assertIn("Save and exit", content)
        self.assertIn("Cancel", content)


class ParentClinicalModuleNavigationTest(TestCase):
    databases = ["default", "clinical"]

    def setUp(self):
        self.registry = Registry.objects.create(code="cap07nav")
        self.registry.add_feature(RegistryFeatures.CONTEXTS)
        self.navigation_cde = CommonDataElement.objects.create(
            code="CAP07NAVQ1",
            name="Navigation question",
            abbreviated_name="Navigation question",
            datatype="string",
        )
        Section.objects.create(
            code="CAP07NAVSEC",
            display_name="Navigation section",
            abbreviated_name="Navigation",
            elements="CAP07NAVQ1",
        )
        self.form = RegistryForm.objects.create(
            name="NavigationModule",
            registry=self.registry,
            abbreviated_name="Navigation",
            sections="CAP07NAVSEC",
            position=1,
        )
        self.cfg = ContextFormGroup.objects.create(
            registry=self.registry,
            context_type="M",
            code="NAV_CFG",
            name="Navigation contexts",
            abbreviated_name="Navigation",
            sort_order=99,
        )
        ContextFormGroupItem.objects.create(
            context_form_group=self.cfg, registry_form=self.form
        )
        self.user = CustomUser.objects.create(
            username=str(uuid.uuid4()), is_active=True
        )
        self.user.add_group(RDRF_GROUPS.PARENT)
        self.user.registry.set([self.registry])
        self.patient = Patient.objects.create(
            consent=True,
            date_of_birth="2015-01-01",
            family_name="Nav",
            given_names="Parent",
        )
        self.patient.rdrf_registry.set([self.registry])

    def _launcher(self, current_form_name="Demographics"):
        return RDRFContextLauncherComponent(
            self.user,
            self.registry,
            self.patient,
            current_form_name=current_form_name,
        )

    def _context(self, last_updated):
        context = RDRFContext.objects.create(
            registry=self.registry,
            context_form_group=self.cfg,
            object_id=self.patient.pk,
            content_type=ContentType.objects.get_for_model(self.patient),
        )
        RDRFContext.objects.filter(pk=context.pk).update(
            last_updated=last_updated
        )
        return context

    def _second_form(self):
        second_form = RegistryForm.objects.create(
            name="NavigationFollowupModule",
            registry=self.registry,
            abbreviated_name="Follow-up navigation",
            sections="CAP07NAVSEC",
            position=2,
        )
        ContextFormGroupItem.objects.create(
            context_form_group=self.cfg, registry_form=second_form
        )
        return second_form

    def test_parent_multiple_cfg_exposes_each_form_in_position_order(self):
        second_form = self._second_form()
        older = self._context(timezone.now() - timedelta(days=2))
        latest = self._context(timezone.now() - timedelta(days=1))

        with patch.object(
            self.patient, "get_form_timestamp", return_value=None
        ), patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=50,
        ):
            groups = self._launcher()._get_parent_context_form_groups()

        self.assertEqual(len(groups), 1)
        forms = groups[0][1].forms
        self.assertEqual([form.text for form in forms], [
            self.form.nice_name,
            second_form.nice_name,
        ])
        self.assertEqual(
            [form.url for form in forms],
            [
                self.form.get_link(self.patient, latest),
                second_form.get_link(self.patient, latest),
            ],
        )
        self.assertNotEqual(forms[0].url, self.form.get_link(self.patient, older))
        self.assertNotEqual(forms[1].url, second_form.get_link(self.patient, older))

    def test_parent_empty_multiple_cfg_is_hidden_and_due_uses_add_link(self):
        second_form = self._second_form()
        add_url, add_text = self.cfg.get_add_action(self.patient)
        with patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            empty_groups = self._launcher()._get_parent_context_form_groups()
        self.assertEqual(empty_groups, [])

        context = self._context(timezone.now() - timedelta(days=1))
        LongitudinalFollowup.objects.create(
            name="Navigation followup",
            context_form_group=self.cfg,
            frequency=timedelta(days=1),
            debounce=timedelta(days=1),
        )
        with patch.object(
            self.patient,
            "get_form_timestamp",
            return_value=(timezone.now() - timedelta(days=2)).isoformat(),
        ), patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            due_groups = self._launcher()._get_parent_context_form_groups()
        due_forms = due_groups[0][1].forms
        self.assertEqual([form.url for form in due_forms], [add_url, add_url])
        self.assertEqual(
            [form.text for form in due_forms],
            [self.form.nice_name, second_form.nice_name],
        )
        self.assertNotEqual(due_forms[0].text, add_text)
        self.assertNotEqual(due_forms[0].url, self.form.get_link(self.patient, context))

    def test_parent_add_target_is_active_for_current_form(self):
        with patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            empty_forms = self._launcher(
                self.form.name
            )._get_parent_context_form_groups()[0][1].forms
        self.assertTrue(empty_forms[0].current)

        self._context(timezone.now() - timedelta(days=1))
        followup = LongitudinalFollowup.objects.create(
            name="Navigation active followup",
            context_form_group=self.cfg,
            frequency=timedelta(days=1),
            debounce=timedelta(days=1),
        )
        LongitudinalFollowupEntry.objects.create(
            longitudinal_followup=followup,
            patient=self.patient,
            state=LongitudinalFollowupQueueState.PENDING,
            send_at=timezone.now(),
        )
        with patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            due_forms = self._launcher(
                self.form.name
            )._get_parent_context_form_groups()[0][1].forms
        self.assertTrue(due_forms[0].current)

    def test_parent_due_statuses_use_add_link(self):
        context = self._context(timezone.now() - timedelta(days=1))
        followup = LongitudinalFollowup.objects.create(
            name="Navigation status followup",
            context_form_group=self.cfg,
            frequency=timedelta(days=1),
            debounce=timedelta(days=1),
        )
        add_url, _ = self.cfg.get_add_action(self.patient)
        now = timezone.now()

        for status, send_at in (
            ("due-soon", now + timedelta(days=7)),
            ("due-now", now),
            ("overdue", now - timedelta(days=1)),
        ):
            with self.subTest(status=status):
                LongitudinalFollowupEntry.objects.create(
                    longitudinal_followup=followup,
                    patient=self.patient,
                    state=LongitudinalFollowupQueueState.PENDING,
                    send_at=send_at,
                )
                with patch(
                    "rdrf.forms.components.FormProgress.get_form_progress",
                    return_value=100,
                ):
                    groups = self._launcher()._get_parent_context_form_groups()

                self.assertEqual(groups[0][1].forms[0].url, add_url)
                LongitudinalFollowupEntry.objects.filter(
                    longitudinal_followup=followup,
                    patient=self.patient,
                ).delete()

    def test_parent_complete_module_with_future_due_date_is_hidden(self):
        context = self._context(timezone.now() - timedelta(days=1))
        LongitudinalFollowup.objects.create(
            name="Navigation future followup",
            context_form_group=self.cfg,
            frequency=timedelta(days=30),
            debounce=timedelta(days=1),
        )
        with patch.object(
            self.patient,
            "get_form_timestamp",
            return_value=timezone.now().isoformat(),
        ), patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            groups = self._launcher()._get_parent_context_form_groups()

        self.assertEqual(groups, [])
        self.assertNotEqual(
            self.form.get_link(self.patient, context),
            self.cfg.get_add_action(self.patient)[0],
        )

    def test_parent_complete_or_unstarted_modules_are_hidden(self):
        context = self._context(timezone.now() - timedelta(days=1))
        for progress, timestamp in (
            (100, timezone.now().isoformat()),
            (0, None),
        ):
            with self.subTest(progress=progress), patch.object(
                self.patient, "get_form_timestamp", return_value=timestamp
            ), patch(
                "rdrf.forms.components.FormProgress.get_form_progress",
                return_value=progress,
            ):
                self.assertEqual(
                    self._launcher()._get_parent_context_form_groups(), []
                )
                current_forms = self._launcher(
                    self.form.name
                )._get_parent_context_form_groups()[0][1].forms
                self.assertEqual(len(current_forms), 1)
                self.assertTrue(current_forms[0].current)

        with patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            current_forms = RDRFContextLauncherComponent(
                self.user,
                self.registry,
                self.patient,
                current_form_name=self.form.name,
                current_rdrf_context_model=context,
            )._get_parent_context_form_groups()[0][1].forms
        self.assertEqual(
            current_forms[0].url, self.form.get_link(self.patient, context)
        )
        self.assertTrue(current_forms[0].current)

    def test_parent_groups_fixed_modules_before_multiple_modules(self):
        fixed_form = RegistryForm.objects.create(
            name="NavigationFixedModule",
            registry=self.registry,
            abbreviated_name="Fixed navigation",
            sections="CAP07NAVSEC",
            position=3,
        )
        fixed_cfg = ContextFormGroup.objects.create(
            registry=self.registry,
            context_type="F",
            code="NAV_FIXED_CFG",
            name="Fixed navigation contexts",
            abbreviated_name="Fixed navigation",
            sort_order=1,
        )
        fixed_form.complete_form_cdes.set([self.navigation_cde])
        excluded_fixed_form = RegistryForm.objects.create(
            name="NavigationFixedWithoutProgress",
            registry=self.registry,
            abbreviated_name="Fixed without progress",
            sections="CAP07NAVSEC",
            position=4,
        )
        ContextFormGroupItem.objects.create(
            context_form_group=fixed_cfg, registry_form=fixed_form
        )
        ContextFormGroupItem.objects.create(
            context_form_group=fixed_cfg,
            registry_form=excluded_fixed_form,
        )
        second_form = self._second_form()
        self._context(timezone.now() - timedelta(days=1))

        with patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=50,
        ):
            groups = self._launcher()._get_parent_context_form_groups()

        self.assertEqual([group[1].name for group in groups], [
            fixed_cfg.name,
            self.cfg.name,
        ])
        self.assertEqual(groups[0][1].forms[0].text, fixed_form.nice_name)
        self.assertEqual(len(groups[0][1].forms), 1)
        self.assertEqual(
            [form.text for form in groups[1][1].forms],
            [self.form.nice_name, second_form.nice_name],
        )

        with patch(
            "rdrf.forms.components.FormProgress.get_form_progress",
            return_value=100,
        ):
            self.assertEqual(
                self._launcher()._get_parent_context_form_groups(), []
            )

    def test_non_parent_multiple_cfg_keeps_instance_launcher_links(self):
        first = self._context(timezone.now() - timedelta(days=2))
        second = self._context(timezone.now() - timedelta(days=1))
        self.user.groups.clear()

        groups = self._launcher()._get_multiple_contexts()

        launcher = groups[self.cfg.sort_order][0]
        self.assertEqual(launcher.existing_links_len, 2)
        self.assertEqual(
            {link.url for link in launcher.existing_links},
            {
                self.form.get_link(self.patient, first),
                self.form.get_link(self.patient, second),
            },
        )
