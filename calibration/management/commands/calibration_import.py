import re

from django.core.management.base import BaseCommand, CommandError

from calibration import service


class Command(BaseCommand):
    help = (
        "Import a station's existing devices as one initial group submission.  "
        "Devices are created at their current value and the import becomes "
        "their current station revision."
    )

    def add_arguments(self, parser):
        parser.add_argument("station")
        parser.add_argument(
            "devices",
            nargs="+",
            help="DEVICE=VALUE pairs, for example 1=100 2=200.",
        )
        parser.add_argument(
            "--comment",
            default="Initial calibration import.",
            help="Comment recorded on the initial revision.",
        )

    def handle(self, *args, **options):
        pairs = []
        for item in options["devices"]:
            match = re.fullmatch(r"\s*(-?\d+)\s*=\s*(-?\d+)\s*", item)
            if not match:
                raise CommandError(f"Expected DEVICE=VALUE, got {item!r}")
            pairs.append((int(match.group(1)), int(match.group(2))))
        try:
            number = service.import_initial(
                options["station"], pairs, comment=options["comment"]
            )
        except service.CalibrationError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(
            self.style.SUCCESS(
                f"Imported {len(pairs)} device(s) for station {options['station']!r} "
                f"as revision {number}."
            )
        )
