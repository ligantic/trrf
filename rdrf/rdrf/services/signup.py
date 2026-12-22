import hashlib
import json
import secrets
import smtplib
import unicodedata
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.module_loading import import_string
from django.views.decorators.debug import sensitive_variables
from registry.patients.models import Patient

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.helpers.utils import make_full_url
from rdrf.models.workflow_models import (
    SignupAuditEvent,
    SignupResumeRateLimit,
    SignupResumeToken,
    SignupReviewDraft,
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


def _lock_user_identities():
    table = connection.ops.quote_name(get_user_model()._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")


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


def can_review_draft(source, draft, user, session_key):
    link = SignupReviewDraft.objects.filter(source=source, draft=draft).first()
    if (
        link is None
        or link.source_revision != source.revision
        or source.registry_id != draft.registry_id
        or draft.initiating_role != SignupWorkflow.ROLE_PATIENT
        or draft.email_state != SignupWorkflow.EMAIL_VERIFIED
        or not can_access_draft(draft, session_key, user)
    ):
        return False
    if user is not None and user.is_authenticated:
        return (
            user.is_active
            and not user.is_locked
            and (
                not user.require_2_fact_auth
                or getattr(user, "is_verified", lambda: False)()
            )
            and source.patient_user_id == user.pk
        )
    return source.patient_user_id is None and draft.initiating_user_id is None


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
    if initiating_user is not None:
        raise ValidationError("Accounts must be linked through verification.")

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
def create_review_draft(
    signup,
    expected_revision,
    recipient_email,
    recipient_surname,
    payload_schema,
    session_key=None,
    actor=None,
):
    source = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if not can_access_draft(source, session_key, actor):
        raise PermissionDenied("You cannot invite a reviewer.")
    if actor is not None and actor.is_authenticated and (
        not actor.is_active
        or actor.is_locked
        or (
            actor.require_2_fact_auth
            and not getattr(actor, "is_verified", lambda: False)()
        )
    ):
        raise PermissionDenied("You cannot invite a reviewer.")
    if (
        source.initiating_role != SignupWorkflow.ROLE_CARER
        or source.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or source.submitted_at is None
        or source.email_state != SignupWorkflow.EMAIL_VERIFIED
        or source.patient_review_state != SignupWorkflow.REVIEW_NOT_REQUIRED
    ):
        raise ValidationError("This signup is not available for invitation.")
    if type(expected_revision) is not int or source.revision != expected_revision:
        raise ValidationError("Signup changed; reload before inviting.")
    draft = create_signup(
        source.registry,
        SignupWorkflow.ROLE_PATIENT,
        recipient_email,
        recipient_surname,
        payload_schema,
        payload={},
        expires_at=source.expires_at,
    )
    SignupReviewDraft.objects.create(
        source=source, draft=draft, source_revision=source.revision
    )
    source.patient_review_state = SignupWorkflow.REVIEW_PENDING
    source.save(update_fields=["patient_review_state", "updated_at"])
    SignupAuditEvent.objects.create(
        signup=source,
        actor=actor if actor is not None and actor.is_authenticated else None,
        action="review_invited",
        metadata={"revision": source.revision, "review_draft": str(draft.pk)},
    )
    return draft


@transaction.atomic
@sensitive_variables("password")
def create_review_patient_account(draft, session_key, user, password, expected_revision):
    source_id = (
        SignupReviewDraft.objects.filter(draft_id=draft.pk)
        .values_list("source_id", flat=True)
        .first()
    )
    if source_id is None:
        raise PermissionDenied("Account setup is not available.")
    source = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=source_id)
    )
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=draft.pk)
    )
    link = SignupReviewDraft.objects.get(source=source, draft=locked)
    if (
        not is_resume_eligible(source)
        or source.initiating_role != SignupWorkflow.ROLE_CARER
        or source.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or source.email_state != SignupWorkflow.EMAIL_VERIFIED
        or source.patient_review_state not in (
            SignupWorkflow.REVIEW_APPROVED, SignupWorkflow.REVIEW_REJECTED,
        )
        or (
            source.patient_review_state == SignupWorkflow.REVIEW_APPROVED
            and source.accepted_revision != source.revision
        )
        or source.patient_user_id is not None
        or locked.initiating_role != SignupWorkflow.ROLE_PATIENT
        or link.source_revision != source.revision
        or locked.registry_id != source.registry_id
        or locked.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or type(expected_revision) is not int
        or locked.revision != expected_revision
    ):
        raise PermissionDenied("Account setup is not available.")
    account = create_verified_signup_account(locked, session_key, user, password)
    source.patient_user = account
    source.save(update_fields=["patient_user", "updated_at"])
    SignupAuditEvent.objects.create(
        signup=source,
        actor=account,
        action="reviewer_account_created",
        metadata={"revision": source.revision},
    )
    return account


