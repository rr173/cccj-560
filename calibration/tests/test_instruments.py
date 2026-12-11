"""Tests for physical-instrument (factory serial) transfer and serial writes."""

import threading
import time

from django.test import Client, TestCase, TransactionTestCase

from calibration import instruments, routing, service
from calibration.models import (
    Device,
    Instrument,
    InstrumentEvent,
    InstrumentMove,
    StationRevision,
)


class InstrumentTestCase(TestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        for alias, station in (("east", "east"), ("west", "west")):
            StationRevision.objects.using(alias).filter(station=station).delete()
            InstrumentEvent.objects.using(alias).all().delete()
            Device.objects.using(alias).filter(station=station).delete()
        InstrumentMove.objects.using("default").all().delete()
        Instrument.objects.using("default").all().delete()
        self.client = Client()

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        # Worker threads keep thread-local PostgreSQL sessions; close them so
        # the test runner can drop the test databases on teardown.
        from django.db import connections

        connections.close_all()
        super().tearDown()

    def seed(self, station="east", devices=((7, 100),)):
        return service.import_initial(station, list(devices))

    def register(self, serial, station, device, **kwargs):
        return instruments.register_instrument(serial, station, device, **kwargs)


class RegistrationHistoryTests(InstrumentTestCase):
    def test_register_backfills_existing_slot_history(self):
        self.seed("east", [(7, 100)])  # revision 1
        rev2 = service.commit("east", [(7, 101)], comment="before registration")

        view = self.register("SN-E7", "east", 7, label="East 7")
        self.assertEqual(view["serial"], "SN-E7")
        self.assertEqual((view["station"], view["device"]), ("east", 7))
        self.assertEqual(view["value"], 101)
        self.assertEqual(view["revision"], rev2)
        self.assertEqual(view["history_count"], 2)

        entries = {(e["revision"], e["value"], e["comment"]): e for e in view["history"]}
        self.assertIn((1, 100, "Initial calibration import."), entries)
        self.assertIn((rev2, 101, "before registration"), entries)
        first = entries[(1, 100, "Initial calibration import.")]
        self.assertEqual(first["station"], "east")
        self.assertEqual(first["device"], 7)
        self.assertEqual(first["number"], 7)
        self.assertIsNotNone(first["created_at"])

        device = Device.objects.using("east").get(station="east", number=7)
        self.assertEqual(device.serial, "SN-E7")
        self.assertEqual(
            InstrumentEvent.objects.using("east").filter(serial="SN-E7").count(), 2
        )
        self.assertEqual(Instrument.objects.using("default").get(serial="SN-E7").label, "East 7")
        self.assertEqual(InstrumentMove.objects.using("default").count(), 1)

    def test_register_is_idempotent(self):
        self.seed("east", [(7, 1)])
        first = self.register("SN-E7", "east", 7)
        second = self.register("SN-E7", "east", 7)
        self.assertEqual(first["history_count"], second["history_count"])
        self.assertEqual(Instrument.objects.using("default").count(), 1)
        self.assertEqual(InstrumentMove.objects.using("default").count(), 1)

    def test_duplicate_serial_at_other_slot_must_transfer(self):
        self.seed("east", [(7, 1)])
        self.seed("west", [(8, 2)])
        self.register("SN-E7", "east", 7)
        with self.assertRaises(instruments.InstrumentAlreadyRegistered):
            self.register("SN-E7", "west", 8)

    def test_cannot_register_slot_bound_to_another_serial(self):
        self.seed("east", [(7, 1)])
        self.register("SN-A", "east", 7)
        # The station-side binding is still present and the registry slot is
        # unique, so a second serial cannot claim the same slot.
        with self.assertRaises((instruments.InstrumentSlotOccupied, instruments.InstrumentAlreadyRegistered)):
            self.register("SN-B", "east", 7)

    def test_unknown_station_and_bad_input(self):
        with self.assertRaises(service.UnknownStation):
            self.register("SN-X", "north", 1)
        with self.assertRaises(instruments.InvalidInstrumentRequest):
            self.register("", "east", 7)
        with self.assertRaises(instruments.InvalidInstrumentRequest):
            self.register("SN-X", "east", "x")


class SerialCommitTests(InstrumentTestCase):
    def setUp(self):
        super().setUp()
        self.seed("east", [(7, 100)])
        self.register("SN-A", "east", 7)

    def test_serial_commit_returns_actual_location_and_appends_once(self):
        response = instruments.commit_instrument("SN-A", 200, "serial calibration")
        self.assertEqual(response.station, "east")
        self.assertEqual(response.device, 7)
        self.assertEqual(response.value, 200)
        self.assertEqual(response.revision, 2)  # import was revision 1
        self.assertTrue(response.hint_matched)

        view = instruments.read_instrument("SN-A")
        self.assertEqual(view["value"], 200)
        self.assertEqual(view["revision"], 2)
        self.assertEqual(view["history_count"], 2)  # backfilled import + new commit
        newest = view["history"][-1]
        self.assertEqual(
            (newest["station"], newest["device"], newest["revision"], newest["value"], newest["comment"]),
            ("east", 7, 2, 200, "serial calibration"),
        )
        # Exactly one event per revision for this instrument.
        from django.db.models import Count

        rows = (
            InstrumentEvent.objects.using("east")
            .filter(serial="SN-A")
            .values("revision_number")
            .annotate(n=Count("id"))
        )
        self.assertTrue(all(row["n"] == 1 for row in rows))

    def test_same_value_writeback_is_an_independent_calibration(self):
        instruments.commit_instrument("SN-A", 100, "same value again")  # 100 was import value
        instruments.commit_instrument("SN-A", 100, "same value yet again")
        history = instruments.instrument_history("SN-A")
        revisions = [entry["revision"] for entry in history]
        self.assertEqual(len(revisions), len(set(revisions)))
        self.assertEqual(revisions[-2:], [2, 3])
        self.assertEqual([e["comment"] for e in history[-2:]], ["same value again", "same value yet again"])
        group = service.read_group("east", [7])
        self.assertEqual(group["devices"][0]["revision"], 3)

    def test_unknown_serial(self):
        with self.assertRaises(instruments.UnknownInstrument):
            instruments.commit_instrument("SN-NOPE", 1, "x")
        with self.assertRaises(instruments.UnknownInstrument):
            instruments.read_instrument("SN-NOPE")

    def test_bad_value(self):
        with self.assertRaises(instruments.InvalidInstrumentRequest):
            instruments.commit_instrument("SN-A", "not-a-number")


class TransferScenarioTests(InstrumentTestCase):
    """The acceptance scenario: east 7 moves to a west free slot; east 7 is
    then filled by a replacement; west's original 7 keeps calibrating."""

    def setup_scenario(self):
        # East slot 7 holds the moving instrument A with prior history.
        self.seed("east", [(7, 1000)])
        service.commit("east", [(7, 1010)], comment="A east calibration 1")
        service.commit("east", [(7, 1020)], comment="A east calibration 2")
        # West slot 7 holds the original west instrument B.
        self.seed("west", [(7, 9000), (1, 1)])
        service.commit("west", [(7, 9010)], comment="B west calibration 1")
        # Register the existing slot<->serial correspondences.
        self.register("SN-A", "east", 7)
        self.register("SN-B", "west", 7)
        return {
            "a_east_last_rev": 3,  # import=1, two commits -> 3
            "b_west_last_rev": 2,  # import=1, one commit -> 2
        }

    def test_transfer_moves_identity_and_preserves_value(self):
        self.setup_scenario()
        before_a = instruments.read_instrument("SN-A")
        self.assertEqual(before_a["value"], 1020)

        report = instruments.transfer_instrument("SN-A", "west", 8, comment="east 7 -> west free 8")
        self.assertEqual((report["station"], report["device"]), ("west", 8))
        # Transfer does not reset the current calibration value.
        self.assertEqual(report["value"], 1020)
        self.assertEqual(report["history_count"], 3)

        # Destination slot exists in the west database carrying A's value/binding.
        target = Device.objects.using("west").get(station="west", number=8)
        self.assertEqual(target.value, 1020)
        self.assertEqual(target.serial, "SN-A")
        # Source slot is released but its row and history remain.
        source = Device.objects.using("east").get(station="east", number=7)
        self.assertEqual(source.serial, "")
        self.assertEqual(source.value, 1020)
        # No calibration revision was created by the transfer.
        self.assertEqual(StationRevision.objects.using("east").filter(station="east").count(), 3)
        self.assertEqual(StationRevision.objects.using("west").filter(station="west").count(), 2)
        # Move timeline records the transfer.
        move = InstrumentMove.objects.using("default").get(serial="SN-A", kind="transfer")
        self.assertEqual((move.from_station, move.from_number), ("east", 7))
        self.assertEqual((move.to_station, move.to_number), ("west", 8))

    def test_occupied_destination_is_rejected(self):
        self.setup_scenario()
        instruments.transfer_instrument("SN-A", "west", 8)
        # west/8 now belongs to A itself; west/7 belongs to B.
        with self.assertRaises(instruments.DestinationOccupied):
            instruments.transfer_instrument("SN-B", "west", 8)
        with self.assertRaises(instruments.DestinationOccupied):
            instruments.transfer_instrument("SN-A", "west", 7)
        # Nothing changed after the rejected transfers.
        self.assertEqual(
            Instrument.objects.using("default").get(serial="SN-B").number, 7
        )
        self.assertEqual(Device.objects.using("west").filter(station="west").count(), 3)  # 1,7,8

    def test_stale_old_hint_still_calibrates_moved_instrument(self):
        self.setup_scenario()
        instruments.transfer_instrument("SN-A", "west", 8)

        # Client still sends the old east/7 hint from its previous response.
        response = instruments.commit_instrument(
            "SN-A", 2000, "A after move with stale hint",
            hint={"station": "east", "device": 7},
        )
        self.assertEqual((response.station, response.device), ("west", 8))
        self.assertFalse(response.hint_matched)
        # West sequence: import west rev1 (devices 1,7 group), B commit rev2,
        # then A's first west submission is rev3.
        self.assertEqual(response.revision, 3)

        a_view = instruments.read_instrument("SN-A")
        self.assertEqual(a_view["value"], 2000)
        self.assertEqual((a_view["station"], a_view["device"]), ("west", 8))
        self.assertEqual(a_view["revision_station"], "west")
        # Complete serial history spans east (3 entries) and west (1 entry).
        self.assertEqual(a_view["history_count"], 4)
        stations_numbers = [(e["station"], e["device"]) for e in a_view["history"]]
        self.assertIn(("east", 7), stations_numbers)
        self.assertIn(("west", 8), stations_numbers)
        newest = a_view["history"][-1]
        self.assertEqual(
            (newest["station"], newest["device"], newest["revision"], newest["value"]),
            ("west", 8, 3, 2000),
        )
        # The old east slot was not written by the stale-hint request.
        east7 = Device.objects.using("east").get(station="east", number=7)
        self.assertEqual(east7.value, 1020)
        # West original 7 (B) is untouched.
        west7 = Device.objects.using("west").get(station="west", number=7)
        self.assertEqual(west7.value, 9010)

    def test_old_station_revision_keeps_original_meaning_after_reassignment(self):
        self.setup_scenario()
        instruments.transfer_instrument("SN-A", "west", 8)
        # Replace east/7 with a new instrument C.
        self.register("SN-C", "east", 7)
        c_response = instruments.commit_instrument("SN-C", 3000, "replacement first calibration")
        self.assertEqual((c_response.station, c_response.device), ("east", 7))

        # Station+revision reads still describe A's actual calibrations.
        rev1 = service.read_revision("east", 1)
        self.assertEqual({d.number: d.value for d in rev1.devices}, {7: 1000})
        rev3 = service.read_revision("east", 3)
        self.assertEqual({d.number: d.value for d in rev3.devices}, {7: 1020})
        # The replacement's write is east revision 4 and only appears in C's
        # serial history, never in A's.
        self.assertEqual(c_response.revision, 4)
        c_view = instruments.read_instrument("SN-C")
        self.assertEqual([(e["revision"], e["value"]) for e in c_view["history"]], [(4, 3000)])
        a_view = instruments.read_instrument("SN-A")
        self.assertFalse(any(e["value"] == 3000 for e in a_view["history"]))
        self.assertFalse(any(e["station"] == "east" and e["revision"] == 4 for e in a_view["history"]))
        # Current slot value is the replacement's.
        east7 = Device.objects.using("east").get(station="east", number=7)
        self.assertEqual(east7.value, 3000)
        self.assertEqual(east7.serial, "SN-C")

    def test_three_instruments_final_values_and_histories(self):
        self.setup_scenario()
        instruments.transfer_instrument("SN-A", "west", 8)
        self.register("SN-C", "east", 7)

        confirmed = {"SN-A": [], "SN-B": [], "SN-C": []}
        for i in range(5):
            r = instruments.commit_instrument(
                "SN-A", 2000 + i, f"A write {i}",
                hint={"station": "east", "device": 7} if i % 2 == 0 else None,
            )
            confirmed["SN-A"].append(r.as_dict())
        for i in range(5):
            r = instruments.commit_instrument("SN-B", 9000 + i, f"B write {i}")
            confirmed["SN-B"].append(r.as_dict())
        for i in range(3):
            r = instruments.commit_instrument("SN-C", 3000 + i, f"C write {i}")
            confirmed["SN-C"].append(r.as_dict())

        for serial, responses in confirmed.items():
            view = instruments.read_instrument(serial)
            history_keys = [
                (e["station"], e["revision"], e["device"], e["value"], e["comment"])
                for e in view["history"]
            ]
            for response in responses:
                key = (
                    response["station"], response["revision"], response["device"],
                    response["value"], response["comment"],
                )
                self.assertIn(key, history_keys, f"{serial} missing {key}")
                # Each confirmed response appears exactly once.
                self.assertEqual(history_keys.count(key), 1)
            last = responses[-1]
            self.assertEqual(view["value"], last["value"])
            self.assertEqual((view["station"], view["device"]), (last["station"], last["device"]))

        # Slot isolation at the end.
        self.assertEqual(Device.objects.using("east").get(station="east", number=7).value, 3002)
        self.assertEqual(Device.objects.using("west").get(station="west", number=7).value, 9004)
        self.assertEqual(Device.objects.using("west").get(station="west", number=8).value, 2004)
        # C's reused slot history contains only C's writes (no A leakage).
        c_history = instruments.instrument_history("SN-C")
        self.assertEqual(len(c_history), 3)
        self.assertTrue(all(e["station"] == "east" and e["device"] == 7 for e in c_history))
        # B never left west/7.
        b_history = instruments.instrument_history("SN-B")
        self.assertTrue(all(e["station"] == "west" and e["device"] == 7 for e in b_history))


class InstrumentHttpTests(InstrumentTestCase):
    def post_json(self, path, body):
        return self.client.post(path, data=__import__("json").dumps(body),
                                content_type="application/json")

    def test_register_transfer_commit_and_read_over_http(self):
        self.seed("east", [(7, 100)])
        self.seed("west", [(7, 99)])

        response = self.post_json("/calibration/api/instruments/register/",
                                  {"serial": "SN-A", "station": "east", "device": 7})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["history_count"], 1)

        response = self.post_json(
            "/calibration/api/instruments/SN-A/calibrations/",
            {"value": 1234, "comment": "http serial", "station": "east", "device": 7},
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body, {
            "serial": "SN-A", "station": "east", "device": 7, "number": 7,
            "station_number": 7, "revision": 2, "value": 1234,
            "comment": "http serial", "hint_station": "east", "hint_device": 7,
            "hint_matched": True,
        })

        response = self.post_json("/calibration/api/instruments/transfer/",
                                  {"serial": "SN-A", "station": "west", "device": 8,
                                   "comment": "http move"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["station"], "west")

        # Stale hint through the URL-style endpoint too.
        response = self.post_json(
            "/calibration/api/stations/east/calibrations/",
            {"serial": "SN-A", "value": 4321, "comment": "stale hint http",
             "station": "east", "device": 7},
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["station"], body["device"], body["revision"]), ("west", 8, 2))
        self.assertFalse(body["hint_matched"])

        response = self.client.get("/calibration/api/instruments/SN-A/history/")
        self.assertEqual(response.status_code, 200)
        history = response.json()["history"]
        self.assertEqual([(e["station"], e["device"]) for e in history],
                         [("east", 7), ("east", 7), ("west", 8)])

        response = self.client.get("/calibration/api/instruments/")
        self.assertEqual(response.status_code, 200)
        serials = {item["serial"]: item for item in response.json()["instruments"]}
        self.assertEqual(set(serials), {"SN-A"})
        self.assertEqual(serials["SN-A"]["station"], "west")

    def test_http_error_codes(self):
        self.seed("east", [(7, 1)])
        response = self.post_json("/calibration/api/instruments/register/",
                                  {"serial": "SN-A", "station": "east", "device": 7})
        self.assertEqual(response.status_code, 201)
        response = self.post_json("/calibration/api/instruments/SN-A/calibrations/",
                                  {"value": "nope"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

        response = self.client.get("/calibration/api/instruments/SN-UNKNOWN/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "unknown_instrument")

        # west/7 exists (seeded? not here) -> create it first.
        self.seed("west", [(7, 5)])
        response = self.post_json("/calibration/api/instruments/transfer/",
                                  {"serial": "SN-A", "station": "west", "device": 7})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "destination_occupied")

        response = self.post_json("/calibration/api/instruments/register/",
                                  {"serial": "SN-A", "station": "east", "device": 7})
        self.assertEqual(response.status_code, 201)  # idempotent

    def test_alternative_path_shapes_and_group_body(self):
        self.seed("east", [(7, 1)])
        # Singular /instrument/ register alias with 'number' key.
        response = self.post_json("/calibration/api/instrument/register/",
                                  {"serial": "SN-ALT", "station": "east", "number": 7})
        self.assertEqual(response.status_code, 201, response.content)

        # Serial-first path alias with a group-shaped single-entry body and
        # the old hint carried inside the entry.
        response = self.client.post(
            "/calibration/api/serial/SN-ALT/calibrations/",
            data=__import__("json").dumps({
                "comment": "group shape",
                "devices": [{"serial": "SN-ALT", "device": 7, "value": 555,
                             "station": "east"}],
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["station"], body["device"], body["value"], body["revision"]),
                         ("east", 7, 555, 2))

        # devices/by-serial alias and flat body.
        response = self.post_json(
            "/calibration/api/devices/by-serial/SN-ALT/calibrations/",
            {"value": 556, "comment": "alias path"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["revision"], 3)

        # GET alias path returns the merged view.
        response = self.client.get("/calibration/api/serial/SN-ALT/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["serial"], "SN-ALT")
        self.assertEqual(response.json()["history_count"], 3)  # backfill + 2 writes

        # Nested station-device bind alias on a fresh slot.
        self.seed("west", [(9, 9)])
        response = self.post_json(
            "/calibration/api/stations/west/devices/9/serial/",
            {"serial": "SN-NESTED", "label": "nested bind"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual((response.json()["station"], response.json()["device"]), ("west", 9))
        self.assertEqual(Device.objects.using("west").get(station="west", number=9).serial,
                         "SN-NESTED")

    def test_serial_entry_inside_station_group_body_routes_by_serial(self):
        self.seed("east", [(7, 1)])
        self.register("SN-GRP", "east", 7)
        # Classic station endpoint shape, but the single device entry carries
        # the serial; the URL station/number is only the hint.
        response = self.post_json(
            "/calibration/api/stations/east/calibrations/",
            {"comment": "group serial entry",
             "devices": [{"serial": "SN-GRP", "device": 7, "value": 888}]},
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["station"], body["device"], body["value"], body["revision"]),
                         ("east", 7, 888, 2))
        history = instruments.instrument_history("SN-GRP")
        self.assertEqual([(e["revision"], e["value"], e["comment"]) for e in history[-1:]],
                         [(2, 888, "group serial entry")])


class TransferConcurrencyTests(TransactionTestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        for alias, station in (("east", "east"), ("west", "west")):
            StationRevision.objects.using(alias).filter(station=station).delete()
            InstrumentEvent.objects.using(alias).all().delete()
            Device.objects.using(alias).filter(station=station).delete()
        InstrumentMove.objects.using("default").all().delete()
        Instrument.objects.using("default").all().delete()
        service.import_initial("east", [(7, 1000)])
        service.import_initial("west", [(7, 9000), (1, 1)])
        instruments.register_instrument("SN-A", "east", 7)
        instruments.register_instrument("SN-B", "west", 7)

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        # Worker threads keep thread-local PostgreSQL sessions; close them so
        # the test runner can drop the test databases on teardown.
        from django.db import connections

        connections.close_all()
        super().tearDown()

    def test_writers_succeed_through_transfer_and_reload(self):
        stop = threading.Event()
        confirmed = {"SN-A": [], "SN-B": []}
        errors = []
        lock = threading.Lock()

        def write_a():
            i = 0
            try:
                while not stop.is_set():
                    i += 1
                    try:
                        hint = {"station": "east", "device": 7} if i % 3 == 0 else None
                        result = instruments.commit_instrument(
                            "SN-A", 2000 + i, f"A concurrency {i}", hint=hint
                        )
                        with lock:
                            confirmed["SN-A"].append(result.as_dict())
                    except Exception as exc:  # noqa: BLE001
                        with lock:
                            errors.append(("A", type(exc).__name__, str(exc)))
                        return
            finally:
                from django.db import connections as _connections

                _connections.close_all()

        def write_b():
            i = 0
            try:
                while not stop.is_set():
                    i += 1
                    try:
                        result = instruments.commit_instrument("SN-B", 9000 + i, f"B concurrency {i}")
                        with lock:
                            confirmed["SN-B"].append(result.as_dict())
                    except Exception as exc:  # noqa: BLE001
                        with lock:
                            errors.append(("B", type(exc).__name__, str(exc)))
                        return
            finally:
                from django.db import connections as _connections

                _connections.close_all()

        def reload_routes():
            try:
                for _ in range(20):
                    if stop.is_set():
                        return
                    try:
                        routing.reload_routes(verify=False)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(("reload", type(exc).__name__, str(exc)))
                    time.sleep(0.01)
            finally:
                from django.db import connections as _connections

                _connections.close_all()

        threads = [
            threading.Thread(target=write_a, daemon=True),
            threading.Thread(target=write_b, daemon=True),
            threading.Thread(target=reload_routes, daemon=True),
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.15)
        transfer_error = None
        try:
            report = instruments.transfer_instrument("SN-A", "west", 8, comment="concurrent move")
            self.assertEqual((report["station"], report["device"]), ("west", 8))
        except Exception as exc:  # noqa: BLE001
            transfer_error = exc
        time.sleep(0.5)
        stop.set()
        for thread in threads:
            thread.join(timeout=30)

        self.assertIsNone(transfer_error, transfer_error)
        self.assertFalse(errors, errors[:5])
        self.assertGreater(len(confirmed["SN-A"]), 5)
        self.assertGreater(len(confirmed["SN-B"]), 5)

        # Every acknowledged submission is present exactly once in the
        # serial history with the exact location/revision/value/comment.
        for serial, responses in confirmed.items():
            history = instruments.instrument_history(serial)
            keys = [
                (e["station"], e["revision"], e["device"], e["value"], e["comment"])
                for e in history
            ]
            for response in responses:
                key = (
                    response["station"], response["revision"], response["device"],
                    response["value"], response["comment"],
                )
                self.assertEqual(keys.count(key), 1, f"response not exactly once: {key}")
            # Revision numbers used by this instrument are unique per station.
            per_station = {}
            for key in keys:
                per_station.setdefault(key[0], []).append(key[1])
            for station, numbers in per_station.items():
                self.assertEqual(len(numbers), len(set(numbers)))

        # The transfer itself landed and A's final slot is west/8.
        view_a = instruments.read_instrument("SN-A")
        self.assertEqual((view_a["station"], view_a["device"]), ("west", 8))
        self.assertEqual(view_a["value"], confirmed["SN-A"][-1]["value"])
        view_b = instruments.read_instrument("SN-B")
        self.assertEqual((view_b["station"], view_b["device"]), ("west", 7))
        self.assertEqual(view_b["value"], confirmed["SN-B"][-1]["value"])
