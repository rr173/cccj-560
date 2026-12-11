"""Administrative command for physical-instrument registration and transfer.

Examples::

    python demo/manage.py calibration_instrument register SN-E7 east 7 \\
        --label "East 7 reference meter"
    python demo/manage.py calibration_instrument transfer SN-E7 west 8 \\
        --comment "moved to west free slot"
    python demo/manage.py calibration_instrument show SN-E7
    python demo/manage.py calibration_instrument list
"""

import json

from django.core.management.base import BaseCommand, CommandError

from calibration import instruments


class Command(BaseCommand):
    help = "Register factory serials with station slots and transfer instruments between stations."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        register = sub.add_parser("register", help="Bind a serial to an existing station slot")
        register.add_argument("serial")
        register.add_argument("station")
        register.add_argument("device", type=int)
        register.add_argument("--label", default="")
        register.add_argument("--value", type=int, default=None)

        transfer = sub.add_parser("transfer", help="Move a registered instrument to a free slot")
        transfer.add_argument("serial")
        transfer.add_argument("target_station")
        transfer.add_argument("target_device", type=int)
        transfer.add_argument("--comment", default="")

        show = sub.add_parser("show", help="Show one instrument's current state and history")
        show.add_argument("serial")

        sub.add_parser("list", help="List registered instruments")

    def handle(self, *args, **options):
        action = options["action"]
        try:
            if action == "register":
                report = instruments.register_instrument(
                    options["serial"],
                    options["station"],
                    options["device"],
                    label=options["label"],
                    initial_value=options["value"],
                )
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Registered {report['serial']} at {report['station']}/{report['device']} "
                        f"with {report['history_count']} historical entries."
                    )
                )
            elif action == "transfer":
                report = instruments.transfer_instrument(
                    options["serial"],
                    options["target_station"],
                    options["target_device"],
                    comment=options["comment"],
                )
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Transferred {report['serial']} to "
                        f"{report['station']}/{report['device']} "
                        f"(value {report['value']}); history entries: {report['history_count']}."
                    )
                )
            elif action == "show":
                report = instruments.read_instrument(options["serial"])
            elif action == "list":
                report = instruments.list_instruments()
            else:  # pragma: no cover - argparse required handles this
                raise CommandError(f"Unknown action {action!r}")
        except instruments.InstrumentError as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(report, indent=2, default=str, ensure_ascii=False))
