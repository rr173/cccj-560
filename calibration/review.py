"""Review (re-check) workflow service.

One piece of review work corresponds to exactly one *successful* calibration
group submission on one station, identified by the pair
``(station, station-local revision number)``.  The service supports:

* enabling review per station at a "review starts after this revision"
  boundary (``0`` for an empty/fresh station);
* recording every later successful submission, including a frozen snapshot of
  the whole group -- devices, the values at confirmation time and the original
  comment -- so a claim never observes a device's current value;
* listing the still-pending work of one or both stations;
* claiming one piece of work and receiving an opaque credential (token);
  concurrent claims of the same item leave exactly one winner, every other
  claimant getting an explicit conflict;
* closing a claimed item as approved or returned with a remark, using the
  token, and looking the conclusion back up by ``(station, revision)``;
* idempotent replay: the same token re-sent with the same verdict and remark
  returns the original conclusion without creating another one or changing it.

All review state lives in a review PostgreSQL database chosen through
:mod:`calibration.review_routing`, never in the station calibration databases.
The review database can therefore be replaced online (see
:mod:`calibration.review_handover`) while the calibration service keeps
running.
"""

import secrets
import threading

from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.utils import timezone

from calibration import review_routing, routing
from calibration.models import (
    ReviewConfig,
    ReviewItem,
    ReviewOutcome,
    StationRevision,
)


class ReviewError(Exception):
    """Base class for expected review-workflow failures."""


class ReviewNotEnabled(ReviewError):
    pass


class ReviewAlreadyEnabled(ReviewError):
    pass


class UnknownReviewItem(ReviewError):
    pass


class ReviewConflict(ReviewError):
    """The item is no longer in the state the request requires (HTTP 409)."""


class InvalidReviewRequest(ReviewError):
    pass


class InvalidReviewToken(ReviewError):
    pass


# A small in-process lock keeps SQLite tests deterministic; on PostgreSQL the
# row-level locks in :func:`claim` and :func:`close` serialise real workers.
_locks = {}
_locks_guard = threading.Lock()


def _item_lock(key):
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _locks[key] = lock
        return lock


def review_db(station):
    """Resolve the review database alias for an enabled station."""
    try:
        alias = review_routing.route_for(station)
    except KeyError:
        raise ReviewNotEnabled(
            f"Review workflow is not enabled for station {station!r}"
        ) from None
    if alias not in connections:
        raise ReviewError(f"Review database alias {alias!r} is not configured")
    return alias


def _config(station, db):
    return ReviewConfig.objects.using(db).filter(station=station).first()


def _snapshot_from_revision(station, number):
    """Freeze the submitted group via the calibration service's history read.

    Imported lazily to avoid an import cycle (``service`` calls back into this
    module from its write paths).
    """
    from calibration import service

    state = service.read_revision(station, number)
    return {
        "station": station,
        "revision": number,
        "comment": state.comment,
        "created_at": state.created_at,
        "devices": [
            {"device": device.number, "value": device.value, "revision": number}
            for device in state.devices
        ],
    }


# ---------------------------------------------------------------------------
# Enablement
# ---------------------------------------------------------------------------


