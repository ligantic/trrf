import hashlib
import json
import secrets
import unicodedata
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.workflow_models import (
    SignupAuditEvent,
    SignupResumeToken,
    SignupWorkflow,
)

MAX_SIGNUP_PAYLOAD_BYTES = 64 * 1024
FORBIDDEN_PAYLOAD_KEYS = {
    "password",
    "password1",
    "password2",
    "secret",
    "token",
    "bearer",
    "authorization",
    "cookie",
}


def normalize_email(value):
    return unicodedata.normalize("NFKC", (value or "").strip()).casefold()


def normalize_surname(value):
    return unicodedata.normalize("NFKC", (value or "").strip()).casefold()


def validate_signup_payload(payload):
    if not isinstance(payload, dict):
        raise ValidationError("Signup payload must be a JSON object.")

    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValidationError("Signup payload is not valid JSON.") from exc

    if len(encoded) > MAX_SIGNUP_PAYLOAD_BYTES:
        raise ValidationError("Signup payload exceeds the 64 KB limit.")

    def inspect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValidationError("Signup payload keys must be strings.")
                if key.strip().casefold() in FORBIDDEN_PAYLOAD_KEYS:
                    raise ValidationError("Signup payload contains an authentication secret.")
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(payload)


def hash_secret(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_signup(registry, initiating_role, contact_email, contact_surname,
                  payload_schema, payload=None, initiating_user=None,
                  original_session_key=None, expires_at=None):
    if not registry.has_feature(RegistryFeatures.SIGNUP):
        raise ValidationError("Signup is not enabled for this registry.")
    if initiating_role not in (
        SignupWorkflow.ROLE_PATIENT,
        SignupWorkflow.ROLE_CARER,
    ):
        raise ValidationError("Invalid initiating role.")

    payload = payload or {}
    validate_signup_payload(payload)
    session_hash = (
        hash_secret(original_session_key) if original_session_key else ""
    )
    signup = SignupWorkflow.objects.create(
        registry=registry,
        initiating_role=initiating_role,
        contact_email=normalize_email(contact_email),
        contact_surname=normalize_surname(contact_surname),
        initiating_user=initiating_user,
        payload=payload,
        payload_schema=payload_schema,
        original_session_key_hash=session_hash,
        expires_at=expires_at or timezone.now() + timedelta(days=30),
    )
    SignupAuditEvent.objects.create(
        signup=signup,
        actor=initiating_user,
        action="created",
        to_state=signup.signup_state,
        metadata={"role": initiating_role, "schema": payload_schema},
    )
    return signup


@transaction.atomic
def update_signup_payload(signup, expected_revision, payload, current_step="", actor=None):
    locked = SignupWorkflow.objects.select_for_update().get(pk=signup.pk)
    if locked.revision != expected_revision:
        raise ValidationError("Signup draft changed; reload before saving.")
    validate_signup_payload(payload)
    locked.payload = payload
    locked.current_step = current_step
    locked.revision += 1
    locked.save(
        update_fields=[
            "payload",
            "current_step",
            "revision",
            "updated_at",
        ]
    )
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor,
        action="payload_updated",
        metadata={"revision": locked.revision, "step": current_step},
    )
    signup.revision = locked.revision
    signup.payload = locked.payload
    signup.current_step = locked.current_step
    return locked


