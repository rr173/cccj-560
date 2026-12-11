"""HTTP entry point shared by both stations.

The wire contract is deliberately transport-simple (JSON over HTTP) so the
same client works against the east service instance before the handover and
against the west instance afterwards, with no change to station names,
device numbers or revision numbers.

Routes (all under the mount point, default ``/calibration/``):

``GET  stations/<station>/devices/``
    Current value and current revision for every device at the station.

``GET  stations/<station>/devices/?numbers=1,2``
    The same, restricted to the listed devices.

``POST stations/<station>/calibrations/``
    Body ``{"devices": {"1": 10, "2": 20}, "comment": "..."}`` or
    ``{"devices": [{"device": 1, "value": 10}], "comment": "..."}``.
    Returns ``{"station", "revision"}``.

``GET  stations/<station>/revisions/<number>/``
    Historical group: devices, values then, original comment.

``GET  stations/<station>/revisions/<number>/expected-current/``
    The historical group plus each member's current revision; the body is
    accepted verbatim as a restore request.

``POST stations/<station>/restores/``
    Body ``{"revision": 3, "devices": [{"device": 1, "expected_revision": 5}],
    "comment": "..."}``.  Conflict returns HTTP 409 and changes nothing.

``POST stations/<station>/inspections/`` (also ``.../inspections/verify/``)
    Patrol inspection verification.  ``multipart/form-data`` fields
    ``revision`` (existing station-local cutoff), ``tolerance`` (non-negative
    integer), ``manifest`` (JSON collection list) and ``package`` (the ZIP of
    ``.cal`` collector files).  Per-file and per-device evidence results are
    returned with HTTP 200; a malformed/unreadable archive, duplicate members
    or files outside the manifest reject the whole package with HTTP 400.

``GET  status/`` / ``POST routes/reload/`` / ``POST handover/...``
    Administrative endpoints used during the east -> west handover.

Review (re-check) workflow (all JSON):

``POST reviews/enable/``             body ``{"station", "start_after", "database"?}``
``GET  reviews/pending/``            pending work across both stations
``GET  reviews/pending/<station>/``  one station's pending work
``POST reviews/<station>/<number>/claim/``  claim one item, returns its token
``POST reviews/<station>/<number>/close/``  body ``{"token", "verdict", "remark"}``
``GET  reviews/<station>/<number>/`` item detail, including a closed verdict
``GET  reviews/status/``             review operational summary
``POST reviews/routes/reload/``      reload review routing from durable storage
``POST reviews/handover/start/<station>/``    body ``{"target"}``
``POST reviews/handover/finalize/<station>/`` body ``{"target"}``
"""

import base64
import io
import json
import os
import tempfile

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from calibration import inspection
from calibration import instruments
from calibration import review
from calibration import review_handover
from calibration import review_routing
from calibration import service
from calibration import routing