@transaction.atomic
def update_review_replacement_contact(
    draft, expected_revision, surname, payload, actor, session_key
):
    link = SignupReviewDraft.objects.get(draft_id=draft.pk)
    source = SignupWorkflow.objects.select_for_update().get(pk=link.source_id)
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=draft.pk)
    )
    if (
        not can_review_draft(source, locked, actor, session_key)
        or source.patient_review_state != SignupWorkflow.REVIEW_REJECTED
        or source.revision != link.source_revision
        or locked.email_state != SignupWorkflow.EMAIL_VERIFIED
        or locked.signup_state != SignupWorkflow.SIGNUP_DRAFT
        or locked.payload
        or not can_access_draft(locked, session_key, actor)
    ):
        raise PermissionDenied("Replacement contact is unavailable.")
    if type(expected_revision) is not int or locked.revision != expected_revision:
        raise ValidationError("Signup changed; reload before saving.")
    surname = normalize_surname(surname)
    if not surname or len(surname) > 150:
        raise ValidationError("A valid contact surname is required.")
    locked.resume_tokens.filter(
        used_at__isnull=True, revoked_at__isnull=True
    ).update(revoked_at=timezone.now())
    locked.contact_surname = surname
    locked.save(update_fields=["contact_surname", "updated_at"])
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor if actor is not None and actor.is_authenticated else None,
        action="replacement_contact_set",
    )
    return update_signup_payload(
        locked, expected_revision, payload, current_step="details",
        actor=actor if actor is not None and actor.is_authenticated else None,
        session_key=session_key,
    )


@transaction.atomic
def reopen_review_patient_for_edit(draft, expected_revision, actor, session_key):
    link = SignupReviewDraft.objects.get(draft_id=draft.pk)
    source = SignupWorkflow.objects.select_for_update().get(pk=link.source_id)
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=draft.pk)
    )
    if (
        not can_review_draft(source, locked, actor, session_key)
        or source.patient_review_state not in (
            SignupWorkflow.REVIEW_APPROVED, SignupWorkflow.REVIEW_REJECTED,
        )
        or source.revision != link.source_revision
        or locked.patient_user_id is not None
        or locked.email_state != SignupWorkflow.EMAIL_VERIFIED
        or locked.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or not can_access_draft(locked, session_key, actor)
    ):
        raise PermissionDenied("This registration cannot be edited.")
    if type(expected_revision) is not int or locked.revision != expected_revision:
        raise ValidationError("Signup changed; reload before saving.")
    locked.signup_state = SignupWorkflow.SIGNUP_DRAFT
    locked.submitted_at = None
    locked.resume_tokens.filter(
        used_at__isnull=True, revoked_at__isnull=True
    ).update(revoked_at=timezone.now())
    locked.save(update_fields=["signup_state", "submitted_at", "updated_at"])
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor if actor is not None and actor.is_authenticated else None,
        action="state_transition",
        from_state=SignupWorkflow.SIGNUP_SUBMITTED,
        to_state=SignupWorkflow.SIGNUP_DRAFT,
        metadata={"reason": "review_patient_edited"},
    )
    draft.signup_state = locked.signup_state
    draft.submitted_at = locked.submitted_at
    return locked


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
            and (
                locked.patient_review_state != SignupWorkflow.REVIEW_APPROVED
                or locked.accepted_revision != locked.revision
                or not locked.patient_user_id
            )
        ):
            raise ValidationError("Current patient approval is required.")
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
def review_signup(
    signup, expected_revision, decision, actor, *, draft=None, session_key=None
):
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    authenticated_reviewer = (
        actor is not None
        and actor.is_authenticated
        and actor.is_active
        and not actor.is_locked
        and (
            not actor.require_2_fact_auth
            or getattr(actor, "is_verified", lambda: False)()
        )
        and locked.patient_user_id == actor.pk
    )
    if not authenticated_reviewer and not (
        draft is not None and can_review_draft(locked, draft, actor, session_key)
    ):
        raise PermissionDenied("You cannot review this signup.")
    if (
        not is_resume_eligible(locked)
        or locked.initiating_role != SignupWorkflow.ROLE_CARER
        or locked.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or locked.submitted_at is None
        or locked.email_state != SignupWorkflow.EMAIL_VERIFIED
        or locked.patient_review_state != SignupWorkflow.REVIEW_PENDING
    ):
        raise ValidationError("This signup is not available for review.")
    if type(expected_revision) is not int or locked.revision != expected_revision:
        raise ValidationError("Signup changed; reload before reviewing.")
    if decision not in (
        SignupWorkflow.REVIEW_APPROVED,
        SignupWorkflow.REVIEW_REJECTED,
    ):
        raise ValidationError("Invalid review decision.")

    locked.patient_review_state = decision
    locked.accepted_revision = (
        locked.revision if decision == SignupWorkflow.REVIEW_APPROVED else None
    )
    locked.save(
        update_fields=["patient_review_state", "accepted_revision", "updated_at"]
    )
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor if actor is not None and actor.is_authenticated else None,
        action="patient_reviewed",
        from_state=SignupWorkflow.REVIEW_PENDING,
        to_state=decision,
        metadata={"revision": locked.revision},
    )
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