def enable_review(station, start_after=0, database=None):
    """Enable review for ``station``, starting after revision ``start_after``.

    ``start_after`` is a station-local revision number; pass ``0`` for a
    station whose review must cover every revision (including a not-yet
    created first one).  Enabling an already-enabled station with the same
    boundary is idempotent.  Changing the boundary is refused once review
    items exist, so no in-flight work can be silently moved in or out of
    scope.
    """
    if not isinstance(station, str) or not station:
        raise InvalidReviewRequest("'station' is required")
    try:
        start_after = int(start_after)
    except (TypeError, ValueError):
        raise InvalidReviewRequest("'start_after' must be an integer revision number") from None
    if start_after < 0:
        raise InvalidReviewRequest("'start_after' must be a non-negative integer")
    # The station itself must be a known calibration station.
    try:
        station_db = routing.route_for(station)
    except KeyError:
        raise InvalidReviewRequest(f"Unknown calibration station: {station!r}") from None
    if start_after:
        if not StationRevision.objects.using(station_db).filter(
            station=station, number=start_after
        ).exists():
            raise InvalidReviewRequest(
                f"Station {station} has no revision {start_after} to start after"
            )

    if database is None:
        existing = None
        try:
            existing = review_routing.route_for(station)
        except KeyError:
            pass
        database = existing or getattr(settings, "CALIBRATION_REVIEW_DEFAULT_DB", "") or None
        if not database or database not in connections:
            raise InvalidReviewRequest(
                "A review database must be configured (CALIBRATION_REVIEW_DEFAULT_DB "
                "or CALIBRATION_REVIEW_STATIONS)"
            )

    with _item_lock(("config", station)):
        with transaction.atomic(using=database):
            config = _config(station, database)
            if config is not None:
                if config.start_after != start_after:
                    has_items = ReviewItem.objects.using(database).filter(
                        station=station
                    ).exists()
                    if has_items:
                        raise ReviewAlreadyEnabled(
                            f"Review for {station!r} already starts after "
                            f"{config.start_after}; changing the boundary is not "
                            "allowed while review items exist"
                        )
                    config.start_after = start_after
                    config.save(using=database, update_fields=["start_after", "updated_at"])
            else:
                ReviewConfig.objects.using(database).create(
                    station=station, start_after=start_after
                )
        # Persist the control-plane route outside the review transaction; both
        # stores are authoritative for their own plane.
        review_routing.mark_route(
            station,
            database,
            state="normal",
            source_alias="",
            safe_to_shutdown=False,
        )
        # Back-fill any revisions that were confirmed between the chosen
        # boundary and now (none exist when enabling a fresh station at 0).
        reconcile(station)
        return {
            "station": station,
            "start_after": start_after,
            "database": database,
            "enabled": True,
        }


def review_status(station=None):
    """Operational summary for the review admin endpoints."""
    if station is not None:
        stations = [station]
    else:
        stations = sorted(review_routing.enabled_stations())
    report = {"enabled": {}, "errors": {}}
    for name in stations:
        try:
            db = review_db(name)
        except ReviewError as exc:
            report["errors"][name] = str(exc)
            continue
        config = _config(name, db)
        items = ReviewItem.objects.using(db).filter(station=name)
        report["enabled"][name] = {
            "database": db,
            "state": review_routing.route_state(name),
            "start_after": config.start_after if config else None,
            "pending": items.filter(state=ReviewItem.STATE_PENDING).count(),
            "claimed": items.filter(state=ReviewItem.STATE_CLAIMED).count(),
            "closed": items.filter(state=ReviewItem.STATE_CLOSED).count(),
        }
    return report


# ---------------------------------------------------------------------------
# Recording and reconciliation
# ---------------------------------------------------------------------------


def record_revision(station, number):
    """Create the review item for one newly confirmed calibration group.

    Called by the calibration write paths *after* the station transaction has
    committed, so only successful submissions can appear.  The call is
    idempotent (the ``(station, number)`` unique constraint) and never raises
    into the caller: a review-database outage must not invalidate an
    already-confirmed calibration, because :func:`reconcile` and the pending
    query back-fill any gap as soon as the database is reachable again.
    """
    try:
        db = review_db(station)
        config = _config(station, db)
        if config is None or number <= config.start_after:
            return None
        if ReviewItem.objects.using(db).filter(station=station, number=number).exists():
            return None
        snapshot = _snapshot_from_revision(station, number)
        ReviewItem.objects.using(db).create(
            station=station,
            number=number,
            state=ReviewItem.STATE_PENDING,
            comment=snapshot["comment"] or "",
            snapshot=snapshot,
        )
        return number
    except ReviewNotEnabled:
        return None
    except Exception:
        # Back-filled later by reconcile(); the calibration itself is already
        # durably committed in the station database.
        return None


def _latest_station_revision(station):
    from calibration import service

    db = service._station_db(station)
    return (
        StationRevision.objects.using(db)
        .filter(station=station)
        .order_by("-number")
        .values_list("number", flat=True)
        .first()
    )


