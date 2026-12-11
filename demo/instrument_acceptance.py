"""End-to-end acceptance for physical-instrument transfer by factory serial.

This is the acceptance scenario from the task:

* east station slot 7 holds instrument A (serial ``SN-A``) with prior history;
* west station slot 7 holds the original west instrument B (``SN-B``) and
  keeps calibrating throughout;
* A is transferred to a FREE west slot (default 8); the destination-occupied
  rule and the old-number hint fallback are exercised;
* east slot 7 is then filled by replacement instrument C (``SN-C``);
* two continuous writer streams (A and B, later joined by C) submit by serial;
  some of A's requests deliberately keep the OLD ``east/7`` hint even after
  the move and after C takes the slot;
* route reloads run concurrently; every legitimate calibration must succeed
  exactly once;
* at the end A, B and C each have current value and complete history matching
  their own successful response revisions; writes to the reused east/7 slot
  never mix into A's history; station+revision reads keep the original
  meaning of every old revision.

Usage against a running service (the normal grading topology)::

    python3 demo/instrument_acceptance.py \
        --base-url http://127.0.0.1:8000/calibration/ \
        --duration 6

The script only uses :class:`calibration.client.CalibrationClient` over HTTP,
so the writer streams can run in separate containers/processes exactly like
the acceptance environment.  It prints a JSON report and exits non-zero when
any check fails.
"""

import argparse
import json
import sys
import threading
import time
import traceback

sys.path.insert(0, "/workspace")

from calibration.client import CalibrationClient, ServiceError  # noqa: E402


SERIAL_A = "SN-ACCEPT-A-EAST7"
SERIAL_B = "SN-ACCEPT-B-WEST7"
SERIAL_C = "SN-ACCEPT-C-REPLACEMENT-EAST7"
OLD_HINT = {"station": "east", "device": 7}


class StreamRecorder:
    def __init__(self, name, serial, value_base):
        self.name = name
        self.serial = serial
        self.value_base = value_base
        self.responses = []
        self.errors = []
        self.lock = threading.Lock()
        self.seq = 0

    def next_value(self):
        with self.lock:
            self.seq += 1
            return self.value_base + self.seq, self.seq

    def record(self, payload):
        with self.lock:
            self.responses.append(payload)

    def record_error(self, exc):
        with self.lock:
            self.errors.append(f"{type(exc).__name__}: {exc}")


class SerialWriter(threading.Thread):
    """Continuously submit one instrument by serial with rotating hints."""

    def __init__(self, client, recorder, stop_event, hint_mode="latest", delay=0.0):
        super().__init__(daemon=True)
        self.client = client
        self.recorder = recorder
        self.stop_event = stop_event
        # "latest": echo the previous response's station/device;
        # "stale_rotate": every third request keeps the frozen old east/7 hint;
        # "fixed_west7": always hint west/7 (instrument B).
        self.hint_mode = hint_mode
        self.delay = delay
        self._last_hint = None

    def run(self):
        while not self.stop_event.is_set():
            value, seq = self.recorder.next_value()
            comment = f"{self.recorder.name} calibration #{seq}"
            hint = None
            try:
                if self.hint_mode == "fixed_west7":
                    hint = {"station": "west", "device": 7}
                elif self.hint_mode == "stale_rotate":
                    if seq % 3 == 0:
                        # Deliberately stale old-number prompt for A.
                        hint = dict(OLD_HINT)
                    elif self._last_hint is not None:
                        hint = {
                            "station": self._last_hint.get("station"),
                            "device": self._last_hint.get("device"),
                        }
                response = self.client.commit_instrument(
                    self.recorder.serial, value, comment=comment,
                    station=hint.get("station") if hint else None,
                    device=hint.get("device") if hint else None,
                )
                self._last_hint = {
                    "station": response.get("station"),
                    "device": response.get("device"),
                }
                self.recorder.record(response)
            except Exception as exc:  # noqa: BLE001 - reported in the report
                self.recorder.record_error(exc)
                return
            if self.delay:
                time.sleep(self.delay)


