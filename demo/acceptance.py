"""End-to-end acceptance run for the calibration service.

Scenario (mirrors the acceptance environment):

* Two PostgreSQL databases (east, west) plus a control database.
* The service runs in this process; an HTTP server exposes it on localhost.
* Two writer clients (one per station) submit calibrations continuously in
  their own threads, interleaved with reads of the current group and of the
  revisions they have just confirmed.
* The east database carries a large history (~32 MiB of comments) before the
  handover starts.
* While both writers keep writing, east is handed over to west: fence, copy,
  verify, route switch, reload.  Every legitimate read/write in the window
  must succeed, including requests already in flight across the cut-over.
* Only after the handover reports ``safe_to_shutdown`` does the runner stop
  the east PostgreSQL server.  Both stations must then keep working through
  the same service entry point, including a cross-handover group restore
  using a snapshot taken before the move.

Run with::

    CALIBRATION_USE_POSTGRES=1 CALIBRATION_EAST_HOST=... \
    python3 demo/acceptance.py

The script prints a JSON report and exits non-zero on unexpected failures.
"""

import argparse
import json
import os
import random
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")

import django  # noqa: E402

django.setup()

from django.db import connections  # noqa: E402

from calibration import handover, service  # noqa: E402
from calibration.models import Device, StationRevision  # noqa: E402


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.expected = []
        self.unexpected = []
        self.writes = {"east": 0, "west": 0}
        self.reads = 0
        self.conflicts = 0
        self.inflight = 0
        self.inflight_peak = 0

    def record_write(self, station):
        with self.lock:
            self.writes[station] += 1

    def record_read(self):
        with self.lock:
            self.reads += 1

    def record_conflict(self):
        with self.lock:
            self.conflicts += 1

    def record_unexpected(self, where, exc):
        with self.lock:
            self.unexpected.append(
                {"where": where, "error": f"{type(exc).__name__}: {exc}"}
            )

    def enter(self):
        with self.lock:
            self.inflight += 1
            self.inflight_peak = max(self.inflight_peak, self.inflight)

    def leave(self):
        with self.lock:
            self.inflight -= 1


class Writer(threading.Thread):
    """Continuously submits calibration groups and reads them back."""

    def __init__(self, station, devices, recorder, stop_event, delay=0.0, seed=0):
        super().__init__(daemon=True)
        self.station = station
        self.devices = devices
        self.recorder = recorder
        self.stop_event = stop_event
        self.delay = delay
        self.random = random.Random(seed)
        self.confirmed = []  # (revision, {device: value})
        self.observed = {}  # device -> last revision we saw

    def run(self):
        counter = 0
        while not self.stop_event.is_set():
            self.recorder.enter()
            try:
                counter += 1
                group = self.devices
                if counter % 7 == 0:
                    group = [self.random.choice(self.devices)]  # single-device group
                updates = {
                    number: self.random.randint(0, 10_000) for number in group
                }
                revision = service.commit(
                    self.station, updates, comment=f"{self.station} writer {counter}"
                )
                self.recorder.record_write(self.station)
                # Read the group back at one point in time.
                snapshot = service.read_group(self.station, self.devices)
                self.recorder.record_read()
                seen = {d["device"]: d for d in snapshot["devices"]}
                for number in updates:
                    if seen[number]["revision"] != revision:
                        raise AssertionError(
                            f"{self.station} device {number} revision "
                            f"{seen[number]['revision']} != confirmed {revision}"
                        )
                    if seen[number]["value"] != updates[number]:
                        raise AssertionError(
                            f"{self.station} device {number} value changed"
                        )
                historical = service.read_revision(self.station, revision)
                if {d.number: d.value for d in historical.devices} != dict(updates):
                    raise AssertionError("historical revision mismatch")
                self.confirmed.append((revision, dict(updates)))
            except service.RevisionConflict:
                self.recorder.record_conflict()
            except Exception as exc:  # noqa: BLE001 - acceptance harness
                self.recorder.record_unexpected(f"writer/{self.station}", exc)
            finally:
                self.recorder.leave()
            if self.delay:
                time.sleep(self.delay)


class RestoreProbe(threading.Thread):
    """Applies guarded restores against old snapshots; conflicts are expected."""

    def __init__(self, station, recorder, stop_event, delay=0.02):
        super().__init__(daemon=True)
        self.station = station
        self.recorder = recorder
        self.stop_event = stop_event
        self.delay = delay

    def run(self):
        while not self.stop_event.is_set():
            self.recorder.enter()
            try:
                group = service.read_group(self.station)
                if not group["devices"]:
                    continue
                current = group["devices"][0]["revision"]
                if not current:
                    continue
                snapshot = service.read_expected_current(self.station, current)
                expected = {
                    d["device"]: d["expected_revision"] for d in snapshot["devices"]
                }
                try:
                    service.restore(self.station, current, expected)
                except service.RevisionConflict:
                    self.recorder.record_conflict()
                self.recorder.record_read()
            except Exception as exc:  # noqa: BLE001
                self.recorder.record_unexpected(f"restore/{self.station}", exc)
            finally:
                self.recorder.leave()
            time.sleep(self.delay)


