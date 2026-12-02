from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("copilot", "0003_proposal_constraints"),
    ]

    operations = [
        # safe-migration: choices-only CharField update (no DB DDL)
        migrations.AlterField(
            model_name="rebookingproposal",
            name="status",
            field=models.CharField(
                choices=[
                    ("PENDING_CONFIRMATION", "Pending Confirmation"),
                    ("CONFIRMED", "Confirmed"),
                    ("REJECTED", "Rejected"),
                    ("SUPERSEDED", "Superseded"),
                ],
                db_index=True,
                default="PENDING_CONFIRMATION",
                max_length=28,
            ),
        ),
    ]
