from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("release_checks", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="checkrun",
            name="check_suite",
            field=models.JSONField(null=True),
        ),
        migrations.AddField(
            model_name="checkrun",
            name="supplied_release_label",
            field=models.CharField(max_length=200, null=True),
        ),
        migrations.AddField(
            model_name="checkrun",
            name="wuecht_revision",
            field=models.CharField(max_length=64, null=True),
        ),
    ]
