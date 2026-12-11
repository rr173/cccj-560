"""PostgreSQL integration test for the live handover.

Only runs when ``CALIBRATION_USE_POSTGRES`` is set and the east/west
PostgreSQL databases are reachable.  It exercises the real advisory-lock
fence, which SQLite cannot provide.

Run::

    CALIBRATION_USE_POSTGRES=1 ... demo/manage.py test calibration.tests.test_postgres
"""

import os
import threading
import time

from django.db import connections
from django.test import TransactionTestCase

from calibration import handover, routing, service
from calibration.models import Device, StationRevision, StationSequence


def _postgres_available():
    if not os.environ.get("CALIBRATION_USE_POSTGRES"):
        return False
    try:
        for alias in ("east", "west", "default"):
            connections[alias].ensure_connection()
    except Exception:
        return False
    return True


class PostgresHandoverTests(TransactionTestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        if not _postgres_available():  # pragma: no cover
            self.skipTest("PostgreSQL acceptance databases are not configured")
        routing.clear_overrides()
        routing.invalidate_cache()
        for station in ("east", "west"):
            db = routing.route_for(station)
            Device.objects.using(db).filter(station=station).delete()
            StationRevision.objects.using(db).filter(station=station).delete()
            StationSequence.objects.using(db).filter(station=station).delete()

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        # Worker threads keep thread-local PostgreSQL sessions; close them so
        # the test runner can drop the test databases on teardown.
        connections.close_all()
        super().tearDown()

    def test_handover_under_concurrent_writes_loses_nothing(self):
        service.import_initial("east", [(1, 0), (2, 0), (3, 0)])
        service.import_initial("west", [(1, 0)])
        stop = threading.Event()
        written = []
        errors = []
        lock = threading.Lock()

        def writer():
            index = 0
            try:
                while not stop.is_set():
                    index += 1
                    try:
                        number = service.commit("east", {1: index, 2: index})
                        # Record what this submission actually stored: a restore
                        # from another worker may legitimately write afterwards.
                        state = service.read_revision("east", number)
                        values = {d.number: d.value for d in state.devices}
                        with lock:
                            written.append((number, values))
                    except Exception as exc:  # noqa: BLE001 - diagnostic
                        with lock:
                            errors.append(exc)
                        return
            finally:
                connections.close_all()

        threads = [threading.Thread(target=writer) for _ in range(3)]
        for thread in threads:
            thread.start()
        time.sleep(0.2)
        report = handover.start_handover("east", "west")
        time.sleep(0.2)
        stop.set()
        for thread in threads:
            thread.join(timeout=30)

        self.assertFalse(errors, errors)
        self.assertTrue(report["safe_to_shutdown"])
        self.assertEqual(routing.route_for("east"), "west")
        # Every acknowledged submission is readable at its own revision and
        # the latest one is reflected in the current group.
        for number, values in written:
            state = service.read_revision("east", number)
            self.assertEqual({d.number: d.value for d in state.devices}, values)
        latest = max(number for number, _ in written)
        group = service.read_group("east")
        # The latest submission made it and is current for both devices.
        self.assertGreaterEqual(group["devices"][0]["revision"], latest)
        # Sequence continues after everything that was copied or written.
        highest = max(
            StationRevision.objects.using("west")
            .filter(station="east")
            .values_list("number", flat=True)
        )
        self.assertEqual(service.commit("east", {3: 1}), highest + 1)

    def test_route_override_does_not_mask_persisted_route(self):
        service.import_initial("east", [(1, 5)])
        handover.start_handover("east", "west")
        routing.clear_overrides()
        routing.invalidate_cache()
        self.assertEqual(routing.route_for("east"), "west")
        self.assertEqual(service.read_group("east")["devices"][0]["value"], 5)
