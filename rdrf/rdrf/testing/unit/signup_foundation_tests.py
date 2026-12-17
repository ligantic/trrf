from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import (
    can_access_draft,
    change_signup_contact_email,
    consume_resume_token,
    create_signup,
    find_resume_signup,
    issue_resume_token,
    set_email_verified,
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
            reverse("signup_continue", args=[self.signup.pk]),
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
        verify.assert_not_called()
        response = self.client.post(
            url, {**data, "g-recaptcha-response": "bad-token"}
        )
        self.assertContains(response, "reCAPTCHA")
        verify.assert_called_once_with("bad-token")
        self.assertEqual(len(mail.outbox), 0)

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
        client.get(url)
        response = client.post(
            url,
            {
                "token": secret,
                "csrfmiddlewaretoken": client.cookies[
                    settings.CSRF_COOKIE_NAME
                ].value,
            },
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
