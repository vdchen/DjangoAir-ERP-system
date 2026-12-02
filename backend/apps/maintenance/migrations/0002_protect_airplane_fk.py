import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("maintenance", "0001_initial"),
    ]

    operations = [
        # safe-migration: ORM-only on_delete=PROTECT change (no DB DDL)
        migrations.AlterField(
            model_name="maintenancelog",
            name="airplane",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="maintenance_logs",
                to="fleet.airplane",
            ),
        ),
    ]
