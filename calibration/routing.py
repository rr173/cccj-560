"""Station -> database routing.

Routing has three layers, consulted in order:

1. An in-process override installed by the handover (``set_override``) or by
   :func:`reload_routes`.
2. A process-level cache of the persisted :class:`calibration.models.StationRoute`
   rows, read from the control database.  This survives restarts and is what
   makes the retired station keep working after its old database is shut down.
3. ``settings.CALIBRATION_STATIONS`` (a ``{station: db_alias}`` mapping).

The cache is refreshed explicitly by :func:`reload_routes`, which is also the
"reload service routing" step of a handover.  The service is designed for a
single service instance (as required for one east -> west handover).

Control-plane data (station -> database routes) lives in the database named by
``settings.CALIBRATION_CONTROL_DB``, defaulting to ``"default"``.  Per-station
history (devices, station revisions, sequences) lives in the station's own
database so it moves with the handover.
"""

import threading

from django.conf import settings
from django.db import connections

from calibration.models import StationRoute

_DEFAULT_ROUTE_SETTINGS = dict(getattr(settings, "CALIBRATION_STATIONS", {}))

_lock = threading.RLock()
_overrides = {}
_route_cache = {}
_state_cache = {}
_cache_loaded = set()


def control_db():
    return getattr(settings, "CALIBRATION_CONTROL_DB", "default")


def configured_stations():
    """All station names known from settings, persisted routes or overrides."""
    with _lock:
        stations = set(_DEFAULT_ROUTE_SETTINGS) | set(_overrides) | set(_route_cache)
    if not stations or not _cache_loaded:
        stations |= _load_persisted_routes()
    return stations


def _load_persisted_routes():
    rows = {}
    states = {}
    try:
        for row in StationRoute.objects.using(control_db()).all():
            rows[row.station] = row.db_alias
            states[row.station] = row.state
    except Exception:
        # The control schema may not exist yet (for example during migrate).
        return set()
    with _lock:
        _route_cache.update(rows)
        _state_cache.update(states)
        _cache_loaded.add(control_db())
    return set(rows)


def route_for(station):
    """Return the database alias currently serving ``station``.

    Raises ``KeyError`` for a station that is not configured at all.
    """
    with _lock:
        if station in _overrides:
            return _overrides[station]
        if not _cache_loaded:
            _load_persisted_routes()
        if station in _route_cache:
            return _route_cache[station]
    if station in _DEFAULT_ROUTE_SETTINGS:
        return _DEFAULT_ROUTE_SETTINGS[station]
    raise KeyError(f"Unknown calibration station: {station!r}")


def route_state(station):
    """Return the current state string ("normal", "draining", "ready")."""
    with _lock:
        if station in _overrides:
            return "ready"
        if not _cache_loaded:
            _load_persisted_routes()
        return _state_cache.get(station, "normal")


def set_override(station, db_alias, state="ready"):
    with _lock:
        _overrides[station] = db_alias
        _state_cache[station] = state


def clear_overrides():
    with _lock:
        _overrides.clear()


def refresh_station(station):
    """Re-read one station's persisted route, if any.

    Called by writers after acquiring the cross-process fence: if the lock
    was held by a handover, the durable route has changed underneath us.
    """
    try:
        row = (
            StationRoute.objects.using(control_db())
            .filter(station=station)
            .values_list("db_alias", "state")
            .first()
        )
    except Exception:  # pragma: no cover - control database unavailable
        return
    with _lock:
        if row is not None:
            _route_cache[station] = row[0]
            _state_cache[station] = row[1]


def invalidate_cache():
    with _lock:
        _route_cache.clear()
        _state_cache.clear()
        _cache_loaded.discard(control_db())


def reload_routes(verify=False):
    """Reload routing state from durable storage.

    Clears in-process overrides so the persisted :class:`StationRoute` rows
    take effect.  This is the handover's "reload service routing" step and is
    safe to call while the service is running.

    When ``verify`` is true (the default for the HTTP endpoint) each resolved
    station database is checked for connectivity and required tables.
    """
    with _lock:
        _overrides.clear()
        _route_cache.clear()
        _state_cache.clear()
        _cache_loaded.clear()
    _load_persisted_routes()
    report = {"routes": {}, "ready": True, "errors": {}}
    for station in sorted(configured_stations()):
        try:
            report["routes"][station] = route_for(station)
        except KeyError as exc:
            report["ready"] = False
            report["errors"][station] = str(exc)
    if verify:
        for station, alias in report["routes"].items():
            ready, error = database_ready(alias)
            if not ready:
                report["ready"] = False
                report["errors"][station] = error
    return report


def database_ready(alias):
    """Return ``(ready, error)`` for a database alias.

    A database is ready when a connection can be opened and the calibration
    and reversion tables are present.
    """
    try:
        connection = connections[alias]
        tables = set(connection.introspection.table_names())
    except Exception as exc:  # pragma: no cover - dependent on driver failures
        return False, str(exc)
    required = {"calibration_device", "reversion_revision", "reversion_version"}
    missing = sorted(required - tables)
    if missing:
        return False, "missing tables: " + ", ".join(missing)
    return True, None


def readiness():
    """Readiness report used by the admin endpoints and the handover tool."""
    report = {"ready": True, "control": control_db(), "stations": {}, "errors": {}}
    control_ready, control_error = database_ready(control_db())
    if not control_ready:
        report["ready"] = False
        report["errors"]["control"] = control_error
    for station in sorted(configured_stations()):
        try:
            alias = route_for(station)
        except KeyError as exc:
            report["ready"] = False
            report["errors"][station] = str(exc)
            continue
        ready, error = database_ready(alias)
        report["stations"][station] = {
            "database": alias,
            "state": route_state(station),
            "ready": ready,
        }
        if not ready:
            report["ready"] = False
            report["errors"][station] = error
    return report


def mark_route(station, db_alias, state="normal", source_alias="", **extra):
    """Upsert the durable routing row for one station."""
    defaults = {
        "db_alias": db_alias,
        "state": state,
        "source_alias": source_alias,
        "safe_to_shutdown": state == "ready",
    }
    defaults.update(extra)
    row, _ = StationRoute.objects.using(control_db()).update_or_create(
        station=station, defaults=defaults
    )
    with _lock:
        _route_cache[station] = db_alias
        _state_cache[station] = state
        _cache_loaded.add(control_db())
    return row