def reconcile(station, database=None):
    """Back-fill review items for every confirmed revision not yet recorded.

    The station-local revision sequence is gapless, so scanning the station
    database from the enable boundary to its latest confirmed revision finds
    every successful submission -- including ones confirmed while the review
    database was unreachable or during a review-database handover.  Failed
    submissions never created a ``StationRevision`` and therefore never
    appear.  Already-recorded items (pending, claimed or closed) are left
    untouched, including their tokens and conclusions.

    ``database`` lets a handover reconcile directly against the target alias
    before the route has switched.
    """
    db = database or review_db(station)
    config = _config(station, db)
    if config is None:
        return 0
    latest = _latest_station_revision(station)
    if latest is None or latest <= config.start_after:
        return 0
    known = set(
        ReviewItem.objects.using(db)
        .filter(station=station, number__gt=config.start_after, number__lte=latest)
        .values_list("number", flat=True)
    )
    created = 0
    for number in range(config.start_after + 1, latest + 1):
        if number in known:
            continue
        try:
            snapshot = _snapshot_from_revision(station, number)
        except Exception:
            # Revision disappeared (should not happen: station history is
            # immutable); skip and let the next reconcile pick it up.
            continue
        try:
            with transaction.atomic(using=db):
                # Re-check under a transaction: a concurrent record_revision
                # (or another reconcile) may have created the same item since
                # the ``known`` snapshot.  Swallowing the unique violation
                # here keeps that race benign instead of logging an error.
                if ReviewItem.objects.using(db).filter(
                    station=station, number=number
                ).exists():
                    continue
                ReviewItem.objects.using(db).create(
                    station=station,
                    number=number,
                    state=ReviewItem.STATE_PENDING,
                    comment=snapshot["comment"] or "",
                    snapshot=snapshot,
                )
            created += 1
        except IntegrityError:  # concurrent reconcile/recording
            continue
    return created


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def list_pending(station=None):
    """List the pending review work, optionally restricted to one station.

    Reconciliation runs first so nothing confirmed before the query -- and
    never claimed during it -- can be missing.  An item whose state changes
    while the query runs is simply reported in the state it had when its row
    was read.  Claimed and closed items never appear.
    """
    if station is not None:
        stations = [station]
    else:
        stations = sorted(review_routing.enabled_stations())
    items = []
    for name in stations:
        db = review_db(name)
        reconcile(name)
        rows = (
            ReviewItem.objects.using(db)
            .filter(station=name, state=ReviewItem.STATE_PENDING)
            .order_by("number")
        )
        items.extend(row.as_dict() for row in rows)
    return {"items": items, "count": len(items)}


def get_item(station, number):
    """Return the full item (snapshot included) plus its outcome if closed."""
    db = review_db(station)
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise InvalidReviewRequest("Revision number must be an integer") from None
    item = (
        ReviewItem.objects.using(db)
        .filter(station=station, number=number)
        .first()
    )
    if item is None:
        raise UnknownReviewItem(
            f"No review work for station {station!r} revision {number}"
        )
    payload = item.as_dict()
    if item.state == ReviewItem.STATE_CLOSED:
        outcome = (
            ReviewOutcome.objects.using(db)
            .filter(station=station, number=number)
            .first()
        )
        if outcome is not None:
            payload["verdict"] = outcome.verdict
            payload["remark"] = outcome.remark
            payload["closed_at"] = outcome.closed_at.isoformat()
    return payload


# ---------------------------------------------------------------------------
# Claim and close
# ---------------------------------------------------------------------------