def find_latest_resume_signup(registry, contact_email, candidate_roles):
    return (
        SignupWorkflow.objects.filter(
            registry=registry,
            initiating_role__in=candidate_roles,
            contact_email=normalize_email(contact_email),
            signup_state__in=[
                SignupWorkflow.SIGNUP_DRAFT,
                SignupWorkflow.SIGNUP_SUBMITTED,
            ],
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .order_by("-updated_at", "-pk")
        .first()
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
def consume_resume_token(
    signup,
    secret,
    original_session_key=None,
    user=None,
    *,
    report_existing_account=False,
):
    """Return None for a verified anonymous account conflict when requested."""
    if not secret or not original_session_key:
        return False
    signup = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if not is_resume_eligible(signup):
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

    authenticated = user is not None and user.is_authenticated
    _lock_user_identities()
    if user is not None and authenticated:
        user.refresh_from_db()
    if (
        report_existing_account
        and not authenticated
        and _matching_email_users(signup.contact_email).exists()
    ):
        token.used_at = timezone.now()
        token.save(update_fields=["used_at"])
        SignupAuditEvent.objects.create(
            signup=signup,
            action="resume_account_conflict",
            metadata={"token_id": str(token.id)},
        )
        return None
    newly_linked = False
    if signup.initiating_user_id:
        if (
            user is None
            or not authenticated
            or signup.initiating_user_id != user.pk
        ):
            return False
        if (
            normalize_email(user.email) != signup.contact_email
            or not user.is_active
            or user.is_locked
            or (
                user.require_2_fact_auth
                and not getattr(user, "is_verified", lambda: False)()
            )
        ):
            return False
    elif user is not None and authenticated:
        if not _eligible_existing_user(signup, user):
            return False
        signup.initiating_user = user
        signup.restrict_initiator_access = False
        newly_linked = True
    elif _matching_email_users(signup.contact_email).exists():
        return False

    token.used_at = timezone.now()
    token.save(update_fields=["used_at"])
    signup.original_session_key_hash = hash_secret(original_session_key)
    was_verified = signup.email_state == SignupWorkflow.EMAIL_VERIFIED
    signup.email_state = SignupWorkflow.EMAIL_VERIFIED
    signup.save(
        update_fields=[
            "original_session_key_hash",
            "email_state",
            "initiating_user",
            "restrict_initiator_access",
            "updated_at",
        ]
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
    if newly_linked:
        SignupAuditEvent.objects.create(
            signup=signup, actor=user, action="existing_account_linked"
        )
    return True


def _matching_email_users(email):
    User = get_user_model()
    ids = [
        pk
        for pk, value in User.objects.values_list("pk", "email").iterator()
        if normalize_email(value) == email
    ]
    return User.objects.filter(pk__in=ids)


def _username_is_taken(username):
    User = get_user_model()
    return any(
        normalize_email(value) == username
        for value in User.objects.values_list("username", flat=True).iterator()
    )


def _eligible_existing_user(signup, user):
    matching = _matching_email_users(signup.contact_email)
    if (
        not user.is_active
        or user.is_locked
        or user.is_staff
        or user.is_superuser
        or (
            user.require_2_fact_auth
            and not getattr(user, "is_verified", lambda: False)()
        )
        or not user.has_usable_password()
        or normalize_email(user.email) != signup.contact_email
        or matching.count() != 1
        or not matching.filter(pk=user.pk).exists()
        or Patient.objects.inactive().filter(user=user).exists()
    ):
        return False
    registries = user.registry.all()
    return (
        registries.count() == 1
        and registries.filter(pk=signup.registry_id).exists()
    )


@transaction.atomic
@sensitive_variables("password")
def create_verified_signup_account(signup, session_key, user, password):
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if (
        (user is not None and user.is_authenticated)
        or locked.initiating_user_id is not None
        or locked.email_state != SignupWorkflow.EMAIL_VERIFIED
        or not can_access_draft(locked, session_key, user)
    ):
        raise PermissionDenied("Account setup is not available.")
    User = get_user_model()
    account = User(
        username=locked.contact_email,
        email=locked.contact_email,
        is_active=True,
    )
    User._meta.get_field("username").clean(account.username, account)
    validate_password(password, account)
    account.set_password(password)
    _lock_user_identities()
    if _matching_email_users(
        locked.contact_email
    ).exists() or _username_is_taken(locked.contact_email):
        raise PermissionDenied("Account setup is not available.")
    account.save(force_insert=True)
    locked.initiating_user = account
    locked.original_session_key_hash = ""
    locked.save(
        update_fields=[
            "initiating_user",
            "original_session_key_hash",
            "updated_at",
        ]
    )
    SignupAuditEvent.objects.create(
        signup=locked, actor=account, action="account_created"
    )
    return account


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
        if locked.initiating_user_id:
            raise ValidationError("Contact changes require support.")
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


@transaction.atomic
def update_signup_contact(
    signup,
    expected_revision,
    email,
    surname,
    payload,
    current_step="",
    actor=None,
    session_key=None,
):
    locked = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup.pk)
    )
    if not can_access_draft(locked, session_key, actor):
        raise PermissionDenied("You cannot access this signup draft.")
    if locked.signup_state != SignupWorkflow.SIGNUP_DRAFT:
        raise ValidationError("Only a draft contact can be changed.")
    if locked.revision != expected_revision:
        raise ValidationError("Signup draft changed; reload before saving.")
    if locked.initiating_user_id:
        raise ValidationError("Contact changes require support.")
    surname = normalize_surname(surname)
    if not surname or len(surname) > 150:
        raise ValidationError("A valid contact surname is required.")
    validate_signup_payload(payload)
    locked = change_signup_contact_email(
        locked, email, session_key=session_key, actor=actor
    )
    if surname != locked.contact_surname:
        locked.resume_tokens.filter(
            used_at__isnull=True, revoked_at__isnull=True
        ).update(revoked_at=timezone.now())
        locked.contact_surname = surname
        locked.save(update_fields=["contact_surname", "updated_at"])
        SignupAuditEvent.objects.create(
            signup=locked, actor=actor, action="contact_surname_changed"
        )
    return update_signup_payload(
        locked,
        expected_revision,
        payload,
        current_step=current_step,
        actor=actor,
        session_key=session_key,
    )


def unfinished_signup_for_user(user):
    if not user or not user.is_authenticated:
        return SignupWorkflow.objects.none()
    return SignupWorkflow.objects.filter(
        Q(initiating_user=user, restrict_initiator_access=True)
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


def request_resume(
    registry,
    role,
    email,
    surname,
    remote_address,
    signup_id=None,
    *,
    candidate_roles=None,
    email_purpose="resume",
):
    if signup_id is not None and candidate_roles is not None:
        raise ValueError("A specific signup cannot have candidate roles.")
    if not getattr(
        settings, "SIGNUP_ACCESS_GATE_ENABLED", False
    ) or not registry.has_feature(RegistryFeatures.SIGNUP):
        return False
    now = timezone.now()
    SignupResumeRateLimit.objects.filter(expires_at__lte=now).delete()
    if not _resume_rate_limit("ip", remote_address, 30, now):
        return False
    if not _resume_rate_limit("email", normalize_email(email), 5, now):
        return False
    if signup_id is None and candidate_roles is not None:
        signup = find_latest_resume_signup(registry, email, candidate_roles)
        if signup and signup.contact_surname != normalize_surname(surname):
            signup = None
    elif signup_id is None:
        signup = find_resume_signup(registry, role, email, surname)
    else:
        signup = SignupWorkflow.objects.filter(
            pk=signup_id,
            registry=registry,
            initiating_role=role,
            contact_email=normalize_email(email),
            contact_surname=normalize_surname(surname),
            signup_state__in=[
                SignupWorkflow.SIGNUP_DRAFT,
                SignupWorkflow.SIGNUP_SUBMITTED,
            ],
        ).first()
    if signup is None:
        return False
    try:
        secret = issue_resume_token(signup)
    except ValidationError:
        return False
    url = make_full_url(reverse("signup_resume_link", args=[signup.pk]))
    url = f"{url}#{secret}"
    content = None
    handler = getattr(settings, "SIGNUP_EMAIL_CONTENT_HANDLER", None)
    if handler:
        content = import_string(handler)(signup, url, email_purpose)
    if content is None:
        content = (
            "Continue your registration",
            f"Use this link to continue your registration:\n\n{url}\n\n"
            "The link expires in 30 minutes and can only be used once.",
            None,
        )
    subject, body, html_body = content
    delivered = send_mail(
        subject,
        body,
        settings.DEFAULT_FROM_EMAIL,
        [signup.contact_email],
        fail_silently=False,
        html_message=html_body,
    )
    if delivered != 1:
        raise smtplib.SMTPException("Signup email was not accepted for delivery.")
    return True


@transaction.atomic
def reopen_signup_for_edit(
    signup, expected_revision, session_key=None, actor=None, allow_verified=False
):
    locked = SignupWorkflow.objects.select_for_update().get(pk=signup.pk)
    if not can_access_draft(locked, session_key, actor):
        raise PermissionDenied("You cannot access this signup draft.")
    if (
        locked.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or (
            locked.initiating_role == SignupWorkflow.ROLE_CARER
            and locked.patient_review_state != SignupWorkflow.REVIEW_NOT_REQUIRED
        )
        or (
            locked.email_state != SignupWorkflow.EMAIL_UNVERIFIED
            and (not allow_verified or locked.initiating_user_id is not None)
        )
    ):
        raise ValidationError("This submitted signup can no longer be edited.")
    if locked.revision != expected_revision:
        raise ValidationError("Signup draft changed; reload before saving.")

    locked.signup_state = SignupWorkflow.SIGNUP_DRAFT
    locked.submitted_at = None
    locked.resume_tokens.filter(
        used_at__isnull=True, revoked_at__isnull=True
    ).update(revoked_at=timezone.now())
    locked.save(
        update_fields=["signup_state", "submitted_at", "updated_at"]
    )
    SignupAuditEvent.objects.create(
        signup=locked,
        actor=actor,
        action="state_transition",
        from_state=SignupWorkflow.SIGNUP_SUBMITTED,
        to_state=SignupWorkflow.SIGNUP_DRAFT,
        metadata={
            "reason": (
                "edited_before_email_verification"
                if locked.email_state == SignupWorkflow.EMAIL_UNVERIFIED
                else "edited_before_account_creation"
            )
        },
    )
    signup.signup_state = locked.signup_state
    signup.submitted_at = locked.submitted_at
    return locked
