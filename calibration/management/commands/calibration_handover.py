import json

from django.core.management.base import BaseCommand, CommandError

from calibration import handover


class Command(BaseCommand):
    help = (
        "Hand a station's calibration history to another PostgreSQL database "
        "(one east -> west handover) while the service keeps running."
    )

    def add_arguments(self, parser):
        parser.add_argument("station", help="Station to move, for example 'east'.")
        parser.add_argument("target", help="Target database alias, for example 'west'.")
        parser.add_argument(
            "--finalize",
            action="store_true",
            help="Confirm the handover after the old database has been shut down.",
        )
        parser.add_argument(
            "--json", action="store_true", help="Emit the report as JSON."
        )

    def handle(self, *args, **options):
        try:
            if options["finalize"]:
                report = handover.finalize_handover(options["station"], options["target"])
            else:
                report = handover.start_handover(options["station"], options["target"])
        except handover.HandoverError as exc:
            raise CommandError(str(exc)) from None
        if options["json"]:
            self.stdout.write(json.dumps(report, default=str, indent=2, sort_keys=True))
        else:
            self.stdout.write(self.style.SUCCESS(report["instruction"]))
            if report.get("safe_to_shutdown"):
                self.stdout.write(
                    "Safe to shut down the old database: "
                    + (report["status"]["routes"][options["station"]]["database"])
                )
