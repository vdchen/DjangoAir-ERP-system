from decimal import Decimal

import django.db.models.deletion
from django.db import migrations, models

from apps.integrations.migration_helpers import (
    add_check_constraint_not_valid,
    create_index_concurrently,
)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("bookings", "0002_loyalty_fields"),
    ]

    operations = [
        # safe-migration: ORM-only on_delete=PROTECT change (no DB DDL)
        migrations.AlterField(
            model_name="ticket",
            name="booking",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tickets",
                to="bookings.booking",
            ),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_booking_status_created",
                        table_name="bookings_booking",
                        columns_sql='"status", "created_at"',
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="idx_ticket_flight_status",
                        table_name="bookings_ticket",
                        columns_sql='"flight_id", "status"',
                    )
                ),
                migrations.RunPython(
                    *create_index_concurrently(
                        index_name="uq_ticket_active_flight_seat",
                        table_name="bookings_ticket",
                        columns_sql='"flight_id", "seat_number"',
                        unique=True,
                        where_sql="\"status\" <> 'CANCELLED'",
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_booking",
                        constraint_name="chk_booking_subtotal_nonneg",
                        check_sql='"subtotal_amount" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_booking",
                        constraint_name="chk_booking_discount_nonneg",
                        check_sql='"discount_amount" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_booking",
                        constraint_name="chk_booking_miles_discount_nonneg",
                        check_sql='"miles_discount_amount" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_booking",
                        constraint_name="chk_booking_total_nonneg",
                        check_sql='"total_amount" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_ticket",
                        constraint_name="chk_ticket_base_fare_nonneg",
                        check_sql='"base_fare" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_ticket",
                        constraint_name="chk_ticket_options_total_nonneg",
                        check_sql='"options_total" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="bookings_ticket",
                        constraint_name="chk_ticket_luggage_fee_nonneg",
                        check_sql='"luggage_fee" >= 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddIndex(
                    model_name="booking",
                    index=models.Index(
                        fields=["status", "created_at"], name="idx_booking_status_created"
                    ),
                ),
                migrations.AddIndex(
                    model_name="ticket",
                    index=models.Index(
                        fields=["flight", "status"], name="idx_ticket_flight_status"
                    ),
                ),
                migrations.AddConstraint(
                    model_name="ticket",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(("status", "CANCELLED"), _negated=True),
                        fields=("flight", "seat_number"),
                        name="uq_ticket_active_flight_seat",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="booking",
                    constraint=models.CheckConstraint(
                        condition=models.Q(subtotal_amount__gte=Decimal("0.00")),
                        name="chk_booking_subtotal_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="booking",
                    constraint=models.CheckConstraint(
                        condition=models.Q(discount_amount__gte=Decimal("0.00")),
                        name="chk_booking_discount_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="booking",
                    constraint=models.CheckConstraint(
                        condition=models.Q(miles_discount_amount__gte=Decimal("0.00")),
                        name="chk_booking_miles_discount_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="booking",
                    constraint=models.CheckConstraint(
                        condition=models.Q(total_amount__gte=Decimal("0.00")),
                        name="chk_booking_total_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="ticket",
                    constraint=models.CheckConstraint(
                        condition=models.Q(base_fare__gte=Decimal("0.00")),
                        name="chk_ticket_base_fare_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="ticket",
                    constraint=models.CheckConstraint(
                        condition=models.Q(options_total__gte=Decimal("0.00")),
                        name="chk_ticket_options_total_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="ticket",
                    constraint=models.CheckConstraint(
                        condition=models.Q(luggage_fee__gte=Decimal("0.00")),
                        name="chk_ticket_luggage_fee_nonneg",
                    ),
                ),
            ],
        ),
    ]
