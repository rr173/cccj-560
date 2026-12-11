"""Post-shutdown acceptance: the east PostgreSQL server is gone.

Run this in a *fresh process* after :mod:`acceptance` (or after an external
runner) has completed the handover and stopped the east server.  Routing is
reloaded from durable storage, which must point east at the west database.

It verifies:

* both stations can still read their current groups and history;
* a snapshot taken before the handover restores through the service entry
  point (a stale snapshot reports a conflict and changes nothing);
* station-local revision numbers did not restart at 1 and the current values
  and current revisions join up with each station's submission history.
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")

import django  # noqa: E402

django.setup()

from calibration import routing, service  # noqa: E402


def main():
    report = {"ok": True, "errors": [], "steps": {}}

    reload_report = routing.reload_routes(verify=True)
    report["steps"]["reload"] = reload_report
    if not reload_report["ready"]:
        report["ok"] = False
        report["errors"].append("routing reload is not ready")

    for station in ("east", "west"):
        try:
            group = service.read_group(station)
            latest = max((d["revision"] or 0) for d in group["devices"]) if group["devices"] else 0
            # Current values must equal the latest revision's recorded values
            # for every device that the revision group contains.
            revision = service.read_revision(station, latest)
            historical = {d.number: d.value for d in revision.devices}
            mismatched = [
                d
                for d in group["devices"]
                if d["device"] in historical and historical[d["device"]] != d["value"]
            ]
            report["steps"][station] = {
                "latest_revision": latest,
                "devices": len(group["devices"]),
                "mismatched": mismatched,
            }
            if mismatched:
                report["ok"] = False
                report["errors"].append(f"{station} current values do not match latest revision")
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["errors"].append(f"{station}: {type(exc).__name__}: {exc}")

    # Continue the history after the old server is gone.
    try:
        group = service.read_group("east")
        new_revision = service.commit("east", {1: 12345}, comment="after shutdown")
        report["steps"]["write_after_shutdown"] = new_revision
        if new_revision <= max(d["revision"] or 0 for d in group["devices"]):
            report["ok"] = False
            report["errors"].append("east revision numbering restarted after shutdown")
    except Exception as exc:  # noqa: BLE001
        report["ok"] = False
        report["errors"].append(f"east write after shutdown: {type(exc).__name__}: {exc}")

    # Cross-handover restore: snapshot from a revision created before the
    # handover (low number) and apply it now, against the west database.
    try:
        old = service.read_expected_current("east", 1)
        expected = {d["device"]: d["expected_revision"] for d in old["devices"]}
        try:
            restored = service.restore("east", 1, expected)
            report["steps"]["restore"] = restored
        except service.RevisionConflict as exc:
            # Expected: the members have moved on since revision 1.
            report["steps"]["restore_conflict"] = exc.as_dict()
        # Fresh snapshot must restore.
        latest = service.status()["routes"]["east"]["latest_revision"]
        fresh = service.read_expected_current("east", latest)
        expected = {d["device"]: d["expected_revision"] for d in fresh["devices"]}
        restored = service.restore("east", latest, expected, comment="post-shutdown restore")
        report["steps"]["fresh_restore"] = restored
    except Exception as exc:  # noqa: BLE001
        report["ok"] = False
        report["errors"].append(f"restore: {type(exc).__name__}: {exc}")

    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
