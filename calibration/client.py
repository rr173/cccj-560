"""HTTP client for the shared calibration service.

The client only speaks the station API (never station-local databases), so
the same instance is used before and after the east -> west handover.  It is
intentionally small and stdlib-only apart from ``urllib``.
"""

import io
import json
import mimetypes
import os
import urllib.error
import urllib.request
import uuid
from http.client import HTTPConnection, HTTPSConnection
from urllib.parse import quote, urlparse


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

    # -- physical instruments (factory serial) ---------------------------
    def register_instrument(self, serial, station, device, label="", value=None):
        """Bind a factory serial to an existing ``(station, device)`` slot.

        Existing history of the slot is attributed to the serial.  ``value``
        is only used when the slot does not exist yet.  Returns the instrument
        view (current position, value and full history).
        """
        body = {"serial": serial, "station": station, "device": device}
        if label:
            body["label"] = label
        if value is not None:
            body["value"] = value
        return self._post("api/instruments/register/", body)

    def transfer_instrument(self, serial, station, device, comment=""):
        """Move a registered instrument to a free ``(station, device)`` slot."""
        body = {"station": station, "device": device}
        if comment:
            body["comment"] = comment
        return self._post(
            f"api/instruments/{quote(str(serial), safe='')}/transfer/", body
        )

    def instruments(self):
        """List all registered instruments with their current calibration."""
        return self._get("api/instruments/")

    def instrument(self, serial):
        """Current position/value plus the complete serial history."""
        return self._get(f"api/instruments/{quote(str(serial), safe='')}/")

    def instrument_history(self, serial):
        """Return only the ordered calibration history of a serial."""
        return self._get(
            f"api/instruments/{quote(str(serial), safe='')}/history/"
        )["history"]

    def commit_instrument(self, serial, value, comment="", station=None, device=None):
        """Submit one calibration by factory serial.

        ``station``/``device`` are the optional last-known location hint
        (from a previous response).  The serial is authoritative; the returned
        payload reports the station and station-local revision actually used,
        for example::

            {"serial": "SN-7", "station": "west", "device": 8,
             "revision": 42, "value": 1234, "hint_matched": False, ...}

        The returned dict is also a mapping, so callers can read
        ``response["revision"]`` directly.
        """
        body = {"value": value, "comment": comment or ""}
        if station is not None:
            body["station"] = station
        if device is not None:
            body["device"] = device
        return self._post(
            f"api/instruments/{quote(str(serial), safe='')}/calibrations/", body
        )

    # Vocabulary aliases for callers that name the operation differently.
    def commit_by_serial(self, serial, value, comment="", station=None, device=None):
        return self.commit_instrument(serial, value, comment, station=station, device=device)

    def commit_serial(self, serial, value, comment="", station=None, device=None):
        return self.commit_instrument(serial, value, comment, station=station, device=device)

    def submit_instrument(self, serial, value, comment="", station=None, device=None):
        return self.commit_instrument(serial, value, comment, station=station, device=device)

    def get_instrument(self, serial):
        return self.instrument(serial)

    def register_device_serial(self, serial, station, device, label="", value=None):
        return self.register_instrument(serial, station, device, label=label, value=value)

    def move_instrument(self, serial, station, device, comment=""):
        return self.transfer_instrument(serial, station, device, comment=comment)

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

    # -- patrol inspection ----------------------------------------------
    def verify_inspection(
        self,
        station,
        cutoff_revision,
        tolerance,
        manifest,
        package,
        package_name="inspection.zip",
        timeout=None,
    ):
        """Submit a patrol inspection ZIP with its collection manifest.

        ``manifest`` is a JSON-serialisable manifest object (or a JSON string).
        ``package`` is a ZIP file path, a binary file object opened for
        reading, or raw ZIP bytes.  The multipart body is streamed from disk
        when a path is given, so a ~100 MiB package is not copied into the
        client process memory.

        Returns the verification report dict.  File-level problems are reported
        inside the payload with HTTP 200; whole-package rejection raises
        :class:`ServiceError` with the error payload.
        """
        if isinstance(manifest, str):
            manifest_text = manifest
        else:
            manifest_text = json.dumps(manifest)

        if isinstance(package, (str, os.PathLike)):
            package_path = os.fspath(package)
            package_size = os.path.getsize(package_path)
            package_handle = open(package_path, "rb")
            close_handle = True
        elif isinstance(package, (bytes, bytearray)):
            package_bytes = bytes(package)
            package_size = len(package_bytes)
            package_handle = io.BytesIO(package_bytes)
            close_handle = False
        else:
            package_handle = package
            package_handle.seek(0, os.SEEK_END)
            package_size = package_handle.tell()
            package_handle.seek(0)
            close_handle = False

        boundary = "calibration-inspection-" + uuid.uuid4().hex
        # Inspection packages can expand to ~100 MiB; the station API's
        # default 30s timeout is for small JSON calls, so give the inspection
        # transport a generous floor unless the caller overrides it.
        if timeout is None:
            timeout = max(self.timeout, 600)
        try:
            connection, prefix = self._open_connection(timeout)
            try:
                body_length = self._multipart_length(
                    boundary,
                    [
                        ("revision", str(cutoff_revision)),
                        ("tolerance", str(tolerance)),
                        ("manifest", manifest_text),
                    ],
                    package_name,
                    package_size,
                )
                path = prefix + f"api/stations/{station}/inspections/verify/"
                headers = {
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(body_length),
                    "Accept": "application/json",
                }
                connection.request("POST", path, headers=headers)
                self._send_multipart(
                    connection,
                    boundary,
                    [
                        ("revision", str(cutoff_revision)),
                        ("tolerance", str(tolerance)),
                        ("manifest", manifest_text),
                    ],
                    package_name,
                    package_handle,
                )
                response = connection.getresponse()
                raw = response.read()
                status = response.status
            finally:
                connection.close()
        finally:
            if close_handle:
                package_handle.close()

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {"message": raw.decode("utf-8", "replace")}
        if status != 200:
            raise ServiceError(status, payload)
        return payload

    def _open_connection(self, timeout):
        parsed = urlparse(self.base_url)
        prefix = parsed.path.rstrip("/") + "/"
        if parsed.scheme == "https":
            connection = HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
        else:
            connection = HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
        return connection, prefix

    @staticmethod
    def _multipart_length(boundary, fields, package_name, package_size):
        length = 0
        for name, value in fields:
            length += len(f"--{boundary}\r\n".encode())
            length += len(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
            length += len(value.encode("utf-8")) + 2  # value + CRLF
        length += len(f"--{boundary}\r\n".encode())
        length += len(
            f'Content-Disposition: form-data; name="package"; '
            f'filename="{package_name}"\r\n'.encode()
        )
        length += len(
            f"Content-Type: {mimetypes.guess_type(package_name)[0] or 'application/zip'}\r\n\r\n".encode()
        )
        length += package_size + 2
        length += len(f"--{boundary}--\r\n".encode())
        return length

    @staticmethod
    def _send_multipart(connection, boundary, fields, package_name, package_handle):
        for name, value in fields:
            connection.send(f"--{boundary}\r\n".encode())
            connection.send(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
            connection.send(value.encode("utf-8"))
            connection.send(b"\r\n")
        connection.send(f"--{boundary}\r\n".encode())
        connection.send(
            f'Content-Disposition: form-data; name="package"; '
            f'filename="{package_name}"\r\n'.encode()
        )
        content_type = mimetypes.guess_type(package_name)[0] or "application/zip"
        connection.send(f"Content-Type: {content_type}\r\n\r\n".encode())
        while True:
            chunk = package_handle.read(1 << 20)
            if not chunk:
                break
            connection.send(chunk)
        connection.send(b"\r\n")
        connection.send(f"--{boundary}--\r\n".encode())

    # -- administration -------------------------------------------------
    def reload_routes(self):
        return self._post("api/routes/reload/", {})

    def handover(self, station, target):
        return self._post(f"api/handover/start/{station}/", {"target": target})

    def finalize_handover(self, station, target):
        return self._post(f"api/handover/finalize/{station}/", {"target": target})

    # -- review (re-check) workflow -------------------------------------
    def enable_review(self, station, start_after=0, database=None):
        """Enable review for a station, starting after ``start_after`` (0 = all)."""
        body = {"station": station, "start_after": start_after}
        if database is not None:
            body["database"] = database
        return self._post("api/reviews/enable/", body)

    def pending_reviews(self, station=None):
        """List pending review work for one station or both stations."""
        path = "api/reviews/pending/"
        if station is not None:
            path += f"{station}/"
        return self._get(path)

    def review_item(self, station, revision):
        """Fetch one review item, including a closed verdict if present."""
        return self._get(f"api/reviews/{station}/{revision}/")

    def claim_review(self, station, revision):
        """Claim one pending item; returns the payload including ``token``."""
        return self._post(f"api/reviews/{station}/{revision}/claim/", {})

    def close_review(self, station, revision, token, verdict, remark=""):
        """Submit ``approved``/``returned`` with a claim token.

        Re-sending the same token with the same verdict and remark replays the
        original conclusion (the response carries ``replayed: true``).
        """
        return self._post(
            f"api/reviews/{station}/{revision}/close/",
            {"token": token, "verdict": verdict, "remark": remark},
        )

    def review_status(self):
        return self._get("api/reviews/status/")

    def reload_review_routes(self):
        return self._post("api/reviews/routes/reload/", {})

    def review_handover(self, station, target):
        """Move one station's review work to another review database."""
        return self._post(
            f"api/reviews/handover/start/{station}/", {"target": target}
        )

    def finalize_review_handover(self, station, target):
        return self._post(
            f"api/reviews/handover/finalize/{station}/", {"target": target}
        )
