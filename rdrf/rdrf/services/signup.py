import hashlib
import json
import secrets
import unicodedata
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.helpers.utils import make_full_url
from rdrf.models.workflow_models import (
    SignupAuditEvent,
    SignupResumeRateLimit,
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
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValidationError("Signup payload is not valid JSON.") from exc

    if len(encoded) > MAX_SIGNUP_PAYLOAD_BYTES:
        raise ValidationError("Signup payload exceeds the 64 KB limit.")

    def inspect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValidationError(
                        "Signup payload keys must be strings."
                    )
                if key.strip().casefold() in FORBIDDEN_PAYLOAD_KEYS:
                    raise ValidationError(
                        "Signup payload contains an authentication secret."
                    )
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(payload)


def hash_secret(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def is_resume_eligible(signup, now=None):
    now = now or timezone.now()
    return (
        getattr(settings, "SIGNUP_ACCESS_GATE_ENABLED", False)
        and signup.is_feature_enabled()
        and signup.signup_state
        in (SignupWorkflow.SIGNUP_DRAFT, SignupWorkflow.SIGNUP_SUBMITTED)
        and (signup.expires_at is None or signup.expires_at > now)
    )


def _resume_token_hash(signup, secret):
    return salted_hmac(
        "rdrf.signup.resume",
        f"{signup.pk}:{normalize_email(signup.contact_email)}:{secret}",
        algorithm="sha256",
    ).hexdigest()


def can_access_draft(signup, session_key, user=None):
    if not is_resume_eligible(signup):
        return False
    if (
        user is not None
        and user.is_authenticated
        and signup.initiating_user_id != user.pk
    ):
        return False
    if (
        user is not None
        and user.is_authenticated
        and signup.initiating_user_id == user.pk
        and signup.email_state == SignupWorkflow.EMAIL_VERIFIED
    ):
        return True
    return bool(
        session_key
        and signup.original_session_key_hash
        and constant_time_compare(
            signup.original_session_key_hash, hash_secret(session_key)
        )
    )


@transaction.atomic
def create_signup(
    registry,
    initiating_role,
    contact_email,
    contact_surname,
    payload_schema,
    payload=None,
    initiating_user=None,
    original_session_key=None,
    expires_at=None,
):
    if not getattr(
        settings, "SIGNUP_ACCESS_GATE_ENABLED", False
    ) or not registry.has_feature(RegistryFeatures.SIGNUP):
        raise ValidationError("Signup is not enabled for this registry.")
    if initiating_role not in (
        SignupWorkflow.ROLE_PATIENT,
        SignupWorkflow.ROLE_CARER,
    ):
        raise ValidationError("Invalid initiating role.")

    contact_email = normalize_email(contact_email)
    contact_surname = normalize_surname(contact_surname)
    validate_email(contact_email)
    if not contact_surname or len(contact_surname) > 150:
        raise ValidationError("A valid contact surname is required.")
    if not payload_schema or len(payload_schema) > 200:
        raise ValidationError("A valid payload schema is required.")
    if payload is None:
        payload = {}
    validate_signup_payload(payload)
    session_hash = (
        hash_secret(original_session_key) if original_session_key else ""
    )
    signup = SignupWorkflow.objects.create(
        registry=registry,
        initiating_role=initiating_role,
        contact_email=contact_email,
        contact_surname=contact_surname,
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
def update_signup_payload(
    signup,
    expected_revision,
    payload,
    current_step="",
    actor=None,
    session_key=None,
):
    locked = SignupWorkflow.objects.select_for_update().get(pk=signup.pk)
    if not can_access_draft(locked, session_key, actor):
        raise PermissionDenied("You cannot access this signup draft.")
    if locked.signup_state != SignupWorkflow.SIGNUP_DRAFT:
        raise ValidationError("Only a draft can be edited.")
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
    if to_state in (
        SignupWorkflow.SIGNUP_FINALISING,
        SignupWorkflow.SIGNUP_COMPLETE,
    ):
        if locked.email_state != SignupWorkflow.EMAIL_VERIFIED:
            raise ValidationError("Email verification is required.")
        if (
            locked.initiating_role == SignupWorkflow.ROLE_CARER
            and locked.patient_review_state != SignupWorkflow.REVIEW_APPROVED
        ):
            raise ValidationError("Patient approval is required.")
    if (
        to_state == SignupWorkflow.SIGNUP_COMPLETE
        and locked.finalisation_state != SignupWorkflow.FINALISATION_COMPLETE
    ):
        raise ValidationError("Finalisation must be complete.")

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


def find_resume_signup(
    registry, initiating_role, contact_email, contact_surname
):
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
    ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))

    candidates = list(candidates)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (item.updated_at, str(item.id)),
    )


@transaction.atomic
def issue_resume_token(signup, lifetime_minutes=30):
    signup = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if not is_resume_eligible(signup):
        raise ValidationError("Signup is not eligible for resume.")
    if lifetime_minutes <= 0 or lifetime_minutes > 30:
        raise ValidationError("Invalid resume token lifetime.")
    secret = secrets.token_urlsafe(32)
    token = SignupResumeToken.objects.create(
        signup=signup,
        token_hash=_resume_token_hash(signup, secret),
        expires_at=timezone.now() + timedelta(minutes=lifetime_minutes),
    )
    SignupAuditEvent.objects.create(
        signup=signup,
        action="resume_issued",
        metadata={"token_id": str(token.id)},
    )
    return secret


