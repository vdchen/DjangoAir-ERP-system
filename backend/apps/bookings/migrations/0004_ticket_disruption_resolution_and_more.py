from decimal import Decimal

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

from apps.integrations.migration_helpers import (
    add_check_constraint_not_valid,
    create_index_concurrently,
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("bookings", "0003_protect_indexes_constraints"),
        ("fleet", "0002_airplane_operational_status"),
        ("flights", "0002_flight_option_check_constraints"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="ticket",
            name="disruption_resolution",
            field=models.CharField(
                choices=[
                    ("NONE", "None"),
                    ("REFUNDED", "Refunded"),
                    ("REBOOKED", "Rebooked"),
                ],
                default="NONE",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="ticket",
            name="rebooked_to_booking",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="rebooked_from_tickets",
                to="bookings.booking",
            ),
        ),
        migrations.AddField(
            model_name="ticket",
            name="refunded_amount",
            field=models.DecimalField(
                decimal_places=2, default=Decimal("0.00"), max_digits=10
            ),
        ),
        # safe-migration: choices-only CharField update (no DB DDL)
        migrations.AlterField(
            model_name="booking",
            name="status",
            field=models.CharField(
                choices=[
                    ("RESERVED", "Reserved"),
                    ("PAID", "Paid"),
                    ("PARTIALLY_CANCELLED", "Partially Cancelled"),
                    ("CANCELLED", "Cancelled"),
                ],
                db_index=True,
                default="RESERVED",
                max_length=20,
            ),
        ),
        # safe-migration: choices-only CharField update (no DB DDL)
        migrations.AlterField(
            model_name="ticket",
            name="status",
            field=models.CharField(
                choices=[
                    ("RESERVED", "Reserved"),
                    ("PAID", "Paid"),
                    ("CHECKED_IN", "Checked In"),
                    ("BOARDED", "Boarded"),
                    ("DISRUPTED", "Disrupted"),
                    ("CANCELLED", "Cancelled"),
                ],
                db_index=True,
                default="RESERVED",
                max_length=20,
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_ticket_rebooked_booking",
                        table_name="bookings_ticket",
                        columns_sql='"rebooked_to_booking_id"',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_ticket",
                        constraint_name="chk_ticket_refunded_amount_nonneg",
                        check_sql='"refunded_amount" >= 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name="ticket",
                    index=models.Index(
                        fields=["rebooked_to_booking"], name="idx_ticket_rebooked_booking"
                    ),
                ),
                migrations.AddConstraint(
                    model_name="ticket",
                    constraint=models.CheckConstraint(
                        condition=models.Q(("refunded_amount__gte", Decimal("0.00"))),
                        name="chk_ticket_refunded_amount_nonneg",
                    ),
                ),
            ],
        ),
    ]
