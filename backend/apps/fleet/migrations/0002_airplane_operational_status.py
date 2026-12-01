from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("fleet", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="airplane",
            name="operational_status",
            field=models.CharField(
                choices=[
                    ("ACTIVE", "Active"),
                    ("IN_MAINTENANCE", "In Maintenance"),
                    ("GROUNDED", "Grounded"),
                ],
                db_index=True,
                default="ACTIVE",
                max_length=24,
            ),
        ),
    ]
