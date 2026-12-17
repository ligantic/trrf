from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("rdrf", "0174_signup_resume_rate_limit"),
    ]

    operations = [
        migrations.AddField(
            model_name="signupworkflow",
            name="restrict_initiator_access",
            field=models.BooleanField(default=True),
        ),
    ]
