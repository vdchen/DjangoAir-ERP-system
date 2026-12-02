from decimal import Decimal

from django.db import migrations, models

from apps.integrations.migration_helpers import (
    add_check_constraint_not_valid,
    create_index_concurrently,
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("copilot", "0002_rebookingproposal_expires_at_and_more"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="uq_rebooking_confirmed_ticket",
                        table_name="copilot_rebookingproposal",
                        columns_sql='"original_ticket_id"',
                        unique=True,
                        where_sql="\"status\" = 'CONFIRMED'",
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="copilot_rebookingproposal",
                        constraint_name="chk_rebooking_fare_diff_nonneg",
                        check_sql='"fare_difference" >= 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="rebookingproposal",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(("status", "CONFIRMED")),
                        fields=("original_ticket",),
                        name="uq_rebooking_confirmed_ticket",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="rebookingproposal",
                    constraint=models.CheckConstraint(
                        condition=models.Q(fare_difference__gte=Decimal("0.00")),
                        name="chk_rebooking_fare_diff_nonneg",
                    ),
                ),
            ],
        ),
    ]
