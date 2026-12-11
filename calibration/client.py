"""HTTP client for the shared calibration service.

The client only speaks the station API (never station-local databases), so
the same instance is used before and after the east -> west handover.  It is
intentionally small and stdlib-only apart from ``urllib``.
"""

import json
import urllib.error
import urllib.request


class ServiceError(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        message = payload.get("message") if isinstance(payload, dict) else None
        super().__init__(message or f"Calibration service returned HTTP {status}")


class RevisionConflict(ServiceError):
    @property
    def conflicts(self):
        return self.payload.get("conflicts", [])


class CalibrationClient:
    def __init__(self, base_url, timeout=30):
        self.base_url = base_url.rstrip("/") + "/"
        self.timeout = timeout

    # -- transport ------------------------------------------------------
    def _request(self, method, path, body=None):
        url = self.base_url + path.lstrip("/")
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
                return response.status, payload
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {"message": raw.decode("utf-8", "replace")}
            if payload.get("error") == "revision_conflict":
                raise RevisionConflict(exc.code, payload) from None
            raise ServiceError(exc.code, payload) from None

    def _get(self, path):
        status, payload = self._request("GET", path)
        if status != 200:
            raise ServiceError(status, payload)
        return payload

    def _post(self, path, body):
        status, payload = self._request("POST", path, body)
        if status not in (200, 201):
            raise ServiceError(status, payload)
        return payload

    # -- station API ----------------------------------------------------
    def status(self):
        return self._get("status/")

    def devices(self, station, numbers=None):
        path = f"api/stations/{station}/devices/"
        if numbers is not None:
            path += "?numbers=" + ",".join(str(number) for number in numbers)
        return self._get(path)

    def commit(self, station, updates, comment=""):
        """Submit one calibration group; returns the new station revision."""
        if isinstance(updates, dict):
            devices = {str(key): value for key, value in updates.items()}
        else:
            devices = [{"device": number, "value": value} for number, value in updates]
        payload = self._post(
            f"api/stations/{station}/calibrations/",
            {"devices": devices, "comment": comment},
        )
        return payload["revision"]

    def revision(self, station, revision):
        return self._get(f"api/stations/{station}/revisions/{revision}/")

    def expected_current(self, station, revision):
        """Snapshot a revision plus each member's current revision.

        The returned body can be passed straight to :meth:`restore`.
        """
        return self._get(f"api/stations/{station}/revisions/{revision}/expected-current/")

    def restore(self, station, snapshot, comment=""):
        """Apply a guarded group restore.

        ``snapshot`` is the body returned by :meth:`expected_current`.  Raises
        :class:`RevisionConflict` when any member changed since the snapshot.
        """
        body = {
            "revision": snapshot["revision"],
            "devices": [
                {
                    "device": device["device"],
                    "expected_revision": device["expected_revision"],
                }
                for device in snapshot["devices"]
            ],
            "comment": comment,
        }
        response = self._post(f"api/stations/{station}/restores/", body)
        return response["revision"]

    # -- administration -------------------------------------------------
    def reload_routes(self):
        return self._post("api/routes/reload/", {})

    def handover(self, station, target):
        return self._post(f"api/handover/start/{station}/", {"target": target})

    def finalize_handover(self, station, target):
        return self._post(f"api/handover/finalize/{station}/", {"target": target})