class ApiError(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload


def _json_error(status, error, message, **extra):
    payload = {"error": error, "message": message}
    payload.update(extra)
    return ApiError(status, payload)


def _decode(request):
    if not request.body:
        return {}
    try:
        body = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _json_error(400, "invalid_json", str(exc)) from None
    if not isinstance(body, dict):
        raise _json_error(400, "invalid_json", "Request body must be a JSON object")
    return body


def _parse_device_updates(body):
    raw = body.get("devices")
    if raw is None:
        raise _json_error(400, "invalid_request", "'devices' is required")
    if isinstance(raw, dict):
        return list(raw.items())
    if isinstance(raw, list):
        updates = []
        for item in raw:
            if isinstance(item, dict) and "device" in item and "value" in item:
                updates.append((item["device"], item["value"]))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                updates.append((item[0], item[1]))
            else:
                raise _json_error(
                    400, "invalid_request", "Each device entry needs 'device' and 'value'"
                )
        return updates
    raise _json_error(400, "invalid_request", "'devices' must be an object or list")


def _parse_expected(body):
    raw = body.get("devices")
    if raw is None:
        raise _json_error(400, "invalid_request", "'devices' is required")
    expected = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and "device" in item:
                expected[int(item["device"])] = item.get("expected_revision")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                expected[int(item[0])] = item[1]
            else:
                raise _json_error(400, "invalid_request", "Malformed expected device entry")
    elif isinstance(raw, dict):
        expected = {int(number): value for number, value in raw.items()}
    else:
        raise _json_error(400, "invalid_request", "'devices' must be an object or list")
    return expected


def _call(func, *args, **kwargs):
    """Translate expected service exceptions into HTTP errors."""
    try:
        return func(*args, **kwargs)
    except service.RevisionConflict as exc:
        raise ApiError(409, exc.as_dict()) from None
    except instruments.UnknownInstrument as exc:
        raise _json_error(404, "unknown_instrument", str(exc)) from None
    except instruments.DestinationOccupied as exc:
        raise _json_error(409, "destination_occupied", str(exc)) from None
    except (
        instruments.InstrumentAlreadyRegistered,
        instruments.InstrumentSlotOccupied,
    ) as exc:
        raise _json_error(409, "instrument_conflict", str(exc)) from None
    except instruments.InvalidInstrumentRequest as exc:
        raise _json_error(400, "invalid_request", str(exc)) from None
    except service.UnknownStation as exc:
        raise _json_error(404, "unknown_station", str(exc)) from None
    except service.UnknownDevice as exc:
        raise _json_error(404, "unknown_device", str(exc)) from None
    except service.UnknownRevision as exc:
        raise _json_error(404, "unknown_revision", str(exc)) from None
    except (service.InvalidRestoreRequest, service.InvalidValue) as exc:
        raise _json_error(400, "invalid_request", str(exc)) from None


def _call_review(func, *args, **kwargs):
    """Translate review workflow exceptions into HTTP errors."""
    try:
        return func(*args, **kwargs)
    except review.ReviewConflict as exc:
        raise _json_error(409, "review_conflict", str(exc)) from None
    except review.InvalidReviewToken as exc:
        raise _json_error(403, "invalid_token", str(exc)) from None
    except review.UnknownReviewItem as exc:
        raise _json_error(404, "unknown_review_item", str(exc)) from None
    except review.ReviewNotEnabled as exc:
        raise _json_error(404, "review_not_enabled", str(exc)) from None
    except (review.ReviewAlreadyEnabled, review.InvalidReviewRequest) as exc:
        raise _json_error(400, "invalid_request", str(exc)) from None


# ---------------------------------------------------------------------------
# Physical-instrument (factory serial) API
# ---------------------------------------------------------------------------

_SERIAL_KEYS = ("serial", "factory_serial", "factoryNumber", "sn", "serial_number")
_STATION_KEYS = (
    "target_station",
    "to_station",
    "destination_station",
    "dest_station",
    "station_name",
    "station",
)
_NUMBER_KEYS = (
    "target_device",
    "target_number",
    "to_number",
    "destination_device",
    "destination_number",
    "dest_device",
    "dest_number",
    "device_number",
    "station_number",
    "device",
    "number",
)
_COMMENT_KEYS = ("comment", "remark", "note", "notes", "memo")


def _first_key(mapping, keys):
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return None


def _serial_body(body):
    return _first_key(body, _SERIAL_KEYS)


def _destination_body(body):
    """Extract ``(target_station, target_number, comment)`` from a body.

    For transfer calls the destination may be spelled with explicit
    ``target_*`` keys or with the plain ``station``/``device`` pair that the
    serial client sends as its new location/hint.
    """
    station = body.get("target_station") or body.get("to_station") or body.get("station")
    number = (
        body.get("target_device")
        or body.get("target_number")
        or body.get("to_number")
        or body.get("device_number")
        or body.get("station_number")
        or body.get("device")
        or body.get("number")
    )
    comment = _first_key(body, _COMMENT_KEYS) or ""
    return station, number, comment


def _register_from_body(body):
    serial = _serial_body(body)
    station = _first_key(body, _STATION_KEYS)
    number = _first_key(body, _NUMBER_KEYS)
    label = body.get("label") or body.get("name") or ""
    initial_value = body.get("initial_value", body.get("value"))
    return instruments.register_instrument(
        serial, station, number, label=label, initial_value=initial_value
    )


def _transfer_from_body(body, serial=None):
    serial = serial or _serial_body(body)
    station, number, comment = _destination_body(body)
    return instruments.transfer_instrument(serial, station, number, comment=comment)


def _hint_from_body(body, url_station=None):
    hint = body.get("hint")
    if isinstance(hint, dict):
        return hint
    hint = {}
    station = body.get("station") or body.get("station_name") or url_station
    number = body.get("device") or body.get("number") or body.get("device_number") or body.get("station_number")
    if station:
        hint["station"] = station
    if number not in (None, ""):
        hint["device"] = number
    return hint or None


def _instrument_calibration_response(serial, body, url_station=None):
    # Accept both the flat serial body and the group-shaped body used by the
    # station API: {"devices": [{"serial": ..., "device": 7, "value": 10}],
    # "comment": "..."}.  A serial submission always carries one instrument.
    entry = body
    devices = body.get("devices")
    if isinstance(devices, list) and devices:
        first = devices[0]
        if isinstance(first, dict):
            entry = dict(first)
            # The top-level comment applies when the entry has none.
            entry.setdefault("comment", body.get("comment", ""))
    serial = serial or _serial_body(entry) or _serial_body(body)
    value = entry.get("value", entry.get("calibration_value", entry.get("measured_value")))
    comment = _first_key(entry, _COMMENT_KEYS)
    if comment is None:
        comment = _first_key(body, _COMMENT_KEYS) or ""
    hint = _hint_from_body(entry, url_station=url_station)
    if hint is None:
        hint = _hint_from_body(body, url_station=url_station)
    submission = _call(instruments.commit_instrument, serial, value, comment, hint)
    return JsonResponse(submission.as_dict(), status=201)


def _dispatch_instruments(request, parts, method):
    # /instruments
    if len(parts) == 1:
        if method in ("GET", "HEAD"):
            return JsonResponse(instruments.list_instruments())
        if method == "POST":
            body = _decode(request)
            return JsonResponse(_call(_register_from_body, body), status=201)
        raise _json_error(405, "method_not_allowed", "Use GET or POST")

    head = parts[1]

    # /instruments/register/  and  /instruments/transfer/
    if head == "register" and len(parts) == 2:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        return JsonResponse(_call(_register_from_body, body), status=201)

    if head == "transfer" and len(parts) == 2:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        return JsonResponse(_call(_transfer_from_body, body))

    serial = head

    # /instruments/<serial>
    if len(parts) == 2:
        if method in ("GET", "HEAD"):
            return JsonResponse(_call(instruments.read_instrument, serial))
        if method == "POST":
            body = _decode(request)
            return _instrument_calibration_response(serial, body)
        raise _json_error(405, "method_not_allowed", "Use GET or POST")

    action = parts[2]

    # /instruments/<serial>/calibrations|commit/
    if action in ("calibrations", "commit", "calibration") and len(parts) == 3:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        return _instrument_calibration_response(serial, body)

    # /instruments/<serial>/transfer/
    if action == "transfer" and len(parts) == 3:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        return JsonResponse(_call(_transfer_from_body, body, serial=serial))

    # /instruments/<serial>/history/
    if action in ("history", "events") and len(parts) == 3:
        if method not in ("GET", "HEAD"):
            raise _json_error(405, "method_not_allowed", "Use GET")
        history = _call(instruments.instrument_history, serial)
        return JsonResponse({"serial": serial, "history": history, "count": len(history)})

    # /instruments/<serial>/current/
    if action in ("current", "state") and len(parts) == 3:
        if method not in ("GET", "HEAD"):
            raise _json_error(405, "method_not_allowed", "Use GET")
        return JsonResponse(_call(instruments.read_instrument, serial))

    raise _json_error(404, "not_found", "Unknown instrument endpoint")


# ---------------------------------------------------------------------------
# Patrol inspection verification
# ---------------------------------------------------------------------------

INSPECTION_REVISION_KEYS = (
    "revision",
    "cutoff_revision",
    "cutoff",
    "revision_number",
    "cutoff_revision_number",
    "cutoffRevision",
)
INSPECTION_TOLERANCE_KEYS = (
    "tolerance",
    "tol",
    "allowed_tolerance",
    "max_abs_error",
    "tolerance_value",
)
INSPECTION_MANIFEST_KEYS = (
    "manifest",
    "manifest_json",
    "collection_manifest",
    "collection_list",
    "checklist",
    "list",
)
INSPECTION_MANIFEST_FILE_KEYS = (
    "manifest",
    "manifest_file",
    "manifest_upload",
    "collection_manifest",
    "collection_list",
)
INSPECTION_PACKAGE_KEYS = (
    "package",
    "inspection_package",
    "archive",
    "zip",
    "zip_file",
    "collection_package",
    "files",
    "file",
    "upload",
    "data",
)
INSPECTION_JSON_PACKAGE_KEYS = (
    "package",
    "archive",
    "zip",
    "zip_base64",
    "package_base64",
    "data",
)


def _first_present(mapping, keys):
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return None


def _scalar_from_manifest(manifest, keys):
    """Pull a scalar (e.g. revision/tolerance) out of an embedded manifest."""
    obj = manifest
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except json.JSONDecodeError:
            return None
    if isinstance(obj, dict):
        return _first_present(obj, keys)
    return None


def _spool_raw_stream(request):
    """Stream a raw ZIP request body to a private temp file (bounded RSS)."""
    temp = tempfile.NamedTemporaryFile(prefix="cal-inspect-upload-", suffix=".zip", delete=False)
    path = temp.name
    try:
        while True:
            chunk = request.read(1 << 20)
            if not chunk:
                break
            temp.write(chunk)
        temp.flush()
        temp.seek(0)
    except Exception:
        temp.close()
        try:
            os.unlink(path)
        except OSError:
            pass
        raise

    def cleanup():
        try:
            temp.close()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    return temp, cleanup


def _read_inspection_submission(request):
    """Extract ``(revision_raw, tolerance_raw, manifest, package, cleanup)``.

    Accepts multipart form uploads (the primary contract), JSON with a
    base64-encoded package, and a raw ZIP body with query/header parameters.
    The returned package is a seekable binary file object.  ``cleanup`` is a
    no-op for request-owned uploads and releases any private spool file.
    """
    content_type = (request.content_type or "").split(";", 1)[0].strip().lower()

    if content_type == "multipart/form-data":
        post = request.POST
        files = request.FILES
        revision_raw = _first_present(post, INSPECTION_REVISION_KEYS)
        tolerance_raw = _first_present(post, INSPECTION_TOLERANCE_KEYS)

        manifest_raw = _first_present(post, INSPECTION_MANIFEST_KEYS)
        manifest_file = _first_present(files, INSPECTION_MANIFEST_FILE_KEYS)
        if manifest_raw is None and manifest_file is not None:
            manifest_raw = manifest_file.read().decode("utf-8")

        package = _first_present(files, INSPECTION_PACKAGE_KEYS)
        if package is None:
            # Fall back to the only uploaded file that is not the manifest.
            for uploaded in files.values():
                if manifest_file is not None and uploaded is manifest_file:
                    continue
                if getattr(uploaded, "name", "").lower().endswith(".json"):
                    continue
                package = uploaded
                break
        if package is not None:
            package.seek(0)
        return revision_raw, tolerance_raw, manifest_raw, package, lambda: None

    if content_type == "application/json":
        body = _decode(request)
        revision_raw = _first_present(body, INSPECTION_REVISION_KEYS)
        tolerance_raw = _first_present(body, INSPECTION_TOLERANCE_KEYS)
        manifest = body.get("manifest")
        if manifest is None:
            manifest = _first_present(body, INSPECTION_MANIFEST_KEYS)
        package_raw = _first_present(body, INSPECTION_JSON_PACKAGE_KEYS)
        if package_raw is None:
            raise _json_error(
                400,
                "invalid_request",
                "JSON inspection request needs a base64 'package' field",
            )
        if isinstance(package_raw, dict):
            package_raw = package_raw.get("content_base64") or package_raw.get("base64")
        try:
            package_bytes = base64.b64decode(package_raw, validate=False)
        except (ValueError, TypeError):
            raise _json_error(
                400, "invalid_request", "'package' must be base64-encoded ZIP bytes"
            ) from None
        return revision_raw, tolerance_raw, manifest, io.BytesIO(package_bytes), lambda: None

    # Raw body (application/zip, application/octet-stream, ...): parameters ride
    # on the query string or headers; the manifest is a JSON string.
    revision_raw = _first_present(request.GET, INSPECTION_REVISION_KEYS)
    if revision_raw is None:
        revision_raw = request.META.get("HTTP_X_CUTOFF_REVISION")
    tolerance_raw = _first_present(request.GET, INSPECTION_TOLERANCE_KEYS)
    if tolerance_raw is None:
        tolerance_raw = request.META.get("HTTP_X_TOLERANCE")
    manifest = _first_present(request.GET, INSPECTION_MANIFEST_KEYS)
    if manifest is None:
        manifest = request.META.get("HTTP_X_MANIFEST")
    package, cleanup = _spool_raw_stream(request)
    return revision_raw, tolerance_raw, manifest, package, cleanup


def _run_inspection(request, station):
    """Parse the submission and run the inspection service."""
    try:
        (
            revision_raw,
            tolerance_raw,
            manifest,
            package,
            cleanup,
        ) = _read_inspection_submission(request)
    except Exception as exc:
        from django.http.multipartparser import MultiPartParserError

        if isinstance(exc, MultiPartParserError):
            raise _json_error(
                400, "invalid_request", f"Malformed upload submission: {exc}"
            ) from None
        raise
    try:
        if revision_raw is None:
            revision_raw = _scalar_from_manifest(manifest, INSPECTION_REVISION_KEYS)
        if tolerance_raw is None:
            tolerance_raw = _scalar_from_manifest(manifest, INSPECTION_TOLERANCE_KEYS)
        if revision_raw is None:
            raise _json_error(400, "invalid_request", "'revision' (cutoff) is required")
        if tolerance_raw is None:
            raise _json_error(400, "invalid_request", "'tolerance' is required")
        try:
            cutoff = inspection.parse_integer(revision_raw, name="revision", minimum=1)
            tolerance = inspection.parse_integer(
                tolerance_raw, name="tolerance", non_negative=True
            )
        except inspection.InvalidInspectionRequest as exc:
            raise _json_error(400, "invalid_request", str(exc)) from None
        if package is None:
            raise _json_error(
                400, "invalid_request", "A ZIP package file is required (field 'package')"
            )
        try:
            return inspection.verify_inspection(
                station, cutoff, tolerance, manifest, package
            )
        except inspection.InspectionRejected as exc:
            raise ApiError(exc.status, exc.as_dict()) from None
        except inspection.InvalidInspectionRequest as exc:
            raise _json_error(400, "invalid_request", str(exc)) from None
        except service.UnknownStation as exc:
            raise _json_error(404, "unknown_station", str(exc)) from None
        except service.UnknownRevision as exc:
            raise _json_error(404, "unknown_revision", str(exc)) from None
    finally:
        cleanup()


@csrf_exempt
def dispatch(request, path):
    """Dispatch a calibration API request.

    ``path`` is the part of the URL after the API mount point, for example
    ``stations/east/calibrations/``.  The trailing slash is optional.
    """
    parts = [part for part in path.strip("/").split("/") if part]
    method = request.method.upper()
    try:
        return _dispatch(request, parts, method)
    except ApiError as exc:
        return JsonResponse(exc.payload, status=exc.status)
    except Exception as exc:  # pragma: no cover - operational failures
        from calibration.handover import HandoverError

        if isinstance(exc, HandoverError):
            return JsonResponse(
                {"error": "handover_failed", "message": str(exc)}, status=409
            )
        raise


def _dispatch(request, parts, method):
    if not parts:
        raise _json_error(404, "not_found", "Use /status/ for service status")
    head = parts[0]
    if head == "status" and len(parts) == 1:
        if method not in ("GET", "HEAD"):
            raise _json_error(405, "method_not_allowed", "Use GET")
        return JsonResponse(service.status())

    if head == "routes" and parts[1:] == ["reload"]:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        report = routing.reload_routes()
        report["ready"] = routing.readiness()["ready"]
        return JsonResponse(report, status=200 if report["ready"] else 503)

    if head == "handover" and len(parts) >= 2 and parts[1] in ("start", "finalize"):
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        from calibration.handover import HandoverError, finalize_handover, start_handover

        body = _decode(request)
        station = parts[2] if len(parts) > 2 else body.get("station")
        try:
            if parts[1] == "start":
                payload = start_handover(station, body.get("target"), body.get("devices"))
            else:
                payload = finalize_handover(station, body.get("target"))
        except HandoverError as exc:
            raise _json_error(409, "handover_failed", str(exc)) from None
        return JsonResponse(payload)

    # ------------------------------------------------------------------
    # Review (re-check) workflow and its own database handover.
    # ------------------------------------------------------------------
    if head == "reviews":
        return _dispatch_reviews(request, parts, method)

    if head in ("instruments", "instrument"):
        return _dispatch_instruments(request, ["instruments"] + parts[1:], method)

    # Alternative serial-first path shapes accepted as aliases:
    #   POST /api/serial/<serial>/calibrations/
    #   GET  /api/serial/<serial>/
    #   POST /api/devices/by-serial/<serial>/calibrations/
    if head == "serial" and len(parts) >= 2:
        return _dispatch_instruments(request, ["instruments"] + parts[1:], method)

    if head == "devices" and len(parts) >= 2 and parts[1] == "by-serial":
        return _dispatch_instruments(request, ["instruments"] + parts[2:], method)

    if head == "calibrations" and len(parts) >= 2 and parts[1] == "by-serial":
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        serial = _serial_body(body)
        return _instrument_calibration_response(serial, body)

    if head in ("inspections", "inspection", "inspect") and len(parts) >= 2:
        # Alternative shape: api/inspections/<station>[/verify/].
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        return JsonResponse(_run_inspection(request, parts[1]))

    if head != "stations" or len(parts) < 3:
        raise _json_error(404, "not_found", "Unknown calibration endpoint")
    station = parts[1]
    resource = parts[2]

    if resource == "devices" and len(parts) == 3:
        if method not in ("GET", "HEAD"):
            raise _json_error(405, "method_not_allowed", "Use GET")
        numbers = None
        raw_numbers = request.GET.get("numbers")
        if raw_numbers:
            try:
                numbers = [int(value) for value in raw_numbers.split(",") if value.strip()]
            except ValueError:
                raise _json_error(400, "invalid_request", "'numbers' must be integers") from None
        return JsonResponse(_call(service.read_group, station, numbers))

    # Admin alias: bind a factory serial to an existing station slot:
    #   POST /api/stations/<station>/devices/<number>/serial/
    #   body {"serial": "SN-...", "label": "..."}
    if (
        resource == "devices"
        and len(parts) == 5
        and parts[4] in ("serial", "bind-serial", "bind", "instrument", "register")
        and method == "POST"
    ):
        body = _decode(request)
        serial = _serial_body(body)
        label = body.get("label") or body.get("name") or ""
        initial_value = body.get("initial_value", body.get("value"))
        try:
            device_number = int(parts[3])
        except ValueError:
            raise _json_error(400, "invalid_request", "Device number must be an integer") from None
        return JsonResponse(
            _call(instruments.register_instrument, serial, station, device_number,
                  label=label, initial_value=initial_value),
            status=201,
        )

    if resource == "calibrations" and len(parts) == 3:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        # Serial-based submissions on the station URL, in either flat or
        # single-entry group shape.  The URL station/device act only as the
        # client's hint; the serial is authoritative and the response reports
        # the station actually used.
        if body.get("serial") is not None and "devices" not in body:
            return _instrument_calibration_response(str(body["serial"]), body, url_station=station)
        raw_devices = body.get("devices")
        if isinstance(raw_devices, list) and len(raw_devices) == 1 and isinstance(raw_devices[0], dict):
            entry = raw_devices[0]
            entry_serial = entry.get("serial") or entry.get("factory_serial") or entry.get("sn")
            if entry_serial is not None:
                return _instrument_calibration_response(
                    str(entry_serial), body, url_station=station
                )
        updates = _parse_device_updates(body)
        number = _call(service.commit, station, updates, body.get("comment", ""))
        return JsonResponse({"station": station, "revision": number}, status=201)

    if resource == "restores" and len(parts) == 3:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        if "revision" not in body:
            raise _json_error(400, "invalid_request", "'revision' is required")
        expected = _parse_expected(body)
        number = _call(
            service.restore,
            station,
            body["revision"],
            expected,
            body.get("comment", ""),
        )
        return JsonResponse({"station": station, "revision": number}, status=201)

    if resource in ("inspections", "inspection", "inspect", "verification") and (
        len(parts) == 3
        or (len(parts) == 4 and parts[3] in ("verify", "run", "check"))
    ):
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        return JsonResponse(_run_inspection(request, station))

    if resource == "verify" and len(parts) == 3:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        return JsonResponse(_run_inspection(request, station))

    if resource == "revisions" and len(parts) >= 4:
        try:
            revision = int(parts[3])
        except ValueError:
            raise _json_error(404, "unknown_revision", "Revision number must be an integer") from None
        if len(parts) == 4:
            if method not in ("GET", "HEAD"):
                raise _json_error(405, "method_not_allowed", "Use GET")
            return JsonResponse(_call(service.read_revision, station, revision).as_dict())
        if len(parts) == 5 and parts[4] == "expected-current":
            if method not in ("GET", "HEAD"):
                raise _json_error(405, "method_not_allowed", "Use GET")
            return JsonResponse(_call(service.read_expected_current, station, revision))

    raise _json_error(404, "not_found", "Unknown calibration endpoint")


def _dispatch_reviews(request, parts, method):
    """Dispatch the review (re-check) workflow API.

    Shapes (all under the API mount point):

    ``POST reviews/enable/``             body {"station", "start_after", "database"?}
    ``GET  reviews/pending/``            both stations' pending work
    ``GET  reviews/pending/<station>/``  one station's pending work
    ``GET  reviews/<station>/<number>/`` item detail, including a closed verdict
    ``POST reviews/<station>/<number>/claim/``   claim, returns the token
    ``POST reviews/<station>/<number>/close/``   body {"token", "verdict", "remark"?}
    ``GET  reviews/status/``             review operational summary
    ``POST reviews/routes/reload/``      reload review routing from durable storage
    ``POST reviews/handover/start/<station>/``    body {"target"}
    ``POST reviews/handover/finalize/<station>/`` body {"target"}
    """
    # POST reviews/enable/
    if len(parts) == 2 and parts[1] == "enable":
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        station = body.get("station")
        start_after = body.get("start_after", body.get("start", 0))
        return JsonResponse(
            _call_review(
                review.enable_review,
                station,
                start_after,
                body.get("database") or None,
            ),
            status=201,
        )

    # GET reviews/status/
    if len(parts) == 2 and parts[1] == "status":
        if method not in ("GET", "HEAD"):
            raise _json_error(405, "method_not_allowed", "Use GET")
        return JsonResponse(review.review_status())

    # POST reviews/routes/reload/
    if len(parts) == 3 and parts[1] == "routes" and parts[2] == "reload":
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        report = review_routing.reload_review_routes()
        report["ready"] = review_routing.review_readiness()["ready"]
        return JsonResponse(report, status=200 if report["ready"] else 503)

    # POST reviews/handover/(start|finalize)/<station>/
    if len(parts) >= 4 and parts[1] == "handover" and parts[2] in ("start", "finalize"):
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
        station = parts[3]
        target = body.get("target")
        try:
            if parts[2] == "start":
                payload = review_handover.start_review_handover(station, target)
            else:
                payload = review_handover.finalize_review_handover(station, target)
        except review_handover.ReviewHandoverError as exc:
            raise _json_error(409, "review_handover_failed", str(exc)) from None
        return JsonResponse(payload)

    # GET reviews/pending/ or reviews/pending/<station>/
    if len(parts) in (2, 3) and parts[1] == "pending":
        if method not in ("GET", "HEAD"):
            raise _json_error(405, "method_not_allowed", "Use GET")
        station = parts[2] if len(parts) == 3 else None
        return JsonResponse(_call_review(review.list_pending, station))

    # Station-scoped item paths: reviews/<station>/<number>[/claim|/close]/
    if len(parts) >= 4:
        station = parts[1]
        try:
            number = int(parts[2])
        except ValueError:
            raise _json_error(400, "invalid_request", "Revision number must be an integer") from None
        action = parts[3]
        if action == "claim" and len(parts) == 4:
            if method != "POST":
                raise _json_error(405, "method_not_allowed", "Use POST")
            return JsonResponse(_call_review(review.claim, station, number), status=201)
        if action == "close" and len(parts) == 4:
            if method != "POST":
                raise _json_error(405, "method_not_allowed", "Use POST")
            body = _decode(request)
            token = body.get("token") or body.get("credential")
            verdict = body.get("verdict") or body.get("conclusion") or body.get("result")
            remark = body.get("remark", body.get("comment", body.get("note", "")))
            return JsonResponse(
                _call_review(review.close, station, number, token, verdict, remark)
            )
        raise _json_error(404, "not_found", "Unknown review endpoint")

    # GET reviews/<station>/<number>/
    if len(parts) == 3 and method in ("GET", "HEAD"):
        station = parts[1]
        try:
            number = int(parts[2])
        except ValueError:
            raise _json_error(400, "invalid_request", "Revision number must be an integer") from None
        return JsonResponse(_call_review(review.get_item, station, number))

    raise _json_error(404, "not_found", "Unknown review endpoint")


@require_http_methods(["GET", "HEAD"])
def status(request):
    return JsonResponse(service.status())


@require_http_methods(["GET", "HEAD"])
def health(request):
    report = routing.readiness()
    return JsonResponse(
        {"ready": report["ready"], "errors": report["errors"]},
        status=200 if report["ready"] else 503,
    )
