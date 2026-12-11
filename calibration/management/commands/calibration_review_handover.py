"""Management command for replacing the review PostgreSQL database.

Examples::

    python demo/manage.py calibration_review_handover east review_new
    python demo/manage.py calibration_review_handover east review_new --finalize
"""

import json

from django.core.management.base import BaseCommand, CommandError

from calibration import review_handover


class Command(BaseCommand):
    help = (
        "Move one station's review work to another PostgreSQL database while "
        "the calibration service keeps running."
    )

    def add_arguments(self, parser):
        parser.add_argument("station")
        parser.add_argument("target", help="Target review database alias.")
        parser.add_argument("--finalize", action="store_true")
        parser.add_argument("--json", action="store_true", dest="as_json")

    def handle(self, *args, **options):
        try:
            if options["finalize"]:
                report = review_handover.finalize_review_handover(
                    options["station"], options["target"]
                )
            else:
                report = review_handover.start_review_handover(
                    options["station"], options["target"]
                )
        except review_handover.ReviewHandoverError as exc:
            raise CommandError(str(exc)) from None
        if options["as_json"]:
            self.stdout.write(json.dumps(report, default=str, indent=2, sort_keys=True))
        else:
            if "instruction" in report:
                self.stdout.write(self.style.SUCCESS(report["instruction"]))
            else:
                self.stdout.write(self.style.SUCCESS("Review handover verified."))
