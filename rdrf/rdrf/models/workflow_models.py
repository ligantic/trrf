import logging
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.urls import reverse
from django.utils import timezone

from rdrf.events.events import EventType
from rdrf.helpers.utils import generate_token

logger = logging.getLogger(__name__)


class SignupWorkflow(models.Model):
    ROLE_PATIENT = "patient"
    ROLE_CARER = "carer"
    ROLE_CHOICES = (
        (ROLE_PATIENT, "Patient"),
        (ROLE_CARER, "Carer"),
    )

    SIGNUP_DRAFT = "draft"
    SIGNUP_SUBMITTED = "submitted"
    SIGNUP_FINALISING = "finalising"
    SIGNUP_COMPLETE = "complete"
    SIGNUP_EXPIRED = "expired"
    SIGNUP_CANCELLED = "cancelled"
    SIGNUP_STATE_CHOICES = (
        (SIGNUP_DRAFT, "Draft"),
        (SIGNUP_SUBMITTED, "Submitted"),
        (SIGNUP_FINALISING, "Finalising"),
        (SIGNUP_COMPLETE, "Complete"),
        (SIGNUP_EXPIRED, "Expired"),
        (SIGNUP_CANCELLED, "Cancelled"),
    )

    EMAIL_UNVERIFIED = "unverified"
    EMAIL_VERIFIED = "verified"
    EMAIL_STATE_CHOICES = (
        (EMAIL_UNVERIFIED, "Unverified"),
        (EMAIL_VERIFIED, "Verified"),
    )

    REVIEW_NOT_REQUIRED = "not_required"
    REVIEW_PENDING = "pending"
    REVIEW_APPROVED = "approved"
    REVIEW_REJECTED = "rejected"
    REVIEW_STATE_CHOICES = (
        (REVIEW_NOT_REQUIRED, "Not required"),
        (REVIEW_PENDING, "Pending"),
        (REVIEW_APPROVED, "Approved"),
        (REVIEW_REJECTED, "Rejected"),
    )

    ACCESS_NOT_REQUESTED = "not_requested"
    ACCESS_PENDING = "pending"
    ACCESS_APPROVED = "approved"
    ACCESS_REJECTED = "rejected"
    ACCESS_REVOKED = "revoked"
    ACCESS_STATE_CHOICES = (
        (ACCESS_NOT_REQUESTED, "Not requested"),
        (ACCESS_PENDING, "Pending"),
        (ACCESS_APPROVED, "Approved"),
        (ACCESS_REJECTED, "Rejected"),
        (ACCESS_REVOKED, "Revoked"),
    )

    CONSENT_NOT_RECORDED = "not_recorded"
    CONSENT_RECORDED = "recorded"
    CONSENT_STATE_CHOICES = (
        (CONSENT_NOT_RECORDED, "Not recorded"),
        (CONSENT_RECORDED, "Recorded"),
    )

    FINALISATION_PENDING = "pending"
    FINALISATION_IN_PROGRESS = "in_progress"
    FINALISATION_COMPLETE = "complete"
    FINALISATION_FAILED = "failed"
    FINALISATION_STATE_CHOICES = (
        (FINALISATION_PENDING, "Pending"),
        (FINALISATION_IN_PROGRESS, "In progress"),
        (FINALISATION_COMPLETE, "Complete"),
        (FINALISATION_FAILED, "Failed"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    registry = models.ForeignKey("rdrf.Registry", on_delete=models.CASCADE)
    initiating_role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    contact_email = models.EmailField(db_index=True)
    contact_surname = models.CharField(max_length=150)
    initiating_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        related_name="initiated_signups",
        on_delete=models.SET_NULL,
    )
    restrict_initiator_access = models.BooleanField(default=True)
    patient_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        related_name="patient_signups",
        on_delete=models.SET_NULL,
    )
    payload = models.JSONField(default=dict)
    payload_schema = models.CharField(max_length=200)
    revision = models.PositiveIntegerField(default=1)
    signup_state = models.CharField(
        max_length=16, choices=SIGNUP_STATE_CHOICES, default=SIGNUP_DRAFT
    )
    current_step = models.CharField(max_length=64, blank=True)
    email_state = models.CharField(
        max_length=16, choices=EMAIL_STATE_CHOICES, default=EMAIL_UNVERIFIED
    )
    patient_review_state = models.CharField(
        max_length=16,
        choices=REVIEW_STATE_CHOICES,
        default=REVIEW_NOT_REQUIRED,
    )
    carer_access_state = models.CharField(
        max_length=16,
        choices=ACCESS_STATE_CHOICES,
        default=ACCESS_NOT_REQUESTED,
    )
    consent_state = models.CharField(
        max_length=16,
        choices=CONSENT_STATE_CHOICES,
        default=CONSENT_NOT_RECORDED,
    )

    finalisation_state = models.CharField(
        max_length=16,
        choices=FINALISATION_STATE_CHOICES,
        default=FINALISATION_PENDING,
    )
    accepted_revision = models.PositiveIntegerField(blank=True, null=True)
    finalisation_attempt_id = models.UUIDField(blank=True, null=True)
    finalisation_error = models.TextField(blank=True)

    original_session_key_hash = models.CharField(
        max_length=64, blank=True, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    submitted_at = models.DateTimeField(blank=True, null=True)
    expires_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ("-updated_at", "-id")
        indexes = [
            models.Index(
                fields=("registry", "initiating_role", "contact_email", "contact_surname"),
                name="signup_lookup_idx",
            ),
            models.Index(
                fields=("registry", "signup_state", "email_state"),
                name="signup_lifecycle_idx",
            ),
        ]

    def clean(self):
        super().clean()
        from rdrf.services.signup import validate_signup_payload

        validate_signup_payload(self.payload)
        if self.accepted_revision is not None and self.accepted_revision > self.revision:
            raise ValidationError(
                {"accepted_revision": "Accepted revision cannot exceed the current revision."}
            )

    def is_feature_enabled(self):
        from rdrf.helpers.registry_features import RegistryFeatures

        return self.registry.has_feature(RegistryFeatures.SIGNUP)

    def is_normal_access_allowed(self):
        if not self.is_feature_enabled():
            return True
        if self.signup_state == self.SIGNUP_COMPLETE:
            return (
                self.email_state == self.EMAIL_VERIFIED
                and self.finalisation_state == self.FINALISATION_COMPLETE
            )
        return False

    def requires_onboarding_gate(self):
        return self.is_feature_enabled() and not self.is_normal_access_allowed()


class SignupReviewDraft(models.Model):
    source = models.OneToOneField(
        SignupWorkflow, related_name="review_link", on_delete=models.PROTECT
    )
    draft = models.OneToOneField(
        SignupWorkflow, related_name="source_link", on_delete=models.PROTECT
    )
    source_revision = models.PositiveIntegerField()
    invitation_sent_at = models.DateTimeField(blank=True, null=True)


class SignupResumeToken(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    signup = models.ForeignKey(
        SignupWorkflow,
        related_name="resume_tokens",
        on_delete=models.CASCADE,
    )
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(blank=True, null=True)
    revoked_at = models.DateTimeField(blank=True, null=True)

    def is_usable(self, at=None):
        at = at or timezone.now()
        return (
            self.used_at is None
            and self.revoked_at is None
            and self.expires_at > at
        )


class SignupResumeRateLimit(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    attempts = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)


class SignupAuditEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    signup = models.ForeignKey(
        SignupWorkflow,
        related_name="audit_events",
        on_delete=models.CASCADE,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        related_name="+",
        on_delete=models.SET_NULL,
    )
    action = models.CharField(max_length=64)
    from_state = models.CharField(max_length=64, blank=True)
    to_state = models.CharField(max_length=64, blank=True)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)


class ClinicianSignupRequest(models.Model):
    STATES = (
        ("emailed", "Emailed"),  # clinician emailed
        (
            "signed-up",
            "Signed Up",
        ),  # the clinician accepted the request and a user object was created
        ("created", "Created"),  # request created but nothing sent yet
        ("error", "Error"),  # error
        ("rejected", "Rejected"),
    )  # the clinician received the request but rejected it

    registry = models.ForeignKey("rdrf.Registry", on_delete=models.CASCADE)
    patient_id = (
        models.IntegerField()
    )  # the patient id whose clinician it is ( had import issues with Patient)
    clinician_email = models.CharField(max_length=80)
    state = models.CharField(max_length=80, choices=STATES, default="created")
    token = models.CharField(max_length=80, default=generate_token, unique=True)
    clinician_other = models.ForeignKey(
        "patients.ClinicianOther", on_delete=models.CASCADE
    )  # this is the model the parent creates with data about the clinician`1
    clinician = models.ForeignKey(
        settings.AUTH_USER_MODEL, blank=True, null=True, on_delete=models.SET_NULL
    )
    emailed_date = models.DateTimeField(null=True)
    signup_date = models.DateTimeField(null=True)

    def send_request(self):
        self._send_email()
        self.state = "emailed"
        self.emailed_date = timezone.now()
        self.save()

    def notify_participant_on_verification(self, diagnosis=""):
        from registry.patients.models import Patient

        patient = Patient.objects.get(id=self.patient_id)
        participants = self._get_participants(patient)
        event_type = EventType.PARTICIPANT_CLINICIAN_NOTIFICATION
        template_data = {
            "diagnosis": diagnosis,
            "clinician_name": self.clinican_other.clinician_name,
            "participants": participants,
            "patient_name": "%s" % patient,
        }

        from rdrf.services.io.notifications.email_notification import (
            process_notification,
        )

        process_notification(self.registry.code, event_type, template_data)

    def _get_participants(self, patient):
        from registry.patients.models import ParentGuardian

        participants = ParentGuardian.objects.filter(patient=patient)
        return ",".join(
            ["%s %s" % (pg.first_name, pg.last_name) for pg in participants]
        )

    def _send_email(self):
        from registry.patients.models import ParentGuardian, Patient

        from rdrf.events.events import EventType
        from rdrf.services.io.notifications.email_notification import (
            process_notification,
        )

        patient = Patient.objects.get(id=self.patient_id)
        try:
            parent = ParentGuardian.objects.get(patient=patient)
            participant_name = "%s %s" % (parent.first_name, parent.last_name)
        except ParentGuardian.DoesNotExist:
            participant_name = "No parent"

        patient_name = "%s %s" % (patient.given_names, patient.family_name)
        if self.clinician_other.speciality:
            speciality = self.clinician_other.speciality.name
        else:
            speciality = "Unspecified"

        template_data = {
            "speciality": speciality,
            "clinician_last_name": self.clinician_other.clinician_last_name,
            "participant_name": participant_name,
            "clinician_email": self.clinician_other.clinician_email,
            "patient_name": patient_name,
            "registration_link": self._construct_registration_link(),
        }

        process_notification(
            self.registry.code,
            EventType.CLINICIAN_SIGNUP_REQUEST,
            template_data,
        )

    def _construct_registration_link(self):
        """
        Return a link which will be sent to a clinician to activate ( become a user)
        """
        from rdrf.helpers.utils import get_site

        site_url = get_site()
        return (
            site_url
            + reverse("registration_register", args=(self.registry.code,))
            + "?t=%s" % self.token
        )

    @staticmethod
    def create(registry_model, patient_model, clinician_other, clinician_email):
        csr = ClinicianSignupRequest(
            registry=registry_model,
            patient_id=patient_model.pk,
            clinician_other=clinician_other,
            clinician_email=clinician_email,
        )
        csr.save()
        logger.debug("created ClinicianSignUpRequest OK")
        return csr
