"""HTTP end-to-end check: run the service, drive it with CalibrationClient.

Usage::

    python3 demo/http_acceptance.py --base-url http://127.0.0.1:8000/calibration/

The server can be started with ``demo/manage.py runserver``.  The script is
also used by the smoke test in the repository to prove the HTTP contract is
usable for both stations before and after a handover.
"""

import argparse
import json
import sys
import threading
import time

sys.path.insert(0, "/workspace")

from calibration.client import CalibrationClient, RevisionConflict  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/calibration/")
    parser.add_argument("--station", default="east")
    parser.add_argument("--target", default="west")
    parser.add_argument("--handover", action="store_true")
    args = parser.parse_args()

    client = CalibrationClient(args.base_url)
    report = {"ok": True, "errors": []}

    def step(name, func):
        try:
            report[name] = func()
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["errors"].append(f"{name}: {type(exc).__name__}: {exc}")

    step("status", client.status)
    first = client.commit(args.station, {1: 10, 2: 20}, comment="http initial")
    step("first_revision", lambda: first)
    step("devices", lambda: client.devices(args.station))
    step("revision", lambda: client.revision(args.station, first))
    snapshot = client.expected_current(args.station, first)

    # Interleave writes with a concurrent client on the other station.
    stop = threading.Event()
    other_errors = []

    def other_writer():
        other = CalibrationClient(args.base_url)
        index = 0
        while not stop.is_set():
            index += 1
            try:
                other.commit(args.target, {1: index}, comment="other station")
            except Exception as exc:  # noqa: BLE001
                other_errors.append(exc)
                return

    thread = threading.Thread(target=other_writer, daemon=True)
    thread.start()

    if args.handover:
        try:
            result = client.handover(args.station, args.target)
            report["handover"] = {
                "safe_to_shutdown": result["safe_to_shutdown"],
                "instruction": result["instruction"],
            }
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["errors"].append(f"handover: {type(exc).__name__}: {exc}")

    try:
        new_revision = client.restore(args.station, snapshot, comment="http restore")
        report["restore"] = new_revision
        report["revision_after_restore"] = client.revision(args.station, new_revision)
    except RevisionConflict as exc:
        report["restore_conflict"] = exc.payload
    except Exception as exc:  # noqa: BLE001
        report["ok"] = False
        report["errors"].append(f"restore: {type(exc).__name__}: {exc}")

    time.sleep(0.2)
    stop.set()
    thread.join(timeout=5)
    if other_errors:
        report["ok"] = False
        report["errors"].extend(f"other: {exc}" for exc in other_errors)

    if args.handover:
        try:
            report["finalize"] = client.finalize_handover(args.station, args.target)
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["errors"].append(f"finalize: {type(exc).__name__}: {exc}")

    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
