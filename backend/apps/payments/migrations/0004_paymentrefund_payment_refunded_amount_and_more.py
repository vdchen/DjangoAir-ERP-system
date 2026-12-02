import uuid
from decimal import Decimal

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

from apps.integrations.migration_helpers import (
    add_check_constraint_not_valid,
    create_index_concurrently,
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("bookings", "0004_ticket_disruption_resolution_and_more"),
        ("payments", "0003_payment_indexes_and_check"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PaymentRefund",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("amount", models.DecimalField(decimal_places=2, max_digits=12)),
                ("currency", models.CharField(default="USD", max_length=8)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PENDING", "Pending"),
                            ("SUCCEEDED", "Succeeded"),
                            ("FAILED", "Failed"),
                        ],
                        db_index=True,
                        default="PENDING",
                        max_length=20,
                    ),
                ),
                (
                    "provider",
                    models.CharField(default="cabinet_balance", max_length=40),
                ),
                (
                    "external_refund_id",
                    models.CharField(blank=True, db_index=True, max_length=128),
                ),
                ("idempotency_key", models.CharField(max_length=128, unique=True)),
                ("reason", models.CharField(blank=True, max_length=255)),
                ("failure_reason", models.CharField(blank=True, max_length=255)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("max_attempts", models.PositiveIntegerField(default=5)),
                (
                    "next_retry_at",
                    models.DateTimeField(blank=True, db_index=True, null=True),
                ),
                (
                    "created_at",
                    models.DateTimeField(
                        db_index=True, default=django.utils.timezone.now
                    ),
                ),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "booking",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="payment_refunds",
                        to="bookings.booking",
                    ),
                ),
                (
                    "payment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="refunds",
                        to="payments.payment",
                    ),
                ),
            ],
            options={
                "ordering": ["-created_at"],
            },
        ),
        migrations.AddField(
            model_name="payment",
            name="refunded_amount",
            field=models.DecimalField(
                decimal_places=2, default=Decimal("0.00"), max_digits=12
            ),
        ),
        # safe-migration: choices-only CharField update (no DB DDL)
        migrations.AlterField(
            model_name="payment",
            name="status",
            field=models.CharField(
                choices=[
                    ("PENDING", "Pending"),
                    ("SUCCEEDED", "Succeeded"),
                    ("FAILED", "Failed"),
                    ("REFUND_PENDING", "Refund Pending"),
                    ("PARTIALLY_REFUNDED", "Partially Refunded"),
                    ("REFUNDED", "Refunded"),
                ],
                db_index=True,
                default="PENDING",
                max_length=20,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="payments_payment",
                        constraint_name="chk_payment_refunded_nonneg",
                        check_sql='"refunded_amount" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="payments_payment",
                        constraint_name="chk_payment_refunded_lte_amount",
                        check_sql='"refunded_amount" <= "amount"',
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="uq_payment_one_pending_booking",
                        table_name="payments_payment",
                        columns_sql='"booking_id"',
                        unique=True,
                        where_sql="\"status\" = 'PENDING' AND \"booking_id\" IS NOT NULL",
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_payrefund_status_retry",
                        table_name="payments_paymentrefund",
                        columns_sql='"status", "next_retry_at"',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="payments_paymentrefund",
                        constraint_name="chk_payrefund_amount_pos",
                        check_sql='"amount" > 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="payment",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("refunded_amount__gte", Decimal("0.00"))),
                        name="chk_payment_refunded_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="payment",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("refunded_amount__lte", models.F("amount"))),
                        name="chk_payment_refunded_lte_amount",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="payment",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(("booking__isnull", False), ("status", "PENDING")),
                        fields=("booking",),
                        name="uq_payment_one_pending_booking",
                    ),
                ),
                migrations.AddIndex(
                    model_name="paymentrefund",
                    index=models.Index(
                        fields=["status", "next_retry_at"], name="idx_payrefund_status_retry"
                    ),
                ),
                migrations.AddConstraint(
                    model_name="paymentrefund",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("amount__gt", Decimal("0.00"))),
                        name="chk_payrefund_amount_pos",
                    ),
                ),
            ],
        ),
    ]
