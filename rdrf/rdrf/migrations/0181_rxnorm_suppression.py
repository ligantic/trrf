from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("rdrf", "0180_rxnormrelease_catalog_data_retained"),
    ]

    operations = [
        migrations.AddField(
            model_name="rxnormconcept",
            name="suppression",
            field=models.CharField(default="N", max_length=1),
        ),
        migrations.AddField(
            model_name="rxnormsearchname",
            name="suppression",
            field=models.CharField(default="N", max_length=1),
        ),
    ]
