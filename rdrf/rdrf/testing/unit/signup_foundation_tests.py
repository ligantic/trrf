from datetime import timedelta
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, transaction
from django.template.loader import render_to_string
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services import signup as signup_service
from rdrf.services.signup import (
    can_access_draft,
    change_signup_contact_email,
    consume_resume_token,
    create_review_draft,
    create_review_patient_account,
    create_signup,
    create_verified_signup_account,
    find_resume_signup,
    issue_resume_token,
    reopen_signup_for_edit,
    review_signup,
    set_email_verified,
    signup_requiring_onboarding,
    transition_signup,
    update_signup_payload,
)
from rdrf.views.registration_rdrf import validate_recaptcha


@override_settings(SIGNUP_ACCESS_GATE_ENABLED=True)
class SignupFoundationTests(TestCase):
    def setUp(self):
        self.registry = Registry.objects.create(code="signtest")
        self.registry.add_feature(RegistryFeatures.SIGNUP)
        self.registry.save()

    def test_create_and_normalize_signup(self):
        signup = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "  PERSON@Example.COM ",
            "  O'Brien ",
            "registry.signup.v1",
            {"given_name": "Person"},
            original_session_key="session-secret",
        )

        self.assertEqual(signup.contact_email, "person@example.com")
        self.assertEqual(signup.contact_surname, "o'brien")
        self.assertEqual(signup.revision, 1)
        self.assertTrue(signup.original_session_key_hash)

    def test_payload_rejects_secret_and_oversized_value(self):
        with self.assertRaises(ValidationError):
            create_signup(
                self.registry,
                SignupWorkflow.ROLE_PATIENT,
                "person@example.com",
                "Person",
                "registry.signup.v1",
                {"password": "not-allowed"},
            )

        with self.assertRaises(ValidationError):
            create_signup(
                self.registry,
                SignupWorkflow.ROLE_PATIENT,
                "person@example.com",
                "Person",
                "registry.signup.v1",
                {"value": "x" * (64 * 1024)},
            )
        with self.assertRaises(ValidationError):
            create_signup(
                self.registry,
                "patient",
                "person@example.com",
                "Person",
                "registry.signup.v1",
                [],
            )

    def test_update_requires_expected_revision(self):
        signup = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "person@example.com",
            "Person",
            "registry.signup.v1",
            original_session_key="test-session",
        )

        updated = update_signup_payload(
            signup,
            1,
            {"given_name": "Updated"},
            current_step="details",
            session_key="test-session",
        )
        self.assertEqual(updated.revision, 2)

        with self.assertRaises(ValidationError):
            update_signup_payload(
                signup,
                1,
                {"given_name": "Stale"},
                session_key="test-session",
            )

    def test_resume_is_latest_matching_eligible_draft(self):
        older = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "Person@Example.com",
            "Person",
            "registry.signup.v1",
        )
        older.updated_at = timezone.now()
        older.save(update_fields=["updated_at"])

        newer = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "person@example.com",
            "Person",
            "registry.signup.v1",
        )
        found = find_resume_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            " PERSON@example.com ",
            "person",
        )

        self.assertEqual(found.pk, newer.pk)

    @patch("rdrf.services.signup.send_mail", return_value=1)
    @patch("rdrf.services.signup.make_full_url", return_value="https://example.test/")
    @patch("rdrf.services.signup.issue_resume_token", return_value="synthetic")
    def test_resume_latest_email_across_roles_checks_selected_surname(
        self, issue_token, full_url, send_mail
    ):
        patient = create_signup(
            self.registry, "patient", "person@example.test", "Older", "test.v1"
        )
        carer = create_signup(
            self.registry, "carer", "person@example.test", "Newer", "test.v1"
        )
        expired = create_signup(
            self.registry, "patient", "person@example.test", "Expired", "test.v1"
        )
        other_registry = Registry.objects.create(code="other")
        other_registry.add_feature(RegistryFeatures.SIGNUP)
        other_registry.save()
        other = create_signup(
            other_registry, "patient", "person@example.test", "Other", "test.v1"
        )
        now = timezone.now()
        SignupWorkflow.objects.filter(pk=patient.pk).update(updated_at=now)
        SignupWorkflow.objects.filter(pk=carer.pk).update(
            updated_at=now + timedelta(seconds=1)
        )
        SignupWorkflow.objects.filter(pk=expired.pk).update(
            updated_at=now + timedelta(seconds=2),
            expires_at=now - timedelta(seconds=1),
        )
        SignupWorkflow.objects.filter(pk=other.pk).update(
            updated_at=now + timedelta(seconds=3)
        )
        roles = ["patient", "carer"]
        args = (self.registry, None, " PERSON@EXAMPLE.TEST ", "Older", "127.0.0.1")
        self.assertFalse(signup_service.request_resume(*args, candidate_roles=roles))
        issue_token.assert_not_called()
        send_mail.assert_not_called()

        args = (self.registry, None, " PERSON@EXAMPLE.TEST ", "newer", "127.0.0.1")
        self.assertTrue(signup_service.request_resume(*args, candidate_roles=roles))
        self.assertEqual(issue_token.call_args.args[0].pk, carer.pk)

        args = (self.registry, None, "person@example.test", "Older", "127.0.0.1")
        self.assertTrue(signup_service.request_resume(*args, candidate_roles=["patient"]))
        self.assertEqual(issue_token.call_args.args[0].pk, patient.pk)

    def test_latest_resume_tie_is_deterministic(self):
        first = create_signup(
            self.registry, "patient", "person@example.test", "Person", "test.v1"
        )
        second = create_signup(
            self.registry, "carer", "person@example.test", "Person", "test.v1"
        )
        SignupWorkflow.objects.filter(pk__in=[first.pk, second.pk]).update(
            updated_at=timezone.now()
        )
        selected = signup_service.find_latest_resume_signup(
            self.registry, "person@example.test", ["patient", "carer"]
        )
        self.assertEqual(str(selected.pk), max(str(first.pk), str(second.pk)))

    def test_resume_token_is_single_use_and_bound_to_signup(self):
        signup = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "person@example.com",
            "Person",
            "registry.signup.v1",
        )
        secret = issue_resume_token(signup)

        self.assertTrue(consume_resume_token(signup, secret, "new-session"))
        self.assertFalse(consume_resume_token(signup, secret, "other-session"))

    def test_state_and_email_transitions_are_independent(self):
        signup = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "person@example.com",
            "Person",
            "registry.signup.v1",
        )

        transition_signup(
            signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        with self.assertRaises(ValidationError):
            transition_signup(signup, SignupWorkflow.SIGNUP_FINALISING)
        set_email_verified(signup)
        transition_signup(signup, SignupWorkflow.SIGNUP_FINALISING)
        with self.assertRaises(ValidationError):
            transition_signup(signup, SignupWorkflow.SIGNUP_COMPLETE)
        signup.finalisation_state = SignupWorkflow.FINALISATION_COMPLETE
        signup.save(update_fields=["finalisation_state"])
        transition_signup(signup, SignupWorkflow.SIGNUP_COMPLETE)

        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_COMPLETE)
        self.assertEqual(signup.email_state, SignupWorkflow.EMAIL_VERIFIED)
        self.assertTrue(signup.is_normal_access_allowed())
        self.assertFalse(signup.requires_onboarding_gate())

    def test_only_original_session_can_update_and_submitted_is_immutable(self):
        signup = create_signup(
            self.registry,
            "patient",
            "person@example.com",
            "Person",
            "registry.signup.v1",
            original_session_key="owner",
        )
        with self.assertRaises(PermissionDenied):
            update_signup_payload(
                signup, 1, {"answer": "x"}, session_key="other"
            )
        transition_signup(
            signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        with self.assertRaises(ValidationError):
            update_signup_payload(
                signup, 1, {"answer": "x"}, session_key="owner"
            )

    def test_resume_rejects_expired_cancelled_and_changed_email(self):
        signup = create_signup(
            self.registry,
            "patient",
            "person@example.com",
            "Person",
            "registry.signup.v1",
            original_session_key="owner",
        )
        secret = issue_resume_token(signup)
        change_signup_contact_email(
            signup, "new@example.com", session_key="owner"
        )
        signup.refresh_from_db()
        change_signup_contact_email(
            signup, "person@example.com", session_key="owner"
        )
        self.assertFalse(consume_resume_token(signup, secret, "new-session"))
        secret = issue_resume_token(signup)
        signup.expires_at = timezone.now() - timedelta(seconds=1)
        signup.save(update_fields=["expires_at"])
        self.assertFalse(consume_resume_token(signup, secret, "new-session"))
        signup.expires_at = timezone.now() + timedelta(days=1)
        signup.signup_state = SignupWorkflow.SIGNUP_CANCELLED
        signup.save(update_fields=["expires_at", "signup_state"])
        self.assertFalse(consume_resume_token(signup, secret, "new-session"))

    def test_existing_email_does_not_grant_anonymous_resume(self):
        get_user_model().objects.create_user(
            username="existing", email="person@example.com", password="password"
        )
        signup = create_signup(
            self.registry,
            "patient",
            "person@example.com",
            "Person",
            "registry.signup.v1",
        )
        secret = issue_resume_token(signup)
        self.assertFalse(consume_resume_token(signup, secret, "new-session"))

    def test_feature_must_be_enabled_before_creating_drafts(self):
        with override_settings(SIGNUP_ACCESS_GATE_ENABLED=False):
            with self.assertRaises(ValidationError):
                create_signup(
                    self.registry,
                    "patient",
                    "person@example.com",
                    "Person",
                    "registry.signup.v1",
                )

    def test_carer_requires_patient_approval_before_finalising(self):
        signup = create_signup(
            self.registry,
            "carer",
            "carer@example.com",
            "Carer",
            "registry.signup.v1",
        )
        transition_signup(
            signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        set_email_verified(signup)
        with self.assertRaises(ValidationError):
            transition_signup(signup, SignupWorkflow.SIGNUP_FINALISING)

    def _reviewable_carer_signup(self):
        patient = get_user_model().objects.create_user(
            username="participant@example.com",
            email="participant@example.com",
            password="Synthetic-password-123",
            is_active=True,
        )
        signup = create_signup(
            self.registry,
            "carer",
            "carer@example.com",
            "Carer",
            "registry.signup.v1",
            {"answer": "synthetic"},
            original_session_key="owner",
        )
        transition_signup(
            signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        set_email_verified(signup)
        signup.patient_user = patient
        signup.patient_review_state = SignupWorkflow.REVIEW_PENDING
        signup.save(update_fields=["patient_user", "patient_review_state"])
        return signup, patient

    def test_review_invitation_requires_verified_current_submission(self):
        signup = create_signup(
            self.registry,
            "carer",
            "carer@example.com",
            "Carer",
            "registry.carer.v1",
            {"answer": "synthetic"},
            original_session_key="owner",
        )
        transition_signup(
            signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        with self.assertRaises(ValidationError):
            create_review_draft(
                signup, signup.revision, "patient@example.com", "Patient",
                "registry.patient.v1", session_key="owner",
            )
        set_email_verified(signup)
        with self.assertRaises(PermissionDenied):
            create_review_draft(
                signup, signup.revision, "patient@example.com", "Patient",
                "registry.patient.v1", session_key="other",
            )
        with self.assertRaises(ValidationError):
            create_review_draft(
                signup, signup.revision + 1, "patient@example.com", "Patient",
                "registry.patient.v1", session_key="owner",
            )
        draft = create_review_draft(
            signup, signup.revision, "patient@example.com", "Patient",
            "registry.patient.v1", session_key="owner",
        )
        self.assertEqual(draft.payload, {})
        self.assertEqual(draft.source_link.source_id, signup.pk)
        self.assertEqual(draft.source_link.source_revision, signup.revision)
        signup.refresh_from_db()
        self.assertEqual(signup.patient_review_state, SignupWorkflow.REVIEW_PENDING)
        with self.assertRaises(ValidationError):
            create_review_draft(
                signup, signup.revision, "other@example.com", "Other",
                "registry.patient.v1", session_key="owner",
            )

    def test_review_account_requires_recipient_verification(self):
        signup = create_signup(
            self.registry, "carer", "carer@example.com", "Carer",
            "registry.carer.v1", {"answer": "synthetic"},
            original_session_key="owner",
        )
        transition_signup(
            signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        set_email_verified(signup)
        draft = create_review_draft(
            signup, signup.revision, "patient@example.com", "Patient",
            "registry.patient.v1", session_key="owner",
        )
        with self.assertRaises(PermissionDenied):
            create_review_patient_account(
                draft, "patient-session", None, "Synthetic!Pass52", draft.revision
            )
        secret = issue_resume_token(draft)
        self.assertTrue(consume_resume_token(draft, secret, "patient-session"))
        with self.assertRaises(PermissionDenied):
            create_review_patient_account(
                draft, "patient-session", None, "Synthetic!Pass52", draft.revision
            )
        draft.refresh_from_db()
        review_signup(
            signup, signup.revision, SignupWorkflow.REVIEW_APPROVED, None,
            draft=draft, session_key="patient-session",
        )
        transition_signup(draft, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True)
        with self.assertRaises(PermissionDenied):
            create_review_patient_account(
                draft, "other-session", None, "Synthetic!Pass52", draft.revision
            )
        with self.assertRaises(PermissionDenied):
            create_review_patient_account(
                draft, "patient-session", None, "Synthetic!Pass52", draft.revision + 1
            )
        account = create_review_patient_account(
            draft, "patient-session", None, "Synthetic!Pass52", draft.revision
        )
        signup.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(signup.patient_user, account)
        self.assertEqual(draft.initiating_user, account)
        self.assertEqual(draft.payload, {})
        self.assertFalse(consume_resume_token(draft, secret, "other-session"))

    def test_patient_approval_is_revision_bound_and_does_not_grant_access(self):
        signup, patient = self._reviewable_carer_signup()
        reviewed = review_signup(
            signup, signup.revision, SignupWorkflow.REVIEW_APPROVED, patient
        )
        self.assertEqual(reviewed.accepted_revision, signup.revision)
        self.assertEqual(
            reviewed.carer_access_state, SignupWorkflow.ACCESS_NOT_REQUESTED
        )
        self.assertEqual(
            reviewed.consent_state, SignupWorkflow.CONSENT_NOT_RECORDED
        )
        self.assertEqual(reviewed.payload, {"answer": "synthetic"})
        event = reviewed.audit_events.get(action="patient_reviewed")
        self.assertEqual(event.actor, patient)
        self.assertEqual(event.metadata, {"revision": signup.revision})
        with self.assertRaises(ValidationError):
            review_signup(
                signup, signup.revision, SignupWorkflow.REVIEW_REJECTED, patient
            )
        reviewed.revision += 1
        reviewed.save(update_fields=["revision"])
        with self.assertRaises(ValidationError):
            transition_signup(reviewed, SignupWorkflow.SIGNUP_FINALISING)

    def test_review_rejects_stale_or_unauthorised_requests(self):
        signup, patient = self._reviewable_carer_signup()
        stranger = get_user_model().objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="Synthetic-password-123",
            is_active=True,
        )
        with self.assertRaises(PermissionDenied):
            review_signup(
                signup, signup.revision, SignupWorkflow.REVIEW_APPROVED, stranger
            )
        patient.require_2_fact_auth = True
        with self.assertRaises(PermissionDenied):
            review_signup(
                signup, signup.revision, SignupWorkflow.REVIEW_APPROVED, patient
            )
        patient.require_2_fact_auth = False
        with self.assertRaises(ValidationError):
            review_signup(
                signup,
                signup.revision + 1,
                SignupWorkflow.REVIEW_APPROVED,
                patient,
            )
        signup.refresh_from_db()
        self.assertEqual(
            signup.patient_review_state, SignupWorkflow.REVIEW_PENDING
        )
        with self.assertRaises(ValidationError):
            reopen_signup_for_edit(
                signup, signup.revision, session_key="owner", allow_verified=True
            )

    def test_patient_rejection_does_not_accept_or_finalise_proposal(self):
        signup, patient = self._reviewable_carer_signup()
        reviewed = review_signup(
            signup, signup.revision, SignupWorkflow.REVIEW_REJECTED, patient
        )
        self.assertIsNone(reviewed.accepted_revision)
        self.assertEqual(reviewed.payload, {"answer": "synthetic"})
        self.assertEqual(
            reviewed.carer_access_state, SignupWorkflow.ACCESS_NOT_REQUESTED
        )
        with self.assertRaises(ValidationError):
            transition_signup(reviewed, SignupWorkflow.SIGNUP_FINALISING)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SIGNUP_ACCESS_GATE_ENABLED=True,
    ALLOWED_HOSTS=["testserver"],
)
class SignupAccessTests(TestCase):
    def setUp(self):
        self.registry = Registry.objects.create(code="signtest")
        self.registry.add_feature(RegistryFeatures.SIGNUP)
        self.registry.save()
        self.signup = create_signup(
            self.registry,
            "patient",
            "person@example.com",
            "Person",
            "registry.signup.v1",
            original_session_key="owner",
        )

    @patch(
        "rdrf.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_resume_delivery_is_neutral_single_use_and_session_bound(
        self, verify
    ):
        url = reverse("signup_resume_request", args=["signtest", "patient"])
        self.client.post(
            url,
            {
                "email": "wrong@example.com",
                "surname": "Person",
                "g-recaptcha-response": "captcha-token",
            },
        )
        self.assertEqual(len(mail.outbox), 0)
        response = self.client.post(
            url,
            {
                "email": "person@example.com",
                "surname": "Person",
                "g-recaptcha-response": "captcha-token",
            },
        )
        self.assertEqual(verify.call_count, 2)
        self.assertContains(response, "If the details match")
        self.assertEqual(len(mail.outbox), 1)
        link = next(word for word in mail.outbox[0].body.split() if "#" in word)
        parsed = urlsplit(link)
        self.assertEqual(self.client.get(parsed.path).status_code, 200)
        self.assertEqual(self.client.get(parsed.path).status_code, 200)
        response = self.client.post(parsed.path, {"token": parsed.fragment})
        self.assertRedirects(
            response,
            reverse("signup_account_setup", args=[self.signup.pk]),
            fetch_redirect_response=False,
        )
        self.signup.refresh_from_db()
        self.assertEqual(self.signup.email_state, SignupWorkflow.EMAIL_VERIFIED)
        self.assertTrue(self.signup.original_session_key_hash)
        self.assertTrue(
            can_access_draft(self.signup, self.client.session.session_key)
        )
        self.assertFalse(can_access_draft(self.signup, "owner"))
        self.assertEqual(
            self.client.get(
                reverse("signup_continue", args=[self.signup.pk])
            ).status_code,
            503,
        )
        self.assertEqual(
            self.client.post(
                parsed.path, {"token": parsed.fragment}
            ).status_code,
            200,
        )
        other_client = Client()
        self.assertEqual(
            other_client.get(
                reverse("signup_continue", args=[self.signup.pk])
            ).status_code,
            403,
        )

    @patch(
        "rdrf.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_rate_limit_applies_to_matching_and_nonmatching_requests(
        self, verify
    ):
        url = reverse("signup_resume_request", args=["signtest", "patient"])
        for _ in range(5):
            self.client.post(
                url,
                {
                    "email": "person@example.com",
                    "surname": "wrong",
                    "g-recaptcha-response": "captcha-token",
                },
            )
        self.client.post(
            url,
            {
                "email": "person@example.com",
                "surname": "Person",
                "g-recaptcha-response": "captcha-token",
            },
        )
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(RECAPTCHA_SITE_KEY="test-site-key")
    @patch(
        "rdrf.views.signup.validate_recaptcha", return_value={"success": False}
    )
    def test_resume_requires_valid_recaptcha(self, verify):
        url = reverse("signup_resume_request", args=["signtest", "patient"])
        response = self.client.get(url)
        self.assertContains(response, 'data-sitekey="test-site-key"')
        self.assertContains(
            response, "https://www.recaptcha.net/recaptcha/api.js"
        )
        directives = response["Content-Security-Policy"].split(";")
        for directive in ("script-src", "frame-src", "connect-src"):
            policy = next(
                item
                for item in directives
                if item.strip().startswith(f"{directive} ")
            )
            self.assertIn("https://www.recaptcha.net/recaptcha/", policy)
        data = {"email": "person@example.com", "surname": "Person"}
        response = self.client.post(url, data)
        self.assertContains(response, "reCAPTCHA")
        self.assertContains(response, 'class="alert alert-danger"')
        self.assertContains(response, 'class="form-control"', count=2)
        verify.assert_not_called()
        response = self.client.post(
            url, {**data, "g-recaptcha-response": "bad-token"}
        )
        self.assertContains(response, "reCAPTCHA")
        verify.assert_called_once_with("bad-token")
        self.assertEqual(len(mail.outbox), 0)

    def test_resume_form_shows_field_errors(self):
        response = self.client.post(
            reverse("signup_resume_request", args=["signtest", "patient"]),
            {"email": "not-an-email", "surname": "Person"},
        )
        self.assertContains(response, "Enter a valid email address.")
        self.assertContains(response, 'for="id_email"')
        self.assertContains(response, 'id="id_email_error"')
        self.assertContains(response, 'value="not-an-email"')

    def test_resume_link_does_not_load_in_context_translation_script(self):
        response = self.client.get(
            reverse("signup_resume_link", args=[self.signup.pk])
        )
        request = response.wsgi_request
        request.LANGUAGE_CODE = "pseudo"
        context = {
            "ENABLE_CROWDIN_IN_CONTEXT_TRANSLATION": True,
            "CROWDIN_IN_CONTEXT_PROJECT_ID": "test",
            "CROWDIN_IN_CONTEXT_DOMAIN": "test",
        }
        base = render_to_string("rdrf_cdes/base.html", context, request)
        signup = render_to_string("signup/resume_link.html", context, request)
        self.assertIn("cdn.crowdin.com/jipt/jipt.js", base)
        self.assertNotIn("cdn.crowdin.com/jipt/jipt.js", signup)

    @patch(
        "rdrf.views.registration_rdrf.requests.post",
        side_effect=requests.exceptions.Timeout,
    )
    def test_recaptcha_timeout_fails_closed(self, post):
        self.assertEqual(
            validate_recaptcha("captcha-token"), {"success": False}
        )

    @patch("rdrf.views.registration_rdrf.requests.post")
    def test_recaptcha_requires_boolean_success(self, post):
        post.return_value.json.return_value = {"success": "false"}
        self.assertEqual(
            validate_recaptcha("captcha-token"), {"success": False}
        )
        post.return_value.json.return_value = {"success": True}
        self.assertEqual(validate_recaptcha("captcha-token"), {"success": True})

    def test_onboarding_gate_blocks_web_and_token_api(self):
        user = get_user_model().objects.create_user(
            username="patient",
            email="patient@example.com",
            password="password",
            is_active=True,
        )
        self.signup.initiating_user = user
        self.signup.save(update_fields=["initiating_user"])
        self.client.force_login(user)
        response = self.client.get(reverse("patientslisting"))
        self.assertRedirects(
            response,
            reverse("signup_continue", args=[self.signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.client.post(reverse("patientslisting")).status_code, 403
        )
        self.assertRedirects(
            self.client.get("/report/download/1/csv"),
            reverse("signup_continue", args=[self.signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.client.get("/api/v1/countries/AU/states/").status_code, 403
        )
        token = Token.objects.create(user=user)
        client = Client(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = client.get("/api/v1/countries/AU/states/")
        self.assertEqual(response.status_code, 403)
        with override_settings(SIGNUP_ACCESS_GATE_ENABLED=False):
            response = client.get("/api/v1/countries/AU/states/")
            self.assertEqual(response.status_code, 200)

    @override_settings(CSRF_FAILURE_VIEW="django.views.csrf.csrf_failure")
    def test_resume_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        url = reverse("signup_resume_link", args=[self.signup.pk])
        self.assertEqual(
            client.post(url, {"token": "invalid"}).status_code, 403
        )
        secret = issue_resume_token(self.signup)
        response = client.get(url)
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertContains(response, 'name="referrer" content="same-origin"')
        data = {
            "token": secret,
            "csrfmiddlewaretoken": client.cookies[
                settings.CSRF_COOKIE_NAME
            ].value,
        }
        response = client.post(url, data, HTTP_ORIGIN="null")
        self.assertEqual(response.status_code, 403)
        self.signup.refresh_from_db()
        self.assertEqual(
            self.signup.email_state, SignupWorkflow.EMAIL_UNVERIFIED
        )
        response = client.post(
            url,
            data,
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 302)

    def test_gate_allows_pending_review_but_not_unsubmitted_proposal(self):
        user = get_user_model().objects.create_user(
            username="patient",
            email="patient@example.com",
            password="password",
            is_active=True,
        )
        self.signup.patient_user = user
        self.signup.patient_review_state = SignupWorkflow.REVIEW_PENDING
        self.signup.save(update_fields=["patient_user", "patient_review_state"])
        self.client.force_login(user)
        response = self.client.get(reverse("patientslisting"))
        self.assertNotEqual(response.status_code, 302)
        self.signup.signup_state = SignupWorkflow.SIGNUP_SUBMITTED
        self.signup.save(update_fields=["signup_state"])
        response = self.client.get(reverse("patientslisting"))
        self.assertRedirects(
            response,
            reverse("signup_continue", args=[self.signup.pk]),
            fetch_redirect_response=False,
        )

    def test_other_authenticated_user_cannot_use_original_session(self):
        user = get_user_model().objects.create_user(
            username="other",
            email="other@example.com",
            password="password",
            is_active=True,
        )
        self.assertFalse(can_access_draft(self.signup, "owner", user))

    def test_password_setup_requires_verified_session_and_revokes_it(self):
        setup = reverse("signup_account_setup", args=[self.signup.pk])
        link = reverse("signup_resume_link", args=[self.signup.pk])
        password = "Purple!Door52"
        data = {"new_password1": password, "new_password2": password}
        self.assertEqual(self.client.post(setup, data).status_code, 403)
        secret = issue_resume_token(self.signup)
        self.client.post(link, {"token": secret})
        self.assertEqual(Client().post(setup, data).status_code, 403)
        response = self.client.post(
            setup, {"new_password1": "a", "new_password2": "a"}
        )
        self.assertContains(response, "This password is too short.")
        self.assertContains(response, 'for="id_new_password1"')
        self.assertContains(response, 'id="id_new_password1_helptext"')
        self.assertContains(response, 'class="form-control"', count=2)
        self.assertContains(response, 'for="id_toggle-password"')
        self.assertContains(
            response, 'aria-controls="id_new_password1 id_new_password2"'
        )
        self.assertContains(response, 'type="password"', count=2)
        self.assertFalse(
            get_user_model()
            .objects.filter(email=self.signup.contact_email)
            .exists()
        )
        response = self.client.post(setup, data)
        self.assertRedirects(
            response, reverse("two_factor:login"), fetch_redirect_response=False
        )
        self.signup.refresh_from_db()
        user = self.signup.initiating_user
        self.assertEqual(user.username, self.signup.contact_email)
        self.assertTrue(user.check_password(password))
        self.assertFalse(self.signup.original_session_key_hash)
        self.assertEqual(self.client.post(setup, data).status_code, 403)
        self.assertTrue(
            self.client.login(username=user.username, password=password)
        )
        self.assertRedirects(
            self.client.get(reverse("patientslisting")),
            reverse("signup_continue", args=[self.signup.pk]),
            fetch_redirect_response=False,
        )

    def test_existing_link_requires_authentication_and_specific_token(self):
        user = get_user_model().objects.create_user(
            username="existing",
            email="PERSON@example.com",
            password="Existing!Pass52",
            is_active=True,
        )
        user.registry.add(self.registry)
        old_password = user.password
        secret = issue_resume_token(self.signup)
        link = reverse("signup_resume_link", args=[self.signup.pk])
        response = self.client.post(link, {"token": secret})
        self.assertContains(response, "could not be used")
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)
        self.client.force_login(user)
        self.client.post(link, {"token": "incorrect"})
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)
        response = self.client.post(link, {"token": secret})
        self.assertRedirects(
            response,
            reverse("signup_continue", args=[self.signup.pk]),
            fetch_redirect_response=False,
        )
        self.signup.refresh_from_db()
        user.refresh_from_db()
        self.assertEqual(self.signup.initiating_user, user)
        self.assertFalse(self.signup.restrict_initiator_access)
        self.assertEqual(user.password, old_password)
        self.assertIsNone(signup_requiring_onboarding(user))
        self.assertFalse(can_access_draft(self.signup, "owner"))
        api_token = Token.objects.create(user=user)
        api_client = Client(HTTP_AUTHORIZATION=f"Token {api_token.key}")
        self.assertEqual(
            api_client.get("/api/v1/countries/AU/states/").status_code, 200
        )
        self.assertEqual(
            self.client.get(
                reverse("signup_account_setup", args=[self.signup.pk])
            ).status_code,
            403,
        )
        self.assertContains(
            self.client.post(link, {"token": secret}), "could not be used"
        )

    def test_other_account_or_another_draft_token_cannot_link(self):
        user = get_user_model().objects.create_user(
            username="other",
            email="other@example.com",
            password="Existing!Pass52",
            is_active=True,
        )
        user.registry.add(self.registry)
        secret = issue_resume_token(self.signup)
        self.client.force_login(user)
        link = reverse("signup_resume_link", args=[self.signup.pk])
        self.assertContains(
            self.client.post(link, {"token": secret}), "could not be used"
        )
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)

        user.email = self.signup.contact_email
        user.save(update_fields=["email"])
        another = create_signup(
            self.registry,
            "patient",
            self.signup.contact_email,
            "Person",
            "registry.signup.v1",
        )
        self.assertContains(
            self.client.post(link, {"token": issue_resume_token(another)}),
            "could not be used",
        )
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)

    def test_existing_link_rejects_exceptional_and_duplicate_accounts(self):
        user = get_user_model().objects.create_user(
            username="existing",
            email=self.signup.contact_email,
            password="Existing!Pass52",
            is_active=True,
        )
        user.registry.add(self.registry)
        secret = issue_resume_token(self.signup)
        for field in ("is_locked", "is_staff"):
            setattr(user, field, True)
            user.save(update_fields=[field])
            self.assertFalse(
                consume_resume_token(self.signup, secret, "owner", user)
            )
            setattr(user, field, False)
            user.save(update_fields=[field])
        user.is_active = False
        user.save(update_fields=["is_active"])
        self.assertFalse(
            consume_resume_token(self.signup, secret, "owner", user)
        )
        user.is_active = True
        user.require_2_fact_auth = True
        user.save(update_fields=["is_active", "require_2_fact_auth"])
        self.assertFalse(
            consume_resume_token(self.signup, secret, "owner", user)
        )
        user.require_2_fact_auth = False
        user.save(update_fields=["require_2_fact_auth"])
        with patch("rdrf.services.signup.Patient.objects.inactive") as inactive:
            inactive.return_value.filter.return_value.exists.return_value = True
            self.assertFalse(
                consume_resume_token(self.signup, secret, "owner", user)
            )
        other_registry = Registry.objects.create(code="other")
        user.registry.add(other_registry)
        self.assertFalse(
            consume_resume_token(self.signup, secret, "owner", user)
        )
        user.registry.remove(other_registry)
        get_user_model().objects.create_user(
            username="duplicate",
            email="PERSON@EXAMPLE.COM",
            password="Different!52",
            is_active=True,
        )
        self.assertFalse(
            consume_resume_token(self.signup, secret, "owner", user)
        )
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)

    def test_collision_after_verification_cannot_create_or_replace_account(
        self,
    ):
        link = reverse("signup_resume_link", args=[self.signup.pk])
        self.client.post(link, {"token": issue_resume_token(self.signup)})
        existing = get_user_model().objects.create_user(
            username="person@example.com",
            email="different@example.com",
            password="Existing!Pass52",
            is_active=True,
        )
        password_hash = existing.password
        response = self.client.post(
            reverse("signup_account_setup", args=[self.signup.pk]),
            {
                "new_password1": "Purple!Door52",
                "new_password2": "Purple!Door52",
            },
        )
        self.assertContains(response, "could not complete")
        self.signup.refresh_from_db()
        existing.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)
        self.assertEqual(existing.password, password_hash)

    def test_changing_verified_contact_requires_a_new_verification(self):
        link = reverse("signup_resume_link", args=[self.signup.pk])
        self.client.post(link, {"token": issue_resume_token(self.signup)})
        change_signup_contact_email(
            self.signup,
            "new@example.com",
            session_key=self.client.session.session_key,
        )
        response = self.client.post(
            reverse("signup_account_setup", args=[self.signup.pk]),
            {
                "new_password1": "Purple!Door52",
                "new_password2": "Purple!Door52",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(get_user_model().objects.exists())

    def test_unicode_normalized_duplicate_cannot_be_linked(self):
        user = get_user_model().objects.create_user(
            username="existing",
            email="PERSON@example.com",
            password="Existing!Pass52",
            is_active=True,
        )
        user.registry.add(self.registry)
        get_user_model().objects.create_user(
            username="duplicate",
            email="\uff50\uff45\uff52\uff53\uff4f\uff4e@example.com",
            password="Different!52",
            is_active=True,
        )
        secret = issue_resume_token(self.signup)
        self.assertFalse(
            consume_resume_token(self.signup, secret, "owner", user)
        )
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)

    @override_settings(CSRF_FAILURE_VIEW="django.views.csrf.csrf_failure")
    def test_password_setup_requires_csrf_after_verification(self):
        client = Client(enforce_csrf_checks=True)
        link = reverse("signup_resume_link", args=[self.signup.pk])
        client.get(link)
        client.post(
            link,
            {
                "token": issue_resume_token(self.signup),
                "csrfmiddlewaretoken": client.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
        )
        setup = reverse("signup_account_setup", args=[self.signup.pk])
        self.assertEqual(
            client.post(
                setup,
                {
                    "new_password1": "Purple!Door52",
                    "new_password2": "Purple!Door52",
                },
            ).status_code,
            403,
        )
        self.assertFalse(
            get_user_model()
            .objects.filter(email=self.signup.contact_email)
            .exists()
        )


@override_settings(SIGNUP_ACCESS_GATE_ENABLED=True)
class SignupIdentityRaceTests(TransactionTestCase):
    def test_account_creation_waits_for_concurrent_user_write(self):
        registry = Registry.objects.create(code="race")
        registry.add_feature(RegistryFeatures.SIGNUP)
        registry.save()
        signup = create_signup(
            registry, "patient", "person@example.com", "Person", "test.v1"
        )
        self.assertTrue(
            consume_resume_token(signup, issue_resume_token(signup), "owner")
        )
        inserted = Event()
        release = Event()
        locking = Event()
        completed = Event()
        results = []
        original_lock = signup_service._lock_user_identities

        def lock():
            locking.set()
            original_lock()

        def write_user():
            try:
                with transaction.atomic():
                    get_user_model().objects.create_user(
                        username="other",
                        email="PERSON@example.com",
                        password="Existing!Pass52",
                        is_active=True,
                    )
                    inserted.set()
                    if not release.wait(10):
                        raise TimeoutError("Concurrent writer was not released")
            except Exception as exc:
                results.append(exc)
            finally:
                close_old_connections()

        def create_account():
            try:
                create_verified_signup_account(
                    signup, "owner", None, "Purple!Door52"
                )
                results.append("unexpected account creation")
            except PermissionDenied:
                results.append("blocked")
            except Exception as exc:
                results.append(exc)
            finally:
                close_old_connections()
                completed.set()

        writer = Thread(target=write_user)
        creator = Thread(target=create_account)
        writer.start()
        try:
            self.assertTrue(inserted.wait(10))
            with patch(
                "rdrf.services.signup._lock_user_identities", side_effect=lock
            ):
                creator.start()
                self.assertTrue(locking.wait(10))
                self.assertFalse(completed.wait(0.2))
                release.set()
                creator.join(10)
        finally:
            release.set()
            writer.join(10)
            if creator.ident:
                creator.join(10)
        self.assertFalse(writer.is_alive())
        self.assertFalse(creator.is_alive())
        self.assertEqual(results, ["blocked"])
        signup.refresh_from_db()
        self.assertIsNone(signup.initiating_user_id)
