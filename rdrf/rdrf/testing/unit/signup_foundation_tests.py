from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import (
    consume_resume_token,
    create_signup,
    find_resume_signup,
    issue_resume_token,
    set_email_verified,
    transition_signup,
    update_signup_payload,
)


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

    def test_update_requires_expected_revision(self):
        signup = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "person@example.com",
            "Person",
            "registry.signup.v1",
        )

        updated = update_signup_payload(
            signup,
            1,
            {"given_name": "Updated"},
            current_step="details",
        )
        self.assertEqual(updated.revision, 2)

        with self.assertRaises(ValidationError):
            update_signup_payload(
                signup,
                1,
                {"given_name": "Stale"},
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

        self.assertTrue(
            consume_resume_token(signup, secret, "new-session")
        )
        self.assertFalse(
            consume_resume_token(signup, secret, "other-session")
        )

    def test_state_and_email_transitions_are_independent(self):
        signup = create_signup(
            self.registry,
            SignupWorkflow.ROLE_PATIENT,
            "person@example.com",
            "Person",
            "registry.signup.v1",
        )

        transition_signup(signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True)
        set_email_verified(signup)
        transition_signup(signup, SignupWorkflow.SIGNUP_FINALISING)
        transition_signup(signup, SignupWorkflow.SIGNUP_COMPLETE)

        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_COMPLETE)
        self.assertEqual(signup.email_state, SignupWorkflow.EMAIL_VERIFIED)
        self.assertTrue(signup.is_normal_access_allowed())
        self.assertFalse(signup.requires_onboarding_gate())
