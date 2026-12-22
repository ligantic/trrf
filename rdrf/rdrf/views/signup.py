import logging
import smtplib

from csp.decorators import csp_update
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import (
    can_access_draft,
    consume_resume_token,
    create_verified_signup_account,
    hash_secret,
    request_resume,
)
from rdrf.views.registration_rdrf import (
    registration_csp_connect_src,
    registration_csp_frame_src,
    registration_csp_script_src,
    validate_recaptcha,
)

logger = logging.getLogger(__name__)


class ResumeRequestForm(forms.Form):
    email = forms.EmailField(label=_("Email address"))
    surname = forms.CharField(label=_("Surname"), max_length=150)


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
@csp_update(
    SCRIPT_SRC=registration_csp_script_src,
    FRAME_SRC=registration_csp_frame_src,
    CONNECT_SRC=registration_csp_connect_src,
)
def resume_request(request, registry_code, role):
    registry = get_object_or_404(Registry, code=registry_code)
    if (
        not getattr(settings, "SIGNUP_ACCESS_GATE_ENABLED", False)
        or not registry.has_feature(RegistryFeatures.SIGNUP)
        or role
        not in (
            SignupWorkflow.ROLE_PATIENT,
            SignupWorkflow.ROLE_CARER,
        )
    ):
        raise Http404
    form = ResumeRequestForm(request.POST or None)
    sent = False
    if request.method == "POST" and form.is_valid():
        response_value = request.POST.get("g-recaptcha-response")
        if not response_value or not validate_recaptcha(response_value).get(
            "success", False
        ):
            form.add_error(
                None,
                _(
                    "Please complete the I'm not a robot reCAPTCHA validation and try to Submit again"
                ),
            )
        else:
            try:
                request_resume(
                    registry,
                    role,
                    form.cleaned_data["email"],
                    form.cleaned_data["surname"],
                    request.META.get("REMOTE_ADDR", ""),
                )
            except (smtplib.SMTPException, OSError) as exc:
                logger.error(
                    "Could not send signup resume email (%s)",
                    type(exc).__name__,
                )
            sent = True
    return render(
        request, "signup/resume_request.html", {"form": form, "sent": sent}
    )


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
def resume_link(request, signup_id, *, account_conflict_template=None):
    if request.method == "GET":
        response = render(
            request, "signup/resume_link.html", {"invalid": False}
        )
    else:
        signup = get_object_or_404(SignupWorkflow, pk=signup_id)
        if not request.session.session_key:
            request.session.save()
        with transaction.atomic():
            valid = consume_resume_token(
                signup,
                request.POST.get("token", ""),
                request.session.session_key,
                request.user,
                report_existing_account=account_conflict_template is not None,
            )
            if valid:
                request.session.cycle_key()
                SignupWorkflow.objects.filter(pk=signup.pk).update(
                    original_session_key_hash=hash_secret(
                        request.session.session_key
                    )
                )
        if valid is None:
            response = render(request, account_conflict_template, status=409)
        elif valid:
            signup.refresh_from_db()
            destination = (
                "signup_continue"
                if signup.initiating_user_id
                else "signup_account_setup"
            )
            response = redirect(destination, signup_id=signup.pk)
        else:
            response = render(
                request, "signup/resume_link.html", {"invalid": True}
            )
    response["Referrer-Policy"] = "same-origin"
    return response


@sensitive_post_parameters("new_password1", "new_password2")
@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
def account_setup(request, signup_id):
    signup = get_object_or_404(
        SignupWorkflow.objects.select_related("registry"), pk=signup_id
    )
    if (
        request.user.is_authenticated
        or signup.initiating_user_id is not None
        or signup.email_state != SignupWorkflow.EMAIL_VERIFIED
        or not can_access_draft(
            signup, request.session.session_key, request.user
        )
    ):
        raise PermissionDenied
    candidate = get_user_model()(
        username=signup.contact_email, email=signup.contact_email
    )
    form = SetPasswordForm(candidate, request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            create_verified_signup_account(
                signup,
                request.session.session_key,
                request.user,
                form.cleaned_data["new_password1"],
            )
        except IntegrityError:
            logger.warning(
                "Signup account creation conflicted with an existing account"
            )
            return render(request, "signup/account_setup_unavailable.html")
        except (PermissionDenied, ValidationError):
            return render(request, "signup/account_setup_unavailable.html")
        request.session.cycle_key()
        return redirect("two_factor:login")
    return render(request, "signup/account_setup.html", {"form": form})


@never_cache
@require_http_methods(["GET"])
def continue_signup(request, signup_id):
    signup = get_object_or_404(
        SignupWorkflow.objects.select_related("registry"), pk=signup_id
    )
    is_patient_review = (
        request.user.is_authenticated
        and signup.patient_user_id == request.user.pk
        and signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
        and signup.patient_review_state == SignupWorkflow.REVIEW_PENDING
        and signup.is_feature_enabled()
    )
    is_initiator_onboarding = (
        request.user.is_authenticated
        and signup.initiating_user_id == request.user.pk
        and signup.signup_state
        in (
            SignupWorkflow.SIGNUP_FINALISING,
            SignupWorkflow.SIGNUP_COMPLETE,
        )
        and signup.is_feature_enabled()
        and not signup.is_normal_access_allowed()
    )
    if (
        not is_patient_review
        and not is_initiator_onboarding
        and not can_access_draft(
            signup, request.session.session_key, request.user
        )
    ):
        raise PermissionDenied
    handler = getattr(settings, "SIGNUP_CONTINUE_HANDLER", None)
    if handler is None:
        return HttpResponse(
            _("Registration is not yet available. Please contact support."),
            status=503,
        )
    return import_string(handler)(request, signup)
