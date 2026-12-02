import django.db.models.deletion
from django.db import migrations, models

from apps.integrations.migration_helpers import create_index_concurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("loyalty", "0002_alter_milestransaction_tx_type"),
    ]

    operations = [
        # safe-migration: ORM-only on_delete=PROTECT change (no DB DDL)
        migrations.AlterField(
            model_name="loyaltyaccount",
            name="customer_profile",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="loyalty_account",
                to="accounts.customerprofile",
            ),
        ),
        # safe-migration: ORM-only on_delete=PROTECT change (no DB DDL)
        migrations.AlterField(
            model_name="milestransaction",
            name="account",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="transactions",
                to="loyalty.loyaltyaccount",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="uq_miles_tx_booking_accrual_refund",
                        table_name="loyalty_milestransaction",
                        columns_sql='"booking_id", "tx_type"',
                        unique=True,
                        where_sql="\"booking_id\" IS NOT NULL AND \"tx_type\" IN ('ACCRUAL', 'REFUND')",
                    )
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="milestransaction",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(
                            ("booking__isnull", False),
                            ("tx_type__in", ["ACCRUAL", "REFUND"]),
                        ),
                        fields=("booking", "tx_type"),
                        name="uq_miles_tx_booking_accrual_refund",
                    ),
                ),
            ],
        ),
    ]