@transaction.atomic
def consume_resume_token(signup, secret, original_session_key=None, user=None):
    if not secret or not original_session_key:
        return False
    signup = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if not is_resume_eligible(signup):
        return False
    if signup.initiating_user_id:
        if not (
            user is not None
            and user.is_authenticated
            and signup.initiating_user_id == user.pk
        ):
            return False
    else:
        if user is not None and user.is_authenticated:
            return False
        if (
            get_user_model()
            .objects.filter(email__iexact=signup.contact_email)
            .exists()
        ):
            return False
    token_hash = _resume_token_hash(signup, secret)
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
    signup.original_session_key_hash = hash_secret(original_session_key)
    was_verified = signup.email_state == SignupWorkflow.EMAIL_VERIFIED
    signup.email_state = SignupWorkflow.EMAIL_VERIFIED
    signup.save(
        update_fields=["original_session_key_hash", "email_state", "updated_at"]
    )
    SignupAuditEvent.objects.create(
        signup=signup,
        action="resume_consumed",
        metadata={"token_id": str(token.id)},
    )
    if not was_verified:
        SignupAuditEvent.objects.create(
            signup=signup,
            actor=user if user is not None and user.is_authenticated else None,
            action="email_verified",
            from_state=SignupWorkflow.EMAIL_UNVERIFIED,
            to_state=SignupWorkflow.EMAIL_VERIFIED,
        )
    return True


@transaction.atomic
def change_signup_contact_email(signup, email, session_key=None, actor=None):
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if not can_access_draft(locked, session_key, actor):
        raise PermissionDenied("You cannot access this signup draft.")
    if locked.signup_state != SignupWorkflow.SIGNUP_DRAFT:
        raise ValidationError("Only a draft contact can be changed.")
    email = normalize_email(email)
    validate_email(email)
    if email != locked.contact_email:
        locked.resume_tokens.filter(
            used_at__isnull=True, revoked_at__isnull=True
        ).update(revoked_at=timezone.now())
        locked.contact_email = email
        locked.email_state = SignupWorkflow.EMAIL_UNVERIFIED
        locked.save(
            update_fields=["contact_email", "email_state", "updated_at"]
        )
        SignupAuditEvent.objects.create(
            signup=locked, actor=actor, action="contact_email_changed"
        )
    return locked


def unfinished_signup_for_user(user):
    if not user or not user.is_authenticated:
        return SignupWorkflow.objects.none()
    return SignupWorkflow.objects.filter(
        Q(initiating_user=user)
        | Q(
            patient_user=user,
            signup_state=SignupWorkflow.SIGNUP_SUBMITTED,
            patient_review_state=SignupWorkflow.REVIEW_PENDING,
        ),
        Q(
            signup_state__in=[
                SignupWorkflow.SIGNUP_DRAFT,
                SignupWorkflow.SIGNUP_SUBMITTED,
                SignupWorkflow.SIGNUP_FINALISING,
            ]
        )
        | Q(
            signup_state=SignupWorkflow.SIGNUP_COMPLETE,
            email_state=SignupWorkflow.EMAIL_UNVERIFIED,
        )
        | (
            Q(signup_state=SignupWorkflow.SIGNUP_COMPLETE)
            & ~Q(finalisation_state=SignupWorkflow.FINALISATION_COMPLETE)
        ),
    )


def signup_requiring_onboarding(user):
    if not getattr(settings, "SIGNUP_ACCESS_GATE_ENABLED", False):
        return None
    for signup in unfinished_signup_for_user(user).select_related("registry"):
        if signup.is_feature_enabled():
            return signup
    return None


def _resume_rate_limit(kind, value, limit, now):
    window_seconds = 15 * 60
    window = int(now.timestamp()) // window_seconds
    key = salted_hmac(
        "rdrf.signup.resume.rate",
        f"{kind}:{window}:{value}",
        algorithm="sha256",
    ).hexdigest()
    expires_at = now + timedelta(seconds=window_seconds * 2)
    with transaction.atomic():
        SignupResumeRateLimit.objects.get_or_create(
            key=key, defaults={"expires_at": expires_at}
        )
        SignupResumeRateLimit.objects.filter(pk=key).update(
            attempts=F("attempts") + 1
        )
        attempts = SignupResumeRateLimit.objects.get(pk=key).attempts
    return attempts <= limit


def request_resume(registry, role, email, surname, remote_address):
    if not getattr(
        settings, "SIGNUP_ACCESS_GATE_ENABLED", False
    ) or not registry.has_feature(RegistryFeatures.SIGNUP):
        return
    now = timezone.now()
    SignupResumeRateLimit.objects.filter(expires_at__lte=now).delete()
    if not _resume_rate_limit("ip", remote_address, 30, now):
        return
    if not _resume_rate_limit("email", normalize_email(email), 5, now):
        return
    signup = find_resume_signup(registry, role, email, surname)
    if signup is None:
        return
    try:
        secret = issue_resume_token(signup)
    except ValidationError:
        return
    url = make_full_url(reverse("signup_resume_link", args=[signup.pk]))
    url = f"{url}#{secret}"
    send_mail(
        "Continue your registration",
        f"Use this link to continue your registration:\n\n{url}\n\n"
        "The link expires in 30 minutes and can only be used once.",
        settings.DEFAULT_FROM_EMAIL,
        [signup.contact_email],
        fail_silently=False,
    )
