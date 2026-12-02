import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("privacy", "0001_initial"),
    ]

    operations = [
        # safe-migration: ORM-only on_delete=PROTECT change (no DB DDL)
        migrations.AlterField(
            model_name="consentrecord",
            name="user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="consent_records",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
