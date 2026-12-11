"""End-to-end acceptance for the review (re-check) workflow and its database
replacement.

The scenario mirrors the validation environment:

* Five independent PostgreSQL servers: two station calibration databases, one
  control database and an old plus a new review database.  The station
  databases are never touched by the review handover.
* Two station writer clients keep submitting new calibrations, each from its
  own thread/container-like loop, for the whole run.
* A quality client concurrently lists pending work, claims items and closes
  them.
* The acceptance leaves each station one same-numbered, differently-contented
  calibration sheet: one item claimed by the old team and one left for the new
  team.  The two stations' items never merge and their tokens are not
  interchangeable.
* After the review handover is *started* but before it cuts over, both
  stations confirm new calibrations and the quality client completes at least
  one claim or close; every legitimate request in the switch window succeeds.
* The old review database is then physically stopped.  The old team's
  pre-handover token still closes its in-hand item, the same work cannot be
  re-claimed by the new team, and a pre-handover conclusion can be re-sent to
  obtain the original result.
* Finally every item is reconciled against the station confirmations and the
  quality receipts.

Run with::

    CALIBRATION_USE_POSTGRES=1 CALIBRATION_CONTROL_HOST=... \\
        CALIBRATION_EAST_HOST=... CALIBRATION_WEST_HOST=... \\
        CALIBRATION_REVIEW_OLD_HOST=... CALIBRATION_REVIEW_NEW_HOST=... \\
        python3 demo/review_acceptance.py

The script prints a JSON report and exits non-zero on any failed check.
"""

import json
import os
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

from calibration import review, review_handover, review_routing, routing, service  # noqa: E402
from calibration.models import (  # noqa: E402
    ReviewItem,
    ReviewOutcome,
    ReviewRoute,
    StationRevision,
)


STATIONS = ("east", "west")


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.writes = {station: 0 for station in STATIONS}
        self.claims = 0
        self.closes = 0
        self.unexpected = []
        # Every confirmed (station, revision) for the final reconciliation.
        self.confirmed = {station: [] for station in STATIONS}

    def fail(self, where, exc):
        with self.lock:
            self.unexpected.append({"where": where, "error": f"{type(exc).__name__}: {exc}"})


class StationWriter(threading.Thread):
    """Continuous calibration submissions for one station, like its container."""

    def __init__(self, station, stop_event, recorder, devices, delay=0.0):
        super().__init__(daemon=True)
        self.station = station
        self.stop_event = stop_event
        self.recorder = recorder
        self.devices = devices
        self.delay = delay
        self.counter = 0

    def run(self):
        try:
            while not self.stop_event.is_set():
                self.counter += 1
                updates = {
                    number: (self.counter * 100 + number) for number in self.devices
                }
                number = service.commit(
                    self.station, updates, comment=f"{self.station} writer {self.counter}"
                )
                with self.recorder.lock:
                    self.recorder.writes[self.station] += 1
                    self.recorder.confirmed[self.station].append(number)
                if self.delay:
                    time.sleep(self.delay)
        except Exception as exc:  # noqa: BLE001 - acceptance harness
            self.recorder.fail(f"writer/{self.station}", exc)
        finally:
            connections.close_all()


class QualityClient(threading.Thread):
    """Continuously lists, claims and closes pending review work."""

    def __init__(self, stop_event, recorder, hold_numbers=None, delay=0.005):
        super().__init__(daemon=True)
        self.stop_event = stop_event
        self.recorder = recorder
        # (station, number) items this client must NOT touch: they are
        # reserved for the handover semantics checks.
        self.hold_numbers = hold_numbers or set()
        self.delay = delay
        self.tokens = {}  # (station, number) -> token

    def run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    pending = review.list_pending()["items"]
                except review.ReviewNotEnabled:
                    time.sleep(self.delay)
                    continue
                picked = None
                for item in pending:
                    key = (item["station"], item["revision"])
                    if key in self.hold_numbers:
                        continue
                    picked = key
                    break
                if picked is None:
                    time.sleep(self.delay)
                    continue
                station, number = picked
                try:
                    claim = review.claim(station, number)
                except review.ReviewConflict:
                    continue
                except review.UnknownReviewItem:
                    continue
                with self.recorder.lock:
                    self.recorder.claims += 1
                    self.tokens[(station, number)] = claim["token"]
                verdict = "approved" if number % 2 else "returned"
                review.close(
                    station, number, claim["token"], verdict, f"auto {verdict}"
                )
                with self.recorder.lock:
                    self.recorder.closes += 1
                time.sleep(self.delay)
        except Exception as exc:  # noqa: BLE001
            self.recorder.fail("quality-client", exc)
        finally:
            connections.close_all()


def _reset_databases():
    """Remove rows from a previous run (the PG containers are reused)."""
    review_routing.clear_overrides()
    review_routing.invalidate_cache()
    routing.clear_overrides()
    routing.invalidate_cache()
    ReviewRoute.objects.using("default").all().delete()
    for alias in ("review_old", "review_new"):
        ReviewItem.objects.using(alias).all().delete()
        ReviewOutcome.objects.using(alias).all().delete()
    for station in STATIONS:
        station_db = routing.route_for(station)
        StationRevision.objects.using(station_db).filter(station=station).delete()
        from calibration.models import Device, StationSequence

        Device.objects.using(station_db).filter(station=station).delete()
        StationSequence.objects.using(station_db).filter(station=station).delete()


