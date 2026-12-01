import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("flights", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="CrewMember",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("employee_code", models.CharField(db_index=True, max_length=24, unique=True)),
                ("first_name", models.CharField(max_length=120)),
                ("last_name", models.CharField(max_length=120)),
                (
                    "role",
                    models.CharField(
                        choices=[
                            ("CAPTAIN", "Captain"),
                            ("FIRST_OFFICER", "First Officer"),
                            ("CABIN_LEAD", "Cabin Lead"),
                            ("FLIGHT_ATTENDANT", "Flight Attendant"),
                        ],
                        db_index=True,
                        max_length=24,
                    ),
                ),
                ("license_number", models.CharField(blank=True, max_length=64)),
                ("qualified_models", models.JSONField(blank=True, default=list)),
                ("is_active", models.BooleanField(db_index=True, default=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "ordering": ["role", "employee_code"],
            },
        ),
        migrations.CreateModel(
            name="FlightCrewAssignment",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                (
                    "assigned_role",
                    models.CharField(
                        choices=[
                            ("CAPTAIN", "Captain"),
                            ("FIRST_OFFICER", "First Officer"),
                            ("CABIN_LEAD", "Cabin Lead"),
                            ("FLIGHT_ATTENDANT", "Flight Attendant"),
                        ],
                        max_length=24,
                    ),
                ),
                ("assigned_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "crew_member",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="flight_assignments",
                        to="crew.crewmember",
                    ),
                ),
                (
                    "flight",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="crew_assignments",
                        to="flights.flight",
                    ),
                ),
            ],
            options={
                "ordering": ["assigned_role", "assigned_at"],
                "unique_together": {("flight", "crew_member")},
            },
        ),
    ]
