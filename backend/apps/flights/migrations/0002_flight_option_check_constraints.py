from decimal import Decimal

from django.db import migrations, models

from apps.integrations.migration_helpers import add_check_constraint_not_valid


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("flights", "0001_initial"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="flights_option",
                        constraint_name="chk_option_price_nonneg",
                        check_sql='"price" >= 0',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="flights_flight",
                        constraint_name="chk_flight_arrival_after_departure",
                        check_sql='"arrival_time" > "departure_time"',
                    )
                ),
                migrations.RunPython(
                    *add_check_constraint_not_valid(
                        table_name="flights_flight",
                        constraint_name="chk_flight_base_price_nonneg",
                        check_sql='"base_price" >= 0',
                    )
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="option",
                    constraint=models.CheckConstraint(
                        condition=models.Q(price__gte=Decimal("0.00")),
                        name="chk_option_price_nonneg",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="flight",
                    constraint=models.CheckConstraint(
                        condition=models.Q(arrival_time__gt=models.F("departure_time")),
                        name="chk_flight_arrival_after_departure",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="flight",
                    constraint=models.CheckConstraint(
                        condition=models.Q(base_price__gte=Decimal("0.00")),
                        name="chk_flight_base_price_nonneg",
                    ),
                ),
            ],
        ),
    ]