def claim(station, number):
    """Claim one pending item; returns ``(item snapshot dict, token)``.

    Exactly one concurrent claimant wins.  On PostgreSQL the item row is
    locked ``SELECT ... FOR UPDATE`` so two racing claimants serialise and the
    second one sees the claimed state and receives a conflict.  There is no
    automatic expiry: a claimed item stays claimed until its holder closes it.

    The claim takes the same per-station review fence a review handover
    takes, so a handover's copy window never overlaps a state transition:
    in-flight claims finish before the copy and later ones wait until the
    route has switched.
    """
    db = review_db(station)
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise InvalidReviewRequest("Revision number must be an integer") from None
    from calibration.review_handover import review_fence

    with review_fence(station):
        review_routing.refresh_station(station)
        db = review_db(station)
        with transaction.atomic(using=db):
            item = (
                ReviewItem.objects.using(db)
                .select_for_update()
                .filter(station=station, number=number)
                .first()
            )
            if item is None:
                raise UnknownReviewItem(
                    f"No review work for station {station!r} revision {number}"
                )
            if item.state != ReviewItem.STATE_PENDING:
                raise ReviewConflict(
                    f"Review item {station}/{number} is already {item.state}"
                )
            token = secrets.token_urlsafe(32)
            item.token = token
            item.state = ReviewItem.STATE_CLAIMED
            item.claimed_at = timezone.now()
            item.save(using=db, update_fields=["token", "state", "claimed_at"])
            payload = item.as_dict()
            payload["token"] = token
            return payload


def _normalise_verdict(raw):
    if raw in ("approved", "pass", "accept", "ok", "approve"):
        return ReviewOutcome.VERDICT_APPROVED
    if raw in ("returned", "return", "reject", "rejected", "send_back"):
        return ReviewOutcome.VERDICT_RETURNED
    raise InvalidReviewRequest(
        f"Verdict must be 'approved' or 'returned', got {raw!r}"
    )


def close(station, number, token, verdict, remark=""):
    """Submit the review conclusion for a claimed item.

    Rules:

    * a missing/unknown item is a 404;
    * no token, a wrong token, or another station's token is rejected (403);
    * a different verdict/remark against an already closed item is rejected
      (409) -- the first conclusion is final;
    * re-sending the *same* token with the *same* verdict and remark returns
      the original conclusion (idempotent replay), adding no new outcome row.
    """
    db = review_db(station)
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise InvalidReviewRequest("Revision number must be an integer") from None
    if not token or not isinstance(token, str):
        raise InvalidReviewToken("A claim token is required to close review work")
    verdict = _normalise_verdict(verdict)
    remark = "" if remark is None else str(remark)

    from calibration.review_handover import review_fence

    with review_fence(station):
        review_routing.refresh_station(station)
        db = review_db(station)
        with transaction.atomic(using=db):
            item = (
                ReviewItem.objects.using(db)
                .select_for_update()
                .filter(station=station, number=number)
                .first()
            )
            if item is None:
                raise UnknownReviewItem(
                    f"No review work for station {station!r} revision {number}"
                )
            if item.token != token:
                raise InvalidReviewToken(
                    "The supplied token does not match this review item"
                )
            existing = (
                ReviewOutcome.objects.using(db)
                .filter(station=station, number=number)
                .first()
            )
            if existing is not None:
                if existing.verdict == verdict and existing.remark == remark:
                    # Idempotent replay of the exact same conclusion.
                    return {
                        "station": station,
                        "revision": number,
                        "state": ReviewItem.STATE_CLOSED,
                        "verdict": existing.verdict,
                        "remark": existing.remark,
                        "closed_at": existing.closed_at.isoformat(),
                        "replayed": True,
                    }
                raise ReviewConflict(
                    f"Review item {station}/{number} is already closed with a "
                    "different conclusion"
                )
            outcome = ReviewOutcome.objects.using(db).create(
                station=station,
                number=number,
                verdict=verdict,
                remark=remark,
                token=token,
                item=item,
                closed_at=timezone.now(),
            )
            item.state = ReviewItem.STATE_CLOSED
            item.save(using=db, update_fields=["state"])
            payload = outcome.as_dict()
            payload["replayed"] = False
            return payload


__all__ = [
    "ReviewError",
    "ReviewNotEnabled",
    "ReviewAlreadyEnabled",
    "UnknownReviewItem",
    "ReviewConflict",
    "InvalidReviewRequest",
    "InvalidReviewToken",
    "enable_review",
    "review_status",
    "record_revision",
    "reconcile",
    "list_pending",
    "get_item",
    "claim",
    "close",
]