@transaction.atomic
def transition_signup(signup, to_state, actor=None, submitted=False):
    allowed = {
        SignupWorkflow.SIGNUP_DRAFT: {
            SignupWorkflow.SIGNUP_SUBMITTED,
            SignupWorkflow.SIGNUP_CANCELLED,
            SignupWorkflow.SIGNUP_EXPIRED,
        },
        SignupWorkflow.SIGNUP_SUBMITTED: {
            SignupWorkflow.SIGNUP_FINALISING,
            SignupWorkflow.SIGNUP_CANCELLED,
            SignupWorkflow.SIGNUP_EXPIRED,
        },
        SignupWorkflow.SIGNUP_FINALISING: {
            SignupWorkflow.SIGNUP_COMPLETE,
            SignupWorkflow.SIGNUP_CANCELLED,
            SignupWorkflow.SIGNUP_EXPIRED,
        },
        SignupWorkflow.SIGNUP_COMPLETE: set(),
        SignupWorkflow.SIGNUP_CANCELLED: set(),
        SignupWorkflow.SIGNUP_EXPIRED: set(),
    }

    locked = SignupWorkflow.objects.select_for_update().get(pk=signup.pk)
    if to_state not in allowed.get(locked.signup_state, set()):
        raise ValidationError(
            "Invalid signup state transition "
            f"{locked.signup_state} -> {to_state}."
        )

    from_state = locked.signup_state
    update_fields = ["signup_state", "updated_at"]
    locked.signup_state = to_state
    if submitted and to_state == SignupWorkflow.SIGNUP_SUBMITTED:
        locked.submitted_at = timezone.now()
        update_fields.append("submitted_at")
    locked.save(update_fields=update_fields)
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor,
        action="state_transition",
        from_state=from_state,
        to_state=to_state,
    )
    signup.signup_state = locked.signup_state
    signup.submitted_at = locked.submitted_at
    return locked


@transaction.atomic
def set_email_verified(signup, actor=None):
    locked = SignupWorkflow.objects.select_for_update().get(pk=signup.pk)
    if locked.email_state == SignupWorkflow.EMAIL_VERIFIED:
        return locked
    from_state = locked.email_state
    locked.email_state = SignupWorkflow.EMAIL_VERIFIED
    locked.save(update_fields=["email_state", "updated_at"])
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor,
        action="email_verified",
        from_state=from_state,
        to_state=locked.email_state,
    )
    signup.email_state = locked.email_state
    return locked


def find_resume_signup(registry, initiating_role, contact_email, contact_surname):
    normalized_email = normalize_email(contact_email)
    normalized_surname = normalize_surname(contact_surname)
    candidates = SignupWorkflow.objects.filter(
        registry=registry,
        initiating_role=initiating_role,
        contact_email=normalized_email,
        contact_surname=normalized_surname,
        signup_state__in=[
            SignupWorkflow.SIGNUP_DRAFT,
            SignupWorkflow.SIGNUP_SUBMITTED,
        ],
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
    )

    candidates = list(candidates)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (item.updated_at, str(item.id)),
    )


def issue_resume_token(signup, lifetime_minutes=30):
    secret = secrets.token_urlsafe(32)
    token = SignupResumeToken.objects.create(
        signup=signup,
        token_hash=hash_secret(secret),
        expires_at=timezone.now() + timedelta(minutes=lifetime_minutes),
    )
    SignupAuditEvent.objects.create(
        signup=signup,
        action="resume_issued",
        metadata={"token_id": str(token.id)},
    )
    return secret


@transaction.atomic
def consume_resume_token(signup, secret, original_session_key=None):
    token_hash = hash_secret(secret)
    token = (
        SignupResumeToken.objects.select_for_update()
        .select_related("signup")
        .filter(token_hash=token_hash)
        .first()
    )
    if token is None or token.signup_id != signup.pk or not token.is_usable():
        return False

    token.used_at = timezone.now()
    token.save(update_fields=["used_at"])
    if original_session_key:
        signup.original_session_key_hash = hash_secret(original_session_key)
        signup.save(update_fields=["original_session_key_hash", "updated_at"])
    SignupAuditEvent.objects.create(
        signup=signup,
        action="resume_consumed",
        metadata={"token_id": str(token.id)},
    )
    return True


def unfinished_signup_for_user(user):
    if not user or not user.is_authenticated:
        return SignupWorkflow.objects.none()
    return SignupWorkflow.objects.filter(
        Q(initiating_user=user) | Q(patient_user=user),
        signup_state__in=[
            SignupWorkflow.SIGNUP_DRAFT,
            SignupWorkflow.SIGNUP_SUBMITTED,
            SignupWorkflow.SIGNUP_FINALISING,
        ],
    )
