import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("rdrf", "0175_signup_existing_account_access"),
    ]

    operations = [
        migrations.CreateModel(
            name="SignupReviewDraft",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("source_revision", models.PositiveIntegerField()),
                ("invitation_sent_at", models.DateTimeField(blank=True, null=True)),
                ("draft", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="source_link", to="rdrf.signupworkflow")),
                ("source", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="review_link", to="rdrf.signupworkflow")),
            ],
        ),
    ]
