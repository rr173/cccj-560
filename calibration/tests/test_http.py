"""HTTP-layer tests, driven through the Django test client."""

import json

from django.test import Client, TestCase

from calibration import routing, service
from calibration.models import Device, StationRevision


class HttpBase(TestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        StationRevision.objects.using("east").all().delete()
        StationRevision.objects.using("west").all().delete()
        Device.objects.using("east").all().delete()
        Device.objects.using("west").all().delete()
        self.client = Client()

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type="application/json")

    def test_full_http_flow(self):
        response = self.post(
            "/calibration/api/stations/east/calibrations/",
            {"devices": {"1": 10, "2": 20}, "comment": "initial"},
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {"station": "east", "revision": 1})

        response = self.client.get("/calibration/api/stations/east/devices/")
        self.assertEqual(
            response.json()["devices"],
            [
                {"device": 1, "value": 10, "revision": 1},
                {"device": 2, "value": 20, "revision": 1},
            ],
        )

        response = self.client.get("/calibration/api/stations/east/revisions/1/")
        self.assertEqual(response.json()["comment"], "initial")

        response = self.client.get(
            "/calibration/api/stations/east/revisions/1/expected-current/"
        )
        snapshot = response.json()
        self.assertEqual(
            [device["expected_revision"] for device in snapshot["devices"]], [1, 1]
        )

        response = self.post(
            "/calibration/api/stations/east/restores/",
            {
                "revision": 1,
                "devices": [
                    {"device": device["device"], "expected_revision": device["expected_revision"]}
                    for device in snapshot["devices"]
                ],
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["revision"], 2)

    def test_conflict_returns_409_and_writes_nothing(self):
        service.import_initial("east", [(1, 10)])
        response = self.post(
            "/calibration/api/stations/east/restores/",
            {"revision": 1, "devices": [{"device": 1, "expected_revision": 99}]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "revision_conflict")
        self.assertEqual(service.read_group("east")["devices"][0]["value"], 10)

    def test_error_mapping(self):
        cases = [
            ("/calibration/api/stations/north/devices/", 404, "unknown_station"),
            ("/calibration/api/stations/east/devices/", 200, None),
            ("/calibration/api/stations/east/revisions/99/", 404, "unknown_revision"),
        ]
        for path, status, error in cases:
            response = self.client.get(path)
            self.assertEqual(response.status_code, status, path)
            if error:
                self.assertEqual(response.json()["error"], error)
        response = self.post(
            "/calibration/api/stations/east/calibrations/", {"devices": {9: 1}}
        )
        self.assertEqual(response.status_code, 201)
        response = self.client.get("/calibration/api/stations/east/devices/?numbers=9,99")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "unknown_device")

    def test_routes_reload_endpoint(self):
        service.import_initial("east", [(1, 10)])
        response = self.post("/calibration/api/routes/reload/", {})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ready"])

    def test_status_and_health(self):
        service.import_initial("east", [(1, 10)])
        response = self.client.get("/calibration/status/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["routes"]["east"]["latest_revision"], 1)
        response = self.client.get("/calibration/healthz/")
        self.assertEqual(response.status_code, 200)


class HandoverHttpTests(TestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        for alias in ("east", "west"):
            StationRevision.objects.using(alias).all().delete()
            Device.objects.using(alias).all().delete()
        self.client = Client()

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def test_handover_endpoint_reports_safe_to_shutdown(self):
        service.import_initial("east", [(1, 10)])
        service.import_initial("west", [(1, 99)])
        response = self.client.post(
            "/calibration/api/handover/start/east/",
            data=json.dumps({"target": "west"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["safe_to_shutdown"])
        self.assertIn("shut down", body["instruction"])
        self.assertEqual(routing.route_for("east"), "west")
        self.assertEqual(service.read_revision("east", 1).devices[0].value, 10)

        response = self.client.post(
            "/calibration/api/handover/finalize/east/",
            data=json.dumps({"target": "west"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["verified"])
