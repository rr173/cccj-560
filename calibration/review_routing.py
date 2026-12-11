"""Station -> review-database routing for the review (re-check) workflow.

The review data is deliberately kept out of the two station calibration
databases: the quality-inspection team can replace its review PostgreSQL
database while the calibration databases keep running untouched.

Routing mirrors :mod:`calibration.routing` with its own namespace:

1. An in-process override installed by the review handover (``set_override``)
   or by :func:`reload_review_routes`.
2. A process-level cache of the persisted
   :class:`calibration.models.ReviewRoute` rows in the control database.
3. ``settings.CALIBRATION_REVIEW_STATIONS`` (a ``{station: db_alias}``
   mapping).  A station may also be enabled without a per-station mapping, in
   which case ``settings.CALIBRATION_REVIEW_DEFAULT_DB`` names the database.

Only stations that have been enabled (a :class:`ReviewConfig` row in some
review database, a persisted route, an override or a settings mapping) are
known here.  The control database is always
``calibration.routing.control_db()``: the control plane stays shared while the
review data plane is independently replaceable.
"""

import threading

from django.conf import settings
from django.db import connections

from calibration.models import ReviewRoute
from calibration.routing import control_db

_lock = threading.RLock()
_overrides = {}
_route_cache = {}
_state_cache = {}
_cache_loaded = set()


def review_database_aliases():
    """Every alias that may hold review data, from settings and live routes."""
    aliases = set()
    configured = getattr(settings, "CALIBRATION_REVIEW_STATIONS", {}) or {}
    aliases.update(configured.values())
    default = getattr(settings, "CALIBRATION_REVIEW_DEFAULT_DB", "")
    if default:
        aliases.add(default)
    with _lock:
        aliases.update(_route_cache.values())
        aliases.update(_overrides.values())
    return {alias for alias in aliases if alias in connections}


def _settings_route(station):
    # Only an explicit per-station settings mapping counts as a route here.
    # CALIBRATION_REVIEW_DEFAULT_DB is only consulted when review is enabled
    # (see review.enable_review); it must not make every configured station
    # look enabled before enablement.
    configured = getattr(settings, "CALIBRATION_REVIEW_STATIONS", {}) or {}
    return configured.get(station)


def enabled_stations():
    """All stations with review enabled or routed, from every layer."""
    with _lock:
        stations = set(_overrides) | set(_route_cache)
    stations |= set(getattr(settings, "CALIBRATION_REVIEW_STATIONS", {}) or {})
    if not stations or not _cache_loaded:
        stations |= _load_persisted_routes()
    return stations


def _load_persisted_routes():
    rows = {}
    states = {}
    try:
        for row in ReviewRoute.objects.using(control_db()).all():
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
    """Return the review database alias currently serving ``station``.

    Raises ``KeyError`` when review is not enabled for the station.
    """
    with _lock:
        if station in _overrides:
            return _overrides[station]
        if not _cache_loaded:
            _load_persisted_routes()
        if station in _route_cache:
            return _route_cache[station]
    settings_route = _settings_route(station)
    if settings_route:
        return settings_route
    raise KeyError(f"Review is not enabled for station: {station!r}")


def route_state(station):
    with _lock:
        if station in _overrides:
            return _state_cache.get(station, "ready")
        if not _cache_loaded:
            _load_persisted_routes()
        if station in _state_cache:
            return _state_cache[station]
    if _settings_route(station):
        return "normal"
    raise KeyError(f"Review is not enabled for station: {station!r}")


def set_override(station, db_alias, state="ready"):
    with _lock:
        _overrides[station] = db_alias
        _state_cache[station] = state


def clear_overrides():
    with _lock:
        _overrides.clear()


def refresh_station(station):
    """Re-read one station's persisted review route, if any."""
    try:
        row = (
            ReviewRoute.objects.using(control_db())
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


def mark_route(station, db_alias, state="normal", source_alias="", **extra):
    """Upsert the durable review routing row for one station."""
    defaults = {
        "db_alias": db_alias,
        "state": state,
        "source_alias": source_alias,
        "safe_to_shutdown": state == "ready",
    }
    defaults.update(extra)
    row, _ = ReviewRoute.objects.using(control_db()).update_or_create(
        station=station, defaults=defaults
    )
    with _lock:
        _route_cache[station] = db_alias
        _state_cache[station] = state
        _cache_loaded.add(control_db())
    return row


def reload_review_routes(verify=False):
    """Reload review routing state from durable storage.

    Clears in-process overrides so the persisted :class:`ReviewRoute` rows
    take effect.  This is the review handover's "reload service routing" step
    and is safe to call while the service is running.
    """
    with _lock:
        _overrides.clear()
        _route_cache.clear()
        _state_cache.clear()
        _cache_loaded.clear()
    _load_persisted_routes()
    report = {"routes": {}, "ready": True, "errors": {}}
    for station in sorted(enabled_stations()):
        try:
            report["routes"][station] = route_for(station)
        except KeyError as exc:
            report["ready"] = False
            report["errors"][station] = str(exc)
    if verify:
        for station, alias in report["routes"].items():
            ready, error = review_database_ready(alias)
            if not ready:
                report["ready"] = False
                report["errors"][station] = error
    return report


def review_database_ready(alias):
    """Return ``(ready, error)`` for a review database alias."""
    try:
        connection = connections[alias]
        tables = set(connection.introspection.table_names())
    except Exception as exc:  # pragma: no cover - dependent on driver failures
        return False, str(exc)
    required = {
        "calibration_reviewitem",
        "calibration_reviewoutcome",
        "calibration_reviewconfig",
    }
    missing = sorted(required - tables)
    if missing:
        return False, "missing tables: " + ", ".join(missing)
    return True, None


def review_readiness():
    """Readiness report for the review data plane, used by admin endpoints."""
    report = {"ready": True, "control": control_db(), "stations": {}, "errors": {}}
    for station in sorted(enabled_stations()):
        try:
            alias = route_for(station)
        except KeyError as exc:
            report["ready"] = False
            report["errors"][station] = str(exc)
            continue
        ready, error = review_database_ready(alias)
        report["stations"][station] = {
            "database": alias,
            "state": _safe_state(station),
            "ready": ready,
        }
        if not ready:
            report["ready"] = False
            report["errors"][station] = error
    return report


def _safe_state(station):
    try:
        return route_state(station)
    except KeyError:  # pragma: no cover - defensive
        return "unknown"