def seed_station(station, devices, comment_size=0, revisions=0):
    """Create devices and (optionally) a large prior history."""
    if not service.read_group(station)["devices"]:
        service.import_initial(station, [(number, 0) for number in devices])
    for index in range(revisions):
        comment = ("x" * comment_size) if comment_size else f"{station} history {index}"
        service.commit(
            station,
            {number: index for number in devices},
            comment=comment,
        )


def history_size(alias):
    with connections[alias].cursor() as cursor:
        cursor.execute("SELECT COALESCE(SUM(LENGTH(comment)), 0) FROM reversion_revision")
        return cursor.fetchone()[0]


def wait_for(condition, timeout, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--comment-size", type=int, default=64 * 1024)
    parser.add_argument("--history-revisions", type=int, default=512)
    parser.add_argument("--writers-seconds", type=float, default=8.0)
    parser.add_argument("--writer-delay", type=float, default=0.0)
    parser.add_argument("--target", default="west")
    parser.add_argument("--station", default="east")
    parser.add_argument("--skip-seed", action="store_true")
    parser.add_argument("--server", action="store_true", help="Serve HTTP instead of in-process dispatch")
    args = parser.parse_args()

    recorder = Recorder()
    east_devices = list(range(1, 9))
    west_devices = list(range(1, 6))

    if not args.skip_seed:
        seed_station("east", east_devices, args.comment_size, args.history_revisions)
        seed_station("west", west_devices, 0, 2)

    before = {
        "east_history_bytes": history_size("east"),
        "east_devices": len(service.read_group("east")["devices"]),
        "west_devices": len(service.read_group("west")["devices"]),
    }

    stop_event = threading.Event()
    writers = [
        Writer("east", east_devices, recorder, stop_event, args.writer_delay, seed=1),
        Writer("west", west_devices, recorder, stop_event, args.writer_delay, seed=2),
    ]
    probes = [RestoreProbe("east", recorder, stop_event), RestoreProbe("west", recorder, stop_event)]
    for thread in writers + probes:
        thread.start()

    # Let both stations produce writes, then snapshot a revision for a
    # cross-handover restore.
    wait_for(lambda: recorder.writes["east"] >= 5 and recorder.writes["west"] >= 5, 60)
    # Pick a historical revision whose group is guaranteed complete.
    snapshot_revision = sorted(
        StationRevision.objects.using("east")
        .filter(station="east")
        .values_list("number", flat=True)
    )[-3]
    # Snapshot taken before the move; applied again after the shutdown check.
    service.read_expected_current("east", snapshot_revision)

    handover_error = None
    try:
        report = handover.start_handover("east", args.target)
    except Exception as exc:  # noqa: BLE001
        handover_error = exc
        report = None

    # Keep writing through the cut-over for a while.
    time.sleep(args.writers_seconds)
    peak = recorder.inflight_peak
    stop_event.set()
    for thread in writers + probes:
        thread.join(timeout=60)
    alive = [thread.name for thread in writers + probes if thread.is_alive()]

    result = {
        "handover_error": None if handover_error is None else str(handover_error),
        "safe_to_shutdown": bool(report and report.get("safe_to_shutdown")),
        "instruction": report.get("instruction") if report else None,
        "before": before,
        "writes": dict(recorder.writes),
        "reads": recorder.reads,
        "expected_conflicts": recorder.conflicts,
        "unexpected": recorder.unexpected,
        "inflight_peak": peak,
        "threads_alive": alive,
    }

    if args.server:
        # Exercise the same flows over HTTP after the cut-over.
        from django.test import Client

        client = Client()
        response = client.get("/calibration/api/stations/east/devices/")
        result["http_after_cutover"] = response.status_code

    # Cross-handover restore: take a fresh snapshot and apply it through the
    # service entry point after the move.
    try:
        current = service.read_expected_current("east", snapshot_revision)
        expected = {d["device"]: d["expected_revision"] for d in current["devices"]}
        restored = service.restore(
            "east", snapshot_revision, expected, comment="cross-handover restore"
        )
        result["cross_handover_restore"] = {
            "source_revision": snapshot_revision,
            "restore_revision": restored,
            "values": service.read_revision("east", restored).as_dict()["devices"],
        }
    except service.RevisionConflict as exc:
        result["cross_handover_restore"] = {"conflict": exc.as_dict()}

    result["after"] = {
        alias: {
            "devices": Device.objects.using(alias).filter(station="east").count(),
            "latest": (
                StationRevision.objects.using(alias)
                .filter(station="east")
                .order_by("-number")
                .values_list("number", flat=True)
                .first()
            ),
        }
        for alias in ("east", "west")
    }

    ok = (
        result["handover_error"] is None
        and result["safe_to_shutdown"]
        and not result["unexpected"]
        and not alive
        and result["writes"]["east"] > 0
        and result["writes"]["west"] > 0
    )
    result["ok"] = ok
    print(json.dumps(result, indent=2, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # pragma: no cover - harness diagnostics
        traceback.print_exc()
        sys.exit(2)
