"""Reload review routing from the durable ReviewRoute rows in the control DB."""

from django.core.management.base import BaseCommand

from calibration import review_routing


class Command(BaseCommand):
    help = (
        "Reload review-database routing from durable storage.  Returns a "
        "non-zero exit status if a routed review database is not ready."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--no-verify",
            action="store_true",
            help="Skip connectivity/table checks (routes are still reloaded).",
        )

    def handle(self, *args, **options):
        report = review_routing.reload_review_routes(verify=not options["no_verify"])
        for station, alias in report["routes"].items():
            self.stdout.write(f"{station} -> {alias}")
        for station, error in report["errors"].items():
            self.stderr.write(self.style.ERROR(f"{station}: {error}"))
        if not report["ready"]:
            raise SystemExit(1)
        self.stdout.write(self.style.SUCCESS("Review routing reloaded and verified."))
