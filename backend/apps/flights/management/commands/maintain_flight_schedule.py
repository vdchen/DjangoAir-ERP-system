from django.core.management.base import BaseCommand

from apps.flights.schedule import maintain_rolling_flight_schedule


class Command(BaseCommand):
    help = "Mark past flights as DEPARTED and idempotently populate daily departures across the rolling horizon."

    def add_arguments(self, parser):
        parser.add_argument(
            "--horizon-days",
            type=int,
            default=None,
            help="Number of future days to keep populated (defaults to ROLLING_FLIGHT_HORIZON_DAYS).",
        )

    def handle(self, *args, **options):
        summary = maintain_rolling_flight_schedule(horizon_days=options["horizon_days"])
        self.stdout.write(
            self.style.SUCCESS(
                "Rolling schedule updated: "
                f"departed_updated={summary['departed_updated']}, "
                f"created_flights={summary['created_flights']}, "
                f"skipped_existing={summary['skipped_existing']}, "
                f"skipped_grounded={summary['skipped_grounded']}, "
                f"horizon_days={summary['horizon_days']}"
            )
        )
