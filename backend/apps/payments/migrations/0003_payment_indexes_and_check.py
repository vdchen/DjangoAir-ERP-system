from django.db import migrations, models

from apps.integrations.migration_helpers import (
    add_check_constraint_not_valid,
    create_index_concurrently,
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("payments", "0002_payment_purpose_payment_user_alter_payment_booking"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_payment_created_at",
                        table_name="payments_payment",
                        columns_sql='"created_at"',
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_payment_user",
                        table_name="payments_payment",
                        columns_sql='"user_id"',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="payments_payment",
                        constraint_name="chk_payment_amount_nonneg",
                        check_sql='"amount" >= 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name="payment",
                    index=models.Index(fields=["created_at"], name="idx_payment_created_at"),
                ),
                migrations.AddIndex(
                    model_name="payment",
                    index=models.Index(fields=["user"], name="idx_payment_user"),
                ),
                migrations.AddConstraint(
                    model_name="payment",
                    constraint=models.CheckConstraint(
                        condition=models.Q(amount__gte=0),
                        name="chk_payment_amount_nonneg",
                    ),
                ),
            ],
        ),
    ]