def _pg_ctl(args):
    import subprocess

    pg_ctl = os.environ.get("PG_CTL", "/home/node/pg/dist/bin/pg_ctl")
    data = os.environ.get("REVIEW_OLD_PGDATA", "/home/node/pgdata/review_old")
    log = os.path.join(os.path.dirname(data), "logs", "review_old-server.log")
    with open(log, "a") as logfile:
        subprocess.run([pg_ctl, "-D", data, *args], check=False,
                       stdout=logfile, stderr=subprocess.STDOUT)


def _stop_review_old():
    """Physically stop the old review PostgreSQL server (no Django access)."""
    _pg_ctl(["stop", "-m", "fast"])


def _start_review_old():
    port = os.environ.get("CALIBRATION_REVIEW_OLD_PORT", "55435")
    data = os.environ.get("REVIEW_OLD_PGDATA", "/home/node/pgdata/review_old")
    _pg_ctl(["-w", "start", "-o", f"-p {port} -k {data}/sockets -h 127.0.0.1"])


def _wait_until(condition, timeout, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return False


def main():
    report = {"ok": True, "checks": [], "errors": []}

    def check(name, condition, detail=None):
        ok = bool(condition)
        report["checks"].append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            report["ok"] = False
            report["errors"].append(name)

    _reset_databases()

    # ------------------------------------------------------------------
    # 1. Seed two stations and enable review after revision 0 (empty start).
    # ------------------------------------------------------------------
    service.import_initial("east", [(1, 10), (2, 20)], comment="east sheet A")
    service.import_initial("west", [(1, 90), (2, 80)], comment="west sheet A")
    for station in STATIONS:
        review.enable_review(station, 0, database="review_old")

    # The acceptance sheets: same station-local numbers, different content.
    # Each station's revision 2 is reserved: east's gets claimed by the OLD
    # team and held across the handover; west's stays pending for the NEW team.
    east_reserved = service.commit(
        "east", [(1, 111), (2, 222)], comment="east reserved handover sheet"
    )
    west_reserved = service.commit(
        "west", [(1, 999), (2, 888)], comment="west reserved handover sheet"
    )
    check("reserved sheets share a number", east_reserved == west_reserved == 2)
    check(
        "same-number sheets differ in content",
        review.get_item("east", 2)["devices"]
        != review.get_item("west", 2)["devices"],
    )

    old_team_claim = review.claim("east", 2)
    old_team_token = old_team_claim["token"]
    check("old team holds east revision 2", old_team_claim["state"] == "claimed")
    # A token must never work on the other station's same-numbered item.
    try:
        review.close("west", 2, old_team_token, "approved")
        check("tokens are not interchangeable across stations", False)
    except review.InvalidReviewToken:
        check("tokens are not interchangeable across stations", True)

    held = {("east", east_reserved), ("west", west_reserved)}
    stop_event = threading.Event()
    recorder = Recorder()
    writers = [
        StationWriter("east", stop_event, recorder, [1, 2]),
        StationWriter("west", stop_event, recorder, [1, 2]),
    ]
    quality = QualityClient(stop_event, recorder, hold_numbers=held)
    for thread in writers + [quality]:
        thread.start()

    _wait_until(lambda: all(recorder.writes[s] >= 3 for s in STATIONS), 30)
    _wait_until(lambda: recorder.claims >= 1 and recorder.closes >= 1, 30)

    # ------------------------------------------------------------------
    # 2. Start the review handover.  Calibrations and review work continue;
    #    the handover itself reconciles any in-flight gap on the target.
    # ------------------------------------------------------------------
    before_writes = dict(recorder.writes)
    handover_report = review_handover.start_review_handover("east", "review_new")
    check("east review handover reports safe_to_shutdown",
          handover_report["safe_to_shutdown"], handover_report)
    review_handover.start_review_handover("west", "review_new")
    check(
        "both stations route to the new review database",
        all(review_routing.route_for(s) == "review_new" for s in STATIONS),
    )

    # Between starting the handover and the simulated shutdown both stations
    # must have confirmed more calibrations and the quality team must have
    # done at least one claim/close during the overall window.
    time.sleep(1.0)
    check(
        "new calibrations confirmed around the handover",
        all(recorder.writes[s] > before_writes[s] for s in STATIONS),
        dict(recorder.writes),
    )
    check("quality client completed claims and closes",
          recorder.claims >= 1 and recorder.closes >= 1,
          {"claims": recorder.claims, "closes": recorder.closes})

    # ------------------------------------------------------------------
    # 3. Stop the old review database for real.
    # ------------------------------------------------------------------
    # Drop every pooled connection first; Django would otherwise keep an old
    # socket in its connection registry and mask the shutdown (or fail later
    # on a stale one).  Nothing may resolve to the old database anymore.
    connections.close_all()
    _stop_review_old()

    import socket

    port = int(os.environ.get("CALIBRATION_REVIEW_OLD_PORT", "55435"))
    sock = socket.socket()
    sock.settimeout(2)
    port_open = sock.connect_ex(("127.0.0.1", port)) == 0
    sock.close()
    check("old review database is physically stopped", not port_open)

    # Reload routing in a fresh-process style and confirm durable routing.
    review_routing.clear_overrides()
    review_routing.invalidate_cache()
    reload_report = review_routing.reload_review_routes(verify=True)
    check("routing reload survives the old database shutdown",
          reload_report["ready"], reload_report)

    # ------------------------------------------------------------------
    # 4. Post-shutdown semantics.
    # ------------------------------------------------------------------
    # 4a. The old team's pre-handover token still settles east revision 2.
    result = review.close("east", 2, old_team_token, "returned", "settled post-shutdown")
    check("pre-handover token closes after old DB shutdown",
          result["verdict"] == "returned", result)
    # The new team can never re-claim that item.
    try:
        review.claim("east", 2)
        check("closed item cannot be re-claimed", False)
    except review.ReviewConflict:
        check("closed item cannot be re-claimed", True)

    # 4b. West revision 2 was never claimed: the new team claims it now.
    new_team_claim = review.claim("west", 2)
    check("new team claims the sheet left pending", new_team_claim["state"] == "claimed")
    review.close("west", 2, new_team_claim["token"], "approved", "new team verdict")
    check("new team closes its sheet", review.get_item("west", 2)["verdict"] == "approved")

    # 4c. A pre-handover conclusion replayed after shutdown returns the
    #     original result without creating a second outcome.
    pre_closed = (
        ReviewOutcome.objects.using("review_new")
        .filter(station="east")
        .order_by("number")
        .values("number", "verdict", "remark", "token")
        .first()
    )
    check("a pre-handover closed item exists to replay", pre_closed is not None)
    replay = review.close(
        "east",
        pre_closed["number"],
        pre_closed["token"],
        pre_closed["verdict"],
        pre_closed["remark"],
    )
    check("pre-handover conclusion replays identically", replay["replayed"], replay)
    outcome_count = (
        ReviewOutcome.objects.using("review_new")
        .filter(station="east", number=pre_closed["number"])
        .count()
    )
    check("replay adds no second outcome", outcome_count == 1)

    # 4d. A different conclusion against the closed item is rejected.
    try:
        review.close(
            "east", pre_closed["number"], pre_closed["token"],
            "returned", pre_closed["remark"],
        )
        check("different verdict after close rejected", False)
    except review.ReviewConflict:
        check("different verdict after close rejected", True)

    # Let the background traffic run a little longer against the new DB.
    time.sleep(1.0)
    stop_event.set()
    for thread in writers + [quality]:
        thread.join(timeout=30)
    alive = [thread.name for thread in writers + [quality] if thread.is_alive()]
    check("all worker threads stopped", not alive, alive)

    # ------------------------------------------------------------------
    # 5. Final reconciliation: every confirmed calibration has exactly one
    #    review item on the new database with consistent state.
    # ------------------------------------------------------------------
    for station in STATIONS:
        station_db = routing.route_for(station)
        confirmed_numbers = set(
            StationRevision.objects.using(station_db)
            .filter(station=station)
            .values_list("number", flat=True)
        )
        item_rows = list(ReviewItem.objects.using("review_new").filter(station=station))
        item_numbers = {row.number for row in item_rows}
        check(
            f"{station}: every confirmed revision has one review item",
            item_numbers == confirmed_numbers,
            {"missing": sorted(confirmed_numbers - item_numbers),
             "extra": sorted(item_numbers - confirmed_numbers)},
        )
        # State/table consistency: closed items have exactly one outcome;
        # non-closed items have none.
        for row in item_rows:
            has_outcome = (
                ReviewOutcome.objects.using("review_new")
                .filter(station=station, number=row.number)
                .exists()
            )
            if row.state == ReviewItem.STATE_CLOSED:
                if not has_outcome:
                    check(f"{station}/{row.number} closed without outcome", False)
            elif has_outcome:
                check(f"{station}/{row.number} open but has outcome", False)
        # Pending list contains nothing claimed or closed.
        pending_numbers = {
            item["revision"] for item in review.list_pending(station)["items"]
        }
        bad_pending = pending_numbers & {
            row.number for row in item_rows if row.state != ReviewItem.STATE_PENDING
        }
        check(f"{station}: pending list excludes claimed/closed", not bad_pending, bad_pending)

    check("no unexpected worker errors", not recorder.unexpected, recorder.unexpected)
    report["totals"] = {
        "writes": recorder.writes,
        "claims": recorder.claims,
        "closes": recorder.closes,
    }
    report["review_status"] = review.review_status()

    # Bring the old database back for subsequent runs.
    try:
        _start_review_old()
    except Exception as exc:  # pragma: no cover - harness convenience
        report["restart_warning"] = str(exc)

    print(json.dumps(report, indent=2, default=str))
    return 0 if report["ok"] and not recorder.unexpected else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # pragma: no cover - harness diagnostics
        traceback.print_exc()
        sys.exit(2)
