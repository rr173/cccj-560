"""Cross-database unit tests for the calibration service.

The tests run against three SQLite databases by default (control + east +
west).  Set ``CALIBRATION_USE_POSTGRES=1`` and the ``CALIBRATION_*_HOST``
variables to run the same suite against PostgreSQL.
"""

import threading

from django.core.management import call_command
from django.db import connections
from django.test import TestCase, TransactionTestCase

from calibration import routing, service
from calibration.models import Device, StationRevision


class CalibrationTestCase(TestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        StationRevision.objects.using("east").all().delete()
        StationRevision.objects.using("west").all().delete()
        Device.objects.using("east").all().delete()
        Device.objects.using("west").all().delete()

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def seed(self, station="east", devices=((1, 10), (2, 20), (3, 30))):
        return service.import_initial(station, devices)


class RevisionNumberingTests(CalibrationTestCase):
    def test_each_station_starts_at_revision_one(self):
        self.assertEqual(self.seed("east"), 1)
        self.assertEqual(service.import_initial("west", [(1, 99)]), 1)
        self.assertEqual(service.read_revision("west", 1).devices[0].value, 99)

    def test_revision_numbers_are_station_local_and_sequential(self):
        self.seed("east")
        self.seed("west", [(1, 99)])
        self.assertEqual(service.commit("east", [(1, 11)]), 2)
        self.assertEqual(service.commit("west", [(1, 98)]), 2)
        self.assertEqual(service.commit("east", [(2, 21)]), 3)

    def test_unknown_station_and_device(self):
        self.seed("east")
        with self.assertRaises(service.UnknownStation):
            service.commit("north", [(1, 1)])
        with self.assertRaises(service.UnknownDevice):
            service.read_group("east", [9])


class GroupAtomicityTests(CalibrationTestCase):
    def test_group_applies_to_all_devices(self):
        self.seed("east")
        number = service.commit("east", [(1, 11), (3, 33)])
        group = service.read_group("east")
        values = {device["device"]: device["value"] for device in group["devices"]}
        self.assertEqual(values, {1: 11, 2: 20, 3: 33})
        # Both touched devices are current at the new revision.
        self.assertEqual(service.read_revision("east", number).devices[0].revision, number)
        revisions = {device["device"]: device["revision"] for device in group["devices"]}
        self.assertEqual(revisions[1], number)
        self.assertEqual(revisions[3], number)
        self.assertEqual(revisions[2], 1)

    def test_current_revision_survives_diverging_ids(self):
        # The station-local number and internal row ids diverge once groups
        # accumulate; current revision lookups must follow the row, not assume
        # they are equal.
        self.seed("east")
        for index in range(30):
            service.commit("east", [(1, index)], comment=f"w{index}")
        group = service.read_group("east")
        self.assertEqual(group["devices"][0]["revision"], 31)
        self.assertEqual(group["devices"][1]["revision"], 1)

    def test_unchanged_write_becomes_current_revision(self):
        self.seed("east")
        before = {device["device"]: device["revision"] for device in service.read_group("east")["devices"]}
        number = service.commit("east", [(1, 10)])  # write back the same value
        after = {device["device"]: device["revision"] for device in service.read_group("east")["devices"]}
        self.assertEqual(after[1], number)
        self.assertNotEqual(before[1], number)
        self.assertEqual(service.read_revision("east", number).devices[0].value, 10)

    def test_failed_submission_writes_nothing(self):
        self.seed("east")
        with self.assertRaises(service.InvalidValue):
            service.commit("east", [(1, "not-a-number")])
        self.assertEqual(service.read_group("east")["revision"], 1)
        self.assertEqual(service.read_group("east")["devices"][0]["value"], 10)


class HistoryReadTests(CalibrationTestCase):
    def test_read_revision_returns_group_value_and_comment(self):
        self.seed("east")
        number = service.commit("east", [(1, 11), (3, 33)], comment="evening check")
        state = service.read_revision("east", number)
        self.assertEqual(state.comment, "evening check")
        self.assertEqual(
            [(device.number, device.value) for device in state.devices], [(1, 11), (3, 33)]
        )
        # The historical revision is unaffected by later writes.
        service.commit("east", [(1, 12)])
        self.assertEqual(service.read_revision("east", number).devices[0].value, 11)

    def test_unknown_revision(self):
        self.seed("east")
        with self.assertRaises(service.UnknownRevision):
            service.read_revision("east", 99)


class RestoreTests(CalibrationTestCase):
    def test_restore_writes_new_revision_and_keeps_old(self):
        self.seed("east")
        snapshot = service.read_expected_current("east", 1)
        service.commit("east", [(1, 55), (2, 66)])
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        # The snapshot was taken before the change, so it is stale now.
        with self.assertRaises(service.RevisionConflict):
            service.restore("east", 1, expected)

        snapshot = service.read_expected_current("east", 1)
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        number = service.restore("east", 1, expected)
        self.assertEqual(number, 3)
        values = {device["device"]: device["value"] for device in service.read_group("east")["devices"]}
        self.assertEqual(values, {1: 10, 2: 20, 3: 30})
        # Original revision still queryable, restore itself is a new group.
        self.assertEqual(service.read_revision("east", 1).devices[0].value, 10)
        self.assertEqual(service.read_revision("east", number).devices[0].value, 10)

    def test_conflict_changes_nothing(self):
        self.seed("east")
        snapshot = service.read_expected_current("east", 1)
        service.commit("east", [(2, 77)])
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        before = service.read_group("east")
        count = StationRevision.objects.using("east").count()
        with self.assertRaises(service.RevisionConflict) as ctx:
            service.restore("east", 1, expected)
        self.assertEqual([c["device"] for c in ctx.exception.conflicts], [2])
        self.assertEqual(service.read_group("east"), before)
        self.assertEqual(StationRevision.objects.using("east").count(), count)

    def test_out_of_group_calibration_does_not_conflict(self):
        self.seed("east")
        snapshot = service.read_expected_current("east", 1)
        # Device 4 is not a member of revision 1 and must not matter.
        service.register_devices("east", [(4, 40)])
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        number = service.restore("east", 1, expected)
        self.assertEqual(number, 3)

    def test_round_trip_value_change_invalidates_snapshot(self):
        self.seed("east", [(1, 10)])
        snapshot = service.read_expected_current("east", 1)
        service.commit("east", [(1, 20)])
        service.commit("east", [(1, 10)])  # back to the original value, new revision
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        with self.assertRaises(service.RevisionConflict):
            service.restore("east", 1, expected)

    def test_malformed_requests(self):
        self.seed("east")
        with self.assertRaises(service.UnknownRevision):
            service.restore("east", 99, {1: 1})
        with self.assertRaises(service.InvalidRestoreRequest):
            service.restore("east", 1, {1: 1})  # missing devices 2 and 3
        with self.assertRaises(service.InvalidRestoreRequest):
            service.restore("east", 1, {1: 1, 2: 1, 3: 1, 4: 1})  # extra device


class HandoverTests(CalibrationTestCase):
    def test_handover_preserves_history_and_continues_numbering(self):
        self.seed("east")
        here = service.commit("east", [(1, 11)])
        snapshot = service.read_expected_current("east", 1)

        from calibration import handover

        report = handover.start_handover("east", "west")
        self.assertTrue(report["safe_to_shutdown"])
        self.assertEqual(routing.route_for("east"), "west")
        # Read the same revision through the service after cut-over.
        self.assertEqual(service.read_revision("east", 1).devices[0].value, 10)
        self.assertEqual(service.read_revision("east", here).devices[0].value, 11)
        # The next submission continues the station-local sequence on west.
        self.assertEqual(service.commit("east", [(2, 21)]), here + 1)
        # The snapshot taken before the handover still works afterwards.
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        # Device 1 and 3 are still at their snapshot revisions; device 2 moved.
        with self.assertRaises(service.RevisionConflict):
            service.restore("east", 1, expected)

    def test_revision_numbers_survive_handover_when_databases_collide(self):
        # Both stations have revision 1 with different content; east moves to
        # the west database where its reversion PKs collide with west's.
        self.seed("east", [(1, 10)])
        self.seed("west", [(1, 99)])
        service.commit("west", [(1, 98)])  # west revision 2
        from calibration import handover

        handover.start_handover("east", "west")
        self.assertEqual(service.read_revision("east", 1).devices[0].value, 10)
        self.assertEqual(service.read_revision("west", 1).devices[0].value, 99)
        self.assertEqual(service.read_revision("west", 2).devices[0].value, 98)
        self.assertEqual(service.commit("east", [(1, 12)]), 2)

    def test_handover_keeps_route_after_restart(self):
        self.seed("east")
        from calibration import handover

        handover.start_handover("east", "west")
        # Simulate a service restart: cache and overrides are gone.
        routing.invalidate_cache()
        routing.clear_overrides()
        self.assertEqual(routing.route_for("east"), "west")
        self.assertEqual(service.read_revision("east", 1).devices[0].value, 10)

    def test_reload_routes_reports_readiness(self):
        self.seed("east")
        report = routing.reload_routes(verify=True)
        self.assertTrue(report["ready"], report)
        self.assertEqual(report["routes"]["east"], "east")


class CommandTests(CalibrationTestCase):
    def test_import_command(self):
        call_command("calibration_import", "east", "1=10", "2=20", stdout=open("/dev/null", "w"))
        group = service.read_group("east")
        self.assertEqual([device["value"] for device in group["devices"]], [10, 20])


class ConcurrencyTests(TransactionTestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        service.import_initial("east", [(1, 0), (2, 0)], comment="seed")

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def test_concurrent_commits_do_not_lose_numbers(self):
        numbers = []
        errors = []

        def worker(offset):
            try:
                for i in range(5):
                    numbers.append(service.commit("east", [(1, offset + i)]))
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(exc)
            finally:
                # Thread-local PostgreSQL sessions would block test-DB teardown.
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(100 * n,)) for n in range(1, 4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        self.assertEqual(sorted(numbers), list(range(2, 17)))

    def test_concurrent_restores_have_exactly_one_winner(self):
        snapshot = service.read_expected_current("east", 1)
        expected = {device["device"]: device["expected_revision"] for device in snapshot["devices"]}
        results = []

        def restore_worker():
            try:
                results.append(("restore", service.restore("east", 1, expected)))
            except service.RevisionConflict:
                results.append(("conflict", None))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=restore_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        outcomes = [outcome for outcome, _ in results]
        self.assertEqual(outcomes.count("restore"), 1)
        self.assertEqual(outcomes.count("conflict"), 3)
        # Exactly one new revision was appended by the winners.
        self.assertEqual(service.read_group("east")["revision"], 2)

    def test_two_stations_commit_concurrently_without_cross_capture(self):
        # A process-wide signal must not let one station's thread capture the
        # other station's revision; that would mislabel the stored revision.
        service.import_initial("west", [(1, 0)], comment="west seed")
        mismatches = []
        errors = []

        def worker(station, device, start):
            try:
                for index in range(10):
                    value = start + index
                    revision = service.commit(station, [(device, value)])
                    state = service.read_revision(station, revision)
                    if [d.value for d in state.devices] != [value]:
                        mismatches.append((station, revision, [d.value for d in state.devices], value))
            except Exception as exc:  # pragma: no cover - diagnostic
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=worker, args=("east", 1, 100)),
            threading.Thread(target=worker, args=("west", 1, 900)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors, errors)
        self.assertFalse(mismatches, mismatches)