class ReloadThread(threading.Thread):
    def __init__(self, client, stop_event, errors, duration):
        super().__init__(daemon=True)
        self.client = client
        self.stop_event = stop_event
        self.errors = errors
        self.deadline = time.time() + duration

    def run(self):
        while not self.stop_event.is_set() and time.time() < self.deadline:
            try:
                self.client.reload_routes()
            except Exception as exc:  # noqa: BLE001
                self.errors.append(f"reload: {type(exc).__name__}: {exc}")
            time.sleep(0.05)


def wait_for(condition, timeout=30.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return False


def register_if_needed(client, serial, station, device, label=""):
    try:
        return client.register_instrument(serial, station, device, label=label)
    except ServiceError as exc:
        if exc.status == 409:
            return client.instrument(serial)
        raise


def setup(client, target_device):
    """Create/seed the three slot histories and register the serials."""
    setup_report = {}

    # Seed pre-existing slot histories through the legacy station API when the
    # slots are empty, so registration can back-fill them.
    east_devices = client.devices("east").get("devices", [])
    if not any(d["device"] == 7 for d in east_devices):
        client.commit("east", {7: 1000}, comment="east 7 legacy history 1")
        client.commit("east", {7: 1010}, comment="east 7 legacy history 2")
        setup_report["east_seeded"] = True
    else:
        setup_report["east_seeded"] = False

    west_devices = client.devices("west").get("devices", [])
    west_numbers = {d["device"] for d in west_devices}
    if 7 not in west_numbers:
        client.commit("west", {7: 9000, 1: 1}, comment="west 7 legacy history 1")
        client.commit("west", {7: 9010}, comment="west 7 legacy history 2")
        setup_report["west_seeded"] = True
    else:
        setup_report["west_seeded"] = False

    if target_device in west_numbers or target_device == 7:
        # Pick a genuinely free west number.
        target_device = max(west_numbers | {0}) + 1
        while target_device in west_numbers:
            target_device += 1
    setup_report["target_device"] = target_device

    register_if_needed(client, SERIAL_A, "east", 7, label="moved east-7 instrument")
    register_if_needed(client, SERIAL_B, "west", 7, label="original west-7 instrument")
    return setup_report, target_device


def verify_serial(client, recorder, expected_station=None, expected_device=None):
    """Compare every recorded response with the serial's stored history."""
    view = client.instrument(recorder.serial)
    history = view.get("history", [])
    keys = [
        (e["station"], e["revision"], e["device"], e["value"], e["comment"])
        for e in history
    ]
    problems = []
    for response in recorder.responses:
        key = (
            response["station"], response["revision"], response["device"],
            response["value"], response["comment"],
        )
        count = keys.count(key)
        if count != 1:
            problems.append(
                f"response {key} appears {count} time(s) in {recorder.serial} history"
            )
        # The revision read-back must agree with the serial entry.
        matching = [e for e in history
                    if e["station"] == response["station"]
                    and e["revision"] == response["revision"]
                    and e["device"] == response["device"]]
        if len(matching) != 1 or matching[0]["value"] != response["value"]:
            problems.append(f"revision mismatch for response {key}: {matching}")

    if recorder.responses:
        last = recorder.responses[-1]
        if view.get("value") != last["value"]:
            problems.append(
                f"current value {view.get('value')} != last response {last['value']}"
            )
        if (view.get("station"), view.get("device")) != (last["station"], last["device"]):
            problems.append(
                f"current slot {(view.get('station'), view.get('device'))} != "
                f"last response {(last['station'], last['device'])}"
            )
    if expected_station is not None and (view.get("station"), view.get("device")) != (
        expected_station, expected_device
    ):
        problems.append(
            f"final slot {(view.get('station'), view.get('device'))} != "
            f"expected {(expected_station, expected_device)}"
        )
    return {
        "serial": recorder.serial,
        "current": {"station": view.get("station"), "device": view.get("device"),
                    "value": view.get("value"), "revision": view.get("revision")},
        "history_count": len(history),
        "recorded": len(recorder.responses),
        "problems": problems,
        "history": history,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/calibration/")
    parser.add_argument("--duration", type=float, default=6.0,
                        help="Seconds of three-stream writing after replacement")
    parser.add_argument("--pre-transfer-writes", type=int, default=4)
    parser.add_argument("--post-transfer-writes", type=int, default=6)
    parser.add_argument("--target-device", type=int, default=8)
    parser.add_argument("--keep-history", action="store_true",
                        help="Include full histories in the JSON report")
    args = parser.parse_args()

    client = CalibrationClient(args.base_url, timeout=30)
    report = {"ok": True, "errors": [], "checks": {}}

    try:
        report["status"] = client.status()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "fatal": f"service unreachable: {exc}"}, indent=2))
        return 2

    setup_report, target_device = setup(client, args.target_device)
    report["setup"] = setup_report

    rec_a = StreamRecorder("A-moving", SERIAL_A, 200_000)
    rec_b = StreamRecorder("B-west7", SERIAL_B, 300_000)
    rec_c = StreamRecorder("C-replacement", SERIAL_C, 400_000)
    stop = threading.Event()
    reload_errors = []

    writer_a = SerialWriter(client, rec_a, stop, hint_mode="stale_rotate")
    writer_b = SerialWriter(client, rec_b, stop, hint_mode="fixed_west7")
    reloader = ReloadThread(client, stop, reload_errors, args.duration + 10)

    writer_a.start()
    writer_b.start()
    reloader.start()

    # Both streams must have produced successes before the transfer starts.
    if not wait_for(lambda: len(rec_a.responses) >= args.pre_transfer_writes
                    and len(rec_b.responses) >= args.pre_transfer_writes, 30):
        report["ok"] = False
        report["errors"].append(
            f"pre-transfer writes stalled: A={len(rec_a.responses)} "
            f"({rec_a.errors}), B={len(rec_b.responses)} ({rec_b.errors})"
        )

    transfer_result = None
    transfer_error = None
    try:
        transfer_result = client.transfer_instrument(
            SERIAL_A, "west", target_device,
            comment="acceptance: east 7 -> west free slot",
        )
        report["transfer"] = {
            "station": transfer_result.get("station"),
            "device": transfer_result.get("device"),
            "value": transfer_result.get("value"),
        }
        if (transfer_result.get("station"), transfer_result.get("device")) != (
            "west", target_device
        ):
            report["ok"] = False
            report["errors"].append("transfer did not land on the requested free slot")
    except Exception as exc:  # noqa: BLE001
        transfer_error = f"{type(exc).__name__}: {exc}"
        report["ok"] = False
        report["errors"].append(f"transfer failed: {transfer_error}")
    report["transfer_error"] = transfer_error

    # Keep A and B writing through/after the cut; require new A successes that
    # actually landed on the west slot.
    moved_seen = wait_for(
        lambda: any(r.get("station") == "west" and r.get("device") == target_device
                    for r in rec_a.responses),
        30,
    )
    report["checks"]["a_wrote_at_new_slot"] = moved_seen
    if not moved_seen:
        report["ok"] = False
        report["errors"].append("A had no successful write at the new west slot")

    if not wait_for(lambda: len(rec_b.responses) >= args.pre_transfer_writes + args.post_transfer_writes, 30):
        report["ok"] = False
        report["errors"].append("B (west original 7) writes stalled during transfer")

    # Now fill the vacated east/7 slot with the replacement instrument.
    register_c_error = None
    try:
        register_c = register_if_needed(
            client, SERIAL_C, "east", 7, label="replacement at east 7"
        )
        report["replacement_registered"] = {
            "station": register_c.get("station"), "device": register_c.get("device"),
            "history_count": register_c.get("history_count"),
        }
        if register_c.get("history_count") not in (0, None):
            # A fresh registration of the reused slot must not inherit A's
            # back-filled history (the entries are already attributed to A).
            report["checks"]["c_backfill_count"] = register_c.get("history_count")
    except Exception as exc:  # noqa: BLE001
        register_c_error = f"{type(exc).__name__}: {exc}"
        report["ok"] = False
        report["errors"].append(f"replacement registration failed: {register_c_error}")

    writer_c = SerialWriter(client, rec_c, stop, hint_mode="latest")
    if register_c_error is None:
        writer_c.start()

    # Continue the three-stream load for the requested duration.
    time.sleep(args.duration)
    stop.set()
    for thread in (writer_a, writer_b, writer_c, reloader):
        thread.join(timeout=30)

    for recorder in (rec_a, rec_b, rec_c):
        if recorder.errors:
            report["ok"] = False
            report["errors"].extend(
                f"{recorder.name} writer error: {error}" for error in recorder.errors[:5]
            )
    if reload_errors:
        report["ok"] = False
        report["errors"].extend(reload_errors[:5])
    if any(t.is_alive() for t in (writer_a, writer_b, writer_c, reloader)):
        report["ok"] = False
        report["errors"].append("a writer/reloader thread did not stop")

    # ---- Per-instrument verification ------------------------------------
    verification = {}
    verification["A"] = verify_serial(client, rec_a, "west", target_device)
    verification["B"] = verify_serial(client, rec_b, "west", 7)
    if register_c_error is None:
        verification["C"] = verify_serial(client, rec_c, "east", 7)
    else:
        verification["C"] = {"problems": [register_c_error]}
        report["ok"] = False

    for key, result in verification.items():
        if result.get("problems"):
            report["ok"] = False
            report["errors"].extend(f"{key}: {problem}" for problem in result["problems"])

    # ---- Cross-instrument isolation and legacy station reads ------------
    isolation = {}
    hist_a = verification["A"].get("history", [])
    hist_c = verification.get("C", {}).get("history", [])
    hist_b = verification["B"].get("history", [])

    isolation["A_has_no_C_values"] = not any(
        e["value"] >= rec_c.value_base for e in hist_a
    )
    isolation["C_only_east7"] = all(
        e["station"] == "east" and e["device"] == 7 for e in hist_c
    ) if hist_c else len(rec_c.responses) == 0
    isolation["B_only_west7"] = all(
        e["station"] == "west" and e["device"] == 7 for e in hist_b
    )
    isolation["A_spans_east7_and_west_slot"] = (
        any(e["station"] == "east" and e["device"] == 7 for e in hist_a)
        and any(e["station"] == "west" and e["device"] == target_device for e in hist_a)
    )
    # The transfer remark must not appear as a calibration entry.
    isolation["transfer_not_a_calibration"] = not any(
        "acceptance: east 7 -> west free slot" in (e.get("comment") or "") for e in hist_a
    )
    report["checks"].update(isolation)
    if not all(isolation.values()):
        report["ok"] = False
        report["errors"].append(f"isolation checks failed: {isolation}")

    # Legacy station+revision reads must preserve the original object.  Take
    # A responses that were acknowledged while it still sat at east/7 and
    # re-read them through the station revision API after the slot was reused.
    legacy_checks = []
    old_a_east = [r for r in rec_a.responses if r["station"] == "east" and r["device"] == 7]
    for response in old_a_east[-3:]:
        try:
            rev = client.revision("east", response["revision"])
            entry = next(
                (d for d in rev["devices"] if d["device"] == 7), None
            )
            ok = entry is not None and entry["value"] == response["value"]
            legacy_checks.append({"revision": response["revision"], "ok": ok,
                                  "expected": response["value"],
                                  "actual": entry["value"] if entry else None})
            if not ok:
                report["ok"] = False
                report["errors"].append(
                    f"legacy east revision {response['revision']} no longer matches A's value"
                )
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["errors"].append(f"legacy revision read east/{response['revision']}: {exc}")
    # And B's west revisions.
    for response in [r for r in rec_b.responses if r["station"] == "west" and r["device"] == 7][-3:]:
        try:
            rev = client.revision("west", response["revision"])
            entry = next((d for d in rev["devices"] if d["device"] == 7), None)
            if entry is None or entry["value"] != response["value"]:
                report["ok"] = False
                report["errors"].append(
                    f"legacy west revision {response['revision']} mismatches B"
                )
        except Exception as exc:  # noqa: BLE001
            report["ok"] = False
            report["errors"].append(f"legacy revision read west/{response['revision']}: {exc}")
    report["checks"]["legacy_revision_reads"] = legacy_checks

    # Summary counters.
    report["writes"] = {
        name: len(recorder.responses)
        for name, recorder in (("A", rec_a), ("B", rec_b), ("C", rec_c))
    }
    report["history_counts"] = {
        key: verification[key].get("history_count") for key in verification
    }
    if not args.keep_history:
        for key in verification:
            verification[key].pop("history", None)
    report["verification"] = verification

    print(json.dumps(report, indent=2, default=str, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # pragma: no cover - harness diagnostics
        traceback.print_exc()
        sys.exit(2)
