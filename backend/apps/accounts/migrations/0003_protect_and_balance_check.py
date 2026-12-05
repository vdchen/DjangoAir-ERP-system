from decimal import Decimal

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

from apps.integrations.migration_helpers import add_check_constraint_not_valid


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0002_socialaccount"),
    ]

    operations = [
        # safe-migration: ORM-only on_delete=PROTECT change (no DB DDL)
        migrations.AlterField(
            model_name="customerprofile",
            name="user",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="customer_profile",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="accounts_customerprofile",
                        constraint_name="chk_customer_profile_balance_nonneg",
                        check_sql='"balance" >= 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="customerprofile",
                    constraint=models.CheckConstraint(
                        condition=models.Q(balance__gte=Decimal("0.00")),
                        name="chk_customer_profile_balance_nonneg",
                    ),
                ),
            ],
        ),
    ]
