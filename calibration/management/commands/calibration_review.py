"""Management command for the review (re-check) workflow.

Examples::

    python demo/manage.py calibration_review enable east --start-after 0
    python demo/manage.py calibration_review enable west --start-after 12 \\
        --database review_old
    python demo/manage.py calibration_review list [--station east]
    python demo/manage.py calibration_review claim east 5
    python demo/manage.py calibration_review close east 5 <token> approved \\
        --remark "looks good"
    python demo/manage.py calibration_review status
    python demo/manage.py calibration_review reconcile east
"""

import json

from django.core.management.base import BaseCommand, CommandError

from calibration import review


class Command(BaseCommand):
    help = "Drive the review (re-check) workflow: enable, list, claim, close."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        enable = sub.add_parser("enable", help="Enable review for a station.")
        enable.add_argument("station")
        enable.add_argument(
            "--start-after",
            type=int,
            default=0,
            help="Station-local revision number to start after (0 for all).",
        )
        enable.add_argument(
            "--database",
            default=None,
            help="Review database alias (defaults to CALIBRATION_REVIEW_DEFAULT_DB).",
        )

        listing = sub.add_parser("list", help="List pending review work.")
        listing.add_argument("--station", default=None)

        claim = sub.add_parser("claim", help="Claim one pending item.")
        claim.add_argument("station")
        claim.add_argument("revision", type=int)

        close = sub.add_parser("close", help="Submit a conclusion with a token.")
        close.add_argument("station")
        close.add_argument("revision", type=int)
        close.add_argument("token")
        close.add_argument("verdict", choices=["approved", "returned"])
        close.add_argument("--remark", default="")

        sub.add_parser("status", help="Review operational summary.")

        reconcile = sub.add_parser(
            "reconcile", help="Back-fill items from confirmed station revisions."
        )
        reconcile.add_argument("station")

    def handle(self, *args, **options):
        action = options["action"]
        try:
            if action == "enable":
                report = review.enable_review(
                    options["station"],
                    options["start_after"],
                    database=options["database"],
                )
                self.stdout.write(self.style.SUCCESS(
                    f"Review enabled for {report['station']!r} after revision "
                    f"{report['start_after']} on {report['database']!r}."
                ))
                return
            if action == "list":
                report = review.list_pending(options["station"])
                for item in report["items"]:
                    self.stdout.write(
                        f"{item['station']} revision {item['revision']} "
                        f"({len(item['devices'])} device(s))"
                    )
                self.stdout.write(f"{report['count']} pending item(s).")
                return
            if action == "claim":
                payload = review.claim(options["station"], options["revision"])
                self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
                return
            if action == "close":
                payload = review.close(
                    options["station"],
                    options["revision"],
                    options["token"],
                    options["verdict"],
                    options["remark"],
                )
                self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
                return
            if action == "status":
                self.stdout.write(
                    json.dumps(review.review_status(), indent=2, sort_keys=True)
                )
                return
            if action == "reconcile":
                created = review.reconcile(options["station"])
                self.stdout.write(
                    self.style.SUCCESS(f"Back-filled {created} review item(s).")
                )
                return
        except review.ReviewError as exc:
            raise CommandError(str(exc)) from None
