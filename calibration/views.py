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

``GET  status/`` / ``POST routes/reload/`` / ``POST handover/...``
    Administrative endpoints used during the east -> west handover.
"""

import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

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
    except service.UnknownStation as exc:
        raise _json_error(404, "unknown_station", str(exc)) from None
    except service.UnknownDevice as exc:
        raise _json_error(404, "unknown_device", str(exc)) from None
    except service.UnknownRevision as exc:
        raise _json_error(404, "unknown_revision", str(exc)) from None
    except (service.InvalidRestoreRequest, service.InvalidValue) as exc:
        raise _json_error(400, "invalid_request", str(exc)) from None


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

    if resource == "calibrations" and len(parts) == 3:
        if method != "POST":
            raise _json_error(405, "method_not_allowed", "Use POST")
        body = _decode(request)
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
