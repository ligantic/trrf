# Generated for signup core foundation

import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("rdrf", "0172_language_registryformtranslation"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SignupWorkflow",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("initiating_role", models.CharField(choices=[("patient", "Patient"), ("carer", "Carer")], max_length=16)),
                ("contact_email", models.EmailField(db_index=True, max_length=254)),
                ("contact_surname", models.CharField(max_length=150)),
                ("payload", models.JSONField(default=dict)),
                ("payload_schema", models.CharField(max_length=200)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("signup_state", models.CharField(choices=[("draft", "Draft"), ("submitted", "Submitted"), ("finalising", "Finalising"), ("complete", "Complete"), ("expired", "Expired"), ("cancelled", "Cancelled")], default="draft", max_length=16)),
                ("current_step", models.CharField(blank=True, max_length=64)),
                ("email_state", models.CharField(choices=[("unverified", "Unverified"), ("verified", "Verified")], default="unverified", max_length=16)),
                ("patient_review_state", models.CharField(choices=[("not_required", "Not required"), ("pending", "Pending"), ("approved", "Approved"), ("rejected", "Rejected")], default="not_required", max_length=16)),
                ("carer_access_state", models.CharField(choices=[("not_requested", "Not requested"), ("pending", "Pending"), ("approved", "Approved"), ("rejected", "Rejected"), ("revoked", "Revoked")], default="not_requested", max_length=16)),
                ("consent_state", models.CharField(choices=[("not_recorded", "Not recorded"), ("recorded", "Recorded")], default="not_recorded", max_length=16)),
                ("finalisation_state", models.CharField(choices=[("pending", "Pending"), ("in_progress", "In progress"), ("complete", "Complete"), ("failed", "Failed")], default="pending", max_length=16)),
                ("accepted_revision", models.PositiveIntegerField(blank=True, null=True)),
                ("finalisation_attempt_id", models.UUIDField(blank=True, null=True)),
                ("finalisation_error", models.TextField(blank=True)),
                ("original_session_key_hash", models.CharField(blank=True, db_index=True, max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("submitted_at", models.DateTimeField(blank=True, null=True)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("initiating_user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="initiated_signups", to=settings.AUTH_USER_MODEL)),
                ("patient_user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="patient_signups", to=settings.AUTH_USER_MODEL)),
                ("registry", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="rdrf.registry")),
            ],
            options={"ordering": ("-updated_at", "-id")},
        ),
        migrations.AddIndex(
            model_name="signupworkflow",
            index=models.Index(fields=["registry", "initiating_role", "contact_email", "contact_surname"], name="signup_lookup_idx"),
        ),
        migrations.AddIndex(
            model_name="signupworkflow",
            index=models.Index(fields=["registry", "signup_state", "email_state"], name="signup_lifecycle_idx"),
        ),
        migrations.CreateModel(
            name="SignupResumeToken",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField()),
                ("used_at", models.DateTimeField(blank=True, null=True)),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
                ("signup", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="resume_tokens", to="rdrf.signupworkflow")),
            ],
        ),
        migrations.CreateModel(
            name="SignupAuditEvent",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("action", models.CharField(max_length=64)),
                ("from_state", models.CharField(blank=True, max_length=64)),
                ("to_state", models.CharField(max_length=64, blank=True)),
                ("metadata", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("signup", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="audit_events", to="rdrf.signupworkflow")),
            ],
            options={"ordering": ("created_at",)},
        ),
    ]
