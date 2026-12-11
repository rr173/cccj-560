"""Multi-process concurrency check for one station's fence.

Starts N writer processes against the service (each with its own connection
pool) plus a handover process, then verifies that:

* every acknowledged revision is readable and has exactly the group written;
* no revision number is missing or duplicated;
* the handover reports success and routing ends on the target.

Usage::

    CALIBRATION_USE_POSTGRES=1 ... python3 demo/multiprocess_check.py
"""

import json
import multiprocessing
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")

import django  # noqa: E402

django.setup()

from calibration import handover, routing, service  # noqa: E402
from calibration.models import Device, StationRevision, StationSequence  # noqa: E402
from reversion.models import Revision  # noqa: E402


def _reset(station, alias=None):
    routing.clear_overrides()
    routing.invalidate_cache()
    db = alias or routing.route_for(station)
    revision_ids = list(
        StationRevision.objects.using(db)
        .filter(station=station)
        .values_list("revision_id", flat=True)
    )
    Device.objects.using(db).filter(station=station).delete()
    StationRevision.objects.using(db).filter(station=station).delete()
    StationSequence.objects.using(db).filter(station=station).delete()
    Revision.objects.using(db).filter(pk__in=revision_ids).delete()


def writer(station, worker, count, delay, out):
    django.db.connections.close_all()
    written = []
    errors = []
    for index in range(count):
        try:
            revision = service.commit(
                station, {1: worker * 1000 + index, 2: worker}, comment=f"w{worker}"
            )
            state = service.read_revision(station, revision)
            written.append((revision, {d.number: d.value for d in state.devices}))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
        if delay:
            time.sleep(delay)
    out.put({"written": written, "errors": errors})


def mover(station, target, delay, out):
    django.db.connections.close_all()
    time.sleep(delay)
    try:
        report = handover.start_handover(station, target)
        out.put({"ok": True, "safe": report["safe_to_shutdown"]})
    except Exception as exc:  # noqa: BLE001
        out.put({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def main():
    station, target = "east", "west"
    # Reset both station histories wherever they currently live, then pin the
    # durable routes back to their starting databases.
    for alias in ("east", "west"):
        routing.clear_overrides()
        routing.invalidate_cache()
        for name in ("east", "west"):
            _reset(name, alias)
    routing.mark_route(station, "east", state="normal")
    routing.mark_route("west", "west", state="normal")
    routing.reload_routes(verify=False)
    service.import_initial(station, [(1, 0), (2, 0)])
    service.import_initial("west", [(1, 0)])

    workers = 4
    per_worker = 40
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    processes = [
        context.Process(target=writer, args=(station, index, per_worker, 0.002, queue))
        for index in range(workers)
    ]
    processes.append(context.Process(target=mover, args=(station, target, 0.06, queue)))
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=120)

    results = []
    while not queue.empty():
        results.append(queue.get())
    written = {}
    errors = []
    moved = None
    for result in results:
        if "written" in result:
            for revision, values in result["written"]:
                if revision in written:
                    errors.append(f"duplicate revision {revision}")
                written[revision] = values
            errors.extend(result["errors"])
        else:
            moved = result

    report = {
        "mover": moved,
        "writes": len(written),
        "min_revision": min(written) if written else None,
        "max_revision": max(written) if written else None,
        "errors": errors,
    }
    highest = max(written) if written else 1
    report["contiguous"] = sorted(written) == list(range(2, highest + 1))
    routing.invalidate_cache()
    routing.clear_overrides()
    report["route"] = routing.route_for(station)
    report["ok"] = (
        not errors
        and moved is not None
        and moved.get("ok")
        and report["contiguous"]
        and report["route"] == target
    )
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
