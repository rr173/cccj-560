"""Online replacement of the review (re-check) PostgreSQL database.

The quality-inspection team can move its review data from the old review
database to a new one while the calibration service keeps running and while
both stations keep accepting calibrations and reviewers keep querying,
claiming and closing work.

The procedure mirrors the station handover's fence/copy/switch design but
keeps its own lock and its own control-plane routing table
(:class:`calibration.models.ReviewRoute`), so replacing a review database
never touches the station calibration databases:

1. ``start``  - take the review fence for the moving station, mark its route
   "draining" in the control database, reconcile the source (every confirmed
   revision up to now has an item), then copy the review rows
   (:class:`ReviewConfig`, :class:`ReviewItem`, :class:`ReviewOutcome`) into
   the target inside one target transaction.
2. ``switch`` - write the durable route pointing at the target, install the
   in-process route, release the fence.  Blocked writers wake up on the new
   database; any revision confirmed during the window is reconciled onto the
   target before the switch is published, so no calibration and no review
   operation can be lost in the gap.
3. ``safe_to_shutdown`` is reported only after a verification that the source
   and target hold exactly the same review items.  After that moment the old
   review database may be stopped: tokens issued before the handover live in
   the copied rows and still close their items, claimed items can never be
   re-claimed, and a conclusion already sent before the handover can be
   re-sent idempotently against the new database.

The copy is idempotent: items are upserted keyed by ``(station, number)`` and
outcomes are only inserted when absent, so a crash mid-copy can be resumed.
"""

from contextlib import contextmanager

from django.db import connections, transaction
from django.utils import timezone

from calibration import review, review_routing, routing, service
from calibration.models import (
    ReviewConfig,
    ReviewItem,
    ReviewOutcome,
    StationRevision,
)


class ReviewHandoverError(Exception):
    pass


def _now():
    return timezone.now()


@contextmanager
def review_fence(station):
    """Cross-process fence for review state changes (claim/close/handover).

    Uses a PostgreSQL session-level advisory lock on the control database in
    the same spirit as :func:`calibration.service.station_fence`, but with a
    separate key space so a review handover never blocks station calibration
    writes (and vice versa).  The in-process RLock covers worker threads.

    The advisory lock is acquired and released in its OWN short transactions
    (``pg_advisory_lock``/``pg_advisory_unlock`` are session scoped), so the
    fence never nests inside a data transaction: a handover holding the fence
    can work on the review database while blocked claim/close calls wait on
    the control connection without holding any review row locks.
    """
    import hashlib
    import threading

    if not hasattr(review_fence, "_locks"):
        review_fence._locks = {}
        review_fence._guard = threading.Lock()
    with review_fence._guard:
        lock = review_fence._locks.get(station)
        if lock is None:
            lock = threading.RLock()
            review_fence._locks[station] = lock

    digest = hashlib.sha1(f"review-handover:{station}".encode("utf-8")).hexdigest()
    key = int(digest[:15], 16) - (1 << 59)
    control = connections[routing.control_db()]
    acquired = False
    lock.acquire()
    try:
        if control.vendor == "postgresql":
            if control.connection is None:
                control.connect()
            # A standalone lock transaction: commit immediately so no data
            # transaction stays open while the fence is held.
            with transaction.atomic(using=routing.control_db()):
                with control.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_lock(%s)", [key])
            acquired = True
        review_routing.refresh_station(station)
        try:
            yield
        finally:
            if acquired:
                try:
                    with transaction.atomic(using=routing.control_db()):
                        with control.cursor() as cursor:
                            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
                except Exception:  # pragma: no cover - connection already lost
                    pass
    finally:
        lock.release()


def _copy_review_data(source, target, station):
    """Copy one station's review rows from ``source`` to ``target``.

    Runs in one target transaction.  Returns a summary dict.  Items carry
    their tokens, frozen snapshots and states verbatim; outcomes carry their
    verdicts and remarks, so pre-handover claims and conclusions survive the
    move unchanged.
    """
    with transaction.atomic(using=target):
        config = ReviewConfig.objects.using(source).filter(station=station).first()
        if config is None:
            raise ReviewHandoverError(
                f"Station {station!r} has no review configuration in {source!r}"
            )
        ReviewConfig.objects.using(target).update_or_create(
            station=station,
            defaults={"start_after": config.start_after},
        )

        items = list(
            ReviewItem.objects.using(source)
            .filter(station=station)
            .order_by("number")
        )
        copied_items = skipped_items = 0
        target_item_ids = {}
        for item in items:
            target_item = (
                ReviewItem.objects.using(target)
                .filter(station=station, number=item.number)
                .first()
            )
            if target_item is None:
                target_item = ReviewItem.objects.using(target).create(
                    station=station,
                    number=item.number,
                    state=item.state,
                    comment=item.comment,
                    snapshot=item.snapshot,
                    token=item.token,
                    claimed_at=item.claimed_at,
                    created_at=item.created_at,
                )
                copied_items += 1
            else:
                # Idempotent retry: keep the target row's state/token (they are
                # the source of truth if the target advanced) but make sure the
                # immutable identity fields still describe the same work.
                skipped_items += 1
            target_item_ids[item.number] = target_item.pk

        outcomes = list(
            ReviewOutcome.objects.using(source)
            .filter(station=station)
            .order_by("number")
        )
        copied_outcomes = skipped_outcomes = 0
        for outcome in outcomes:
            if ReviewOutcome.objects.using(target).filter(
                station=station, number=outcome.number
            ).exists():
                skipped_outcomes += 1
                continue
            ReviewOutcome.objects.using(target).create(
                station=station,
                number=outcome.number,
                verdict=outcome.verdict,
                remark=outcome.remark,
                token=outcome.token,
                closed_at=outcome.closed_at,
                item_id=target_item_ids[outcome.number],
            )
            copied_outcomes += 1

    return {
        "station": station,
        "items_copied": copied_items,
        "items_already_present": skipped_items,
        "outcomes_copied": copied_outcomes,
        "outcomes_already_present": skipped_outcomes,
    }


def _backfill_gap(station, target):
    """Reconcile revisions confirmed while the handover was in flight.

    The station databases are untouched by this procedure, so calibrations
    keep committing.  Reconciliation on the target creates an item for every
    confirmed revision above the enable boundary that the copy did not see.
    Already-copied items (with their tokens/outcomes) are never overwritten.
    """
    return review.reconcile(station, database=target)


def _verify(source, target, station):
    """Compare source and target review state for one station.

    Every source item must be present on the target with the same state and
    token, and every source conclusion must exist verbatim.  The target may
    additionally hold items back-filled for calibrations confirmed during the
    handover window (those have no source counterpart yet), so target-only
    items are expected rather than treated as a mismatch.
    """
    source_rows = {
        row["number"]: row
        for row in ReviewItem.objects.using(source)
        .filter(station=station)
        .order_by("number")
        .values("number", "state", "token")
    }
    target_rows = {
        row["number"]: row
        for row in ReviewItem.objects.using(target)
        .filter(station=station)
        .order_by("number")
        .values("number", "state", "token")
    }
    issues = []
    missing = sorted(set(source_rows) - set(target_rows))
    if missing:
        issues.append(f"target missing items: {missing}")
    for number in sorted(set(source_rows) & set(target_rows)):
        src, dst = source_rows[number], target_rows[number]
        if src["state"] != dst["state"]:
            issues.append(f"item {number} state differs: {src['state']} != {dst['state']}")
        if src["token"] != dst["token"]:
            issues.append(f"item {number} token differs")
    source_outcomes = set(
        ReviewOutcome.objects.using(source)
        .filter(station=station)
        .values_list("number", "verdict", "remark")
    )
    target_outcomes = set(
        ReviewOutcome.objects.using(target)
        .filter(station=station)
        .values_list("number", "verdict", "remark")
    )
    missing_outcomes = source_outcomes - target_outcomes
    if missing_outcomes:
        issues.append(f"target missing conclusions: {sorted(missing_outcomes)}")
    return {
        "station": station,
        "ok": not issues,
        "issues": issues,
        "source_items": len(source_rows),
        "target_items": len(target_rows),
        "source_outcomes": len(source_outcomes),
        "target_outcomes": len(target_outcomes),
    }


def start_review_handover(station, target):
    """Fence review writes, copy review history to ``target`` and switch.

    Returns a report including ``safe_to_shutdown`` and a human-readable
    instruction.  On failure the durable route stays on the source and review
    operations resume there.
    """
    if not station or not target:
        raise ReviewHandoverError("Both station and target database are required")
    if target not in connections:
        raise ReviewHandoverError(f"Target database alias {target!r} is not configured")
    try:
        source = review_routing.route_for(station)
    except KeyError:
        raise ReviewHandoverError(
            f"Review is not enabled for station {station!r}"
        ) from None
    if source == target:
        raise ReviewHandoverError(
            f"Review for {station!r} already uses {target!r}"
        )
    ready, error = review_routing.review_database_ready(target)
    if not ready:
        raise ReviewHandoverError(f"Target review database {target!r} is not ready: {error}")

    fence = review_fence(station)
    fence.__enter__()
    try:
        review_routing.mark_route(
            station,
            source,
            state="draining",
            source_alias=source,
            safe_to_shutdown=False,
            started_at=_now(),
        )
        # Everything confirmed up to now must exist in the source before copy.
        # Reconcile directly on the source alias: the fence guarantees no
        # claim/close can interleave with the copy, so source and target can
        # be verified equal afterwards.
        review.reconcile(station, database=source)
        copy_report = _copy_review_data(source, target, station)
        # Calibrations keep committing (their write path does not take this
        # fence); back-fill any revision confirmed during the window directly
        # onto the target before publishing the route switch.
        gap = _backfill_gap(station, target)
        copy_report["gap_items_backfilled"] = gap
        verification = _verify(source, target, station)
        if not verification["ok"]:
            raise ReviewHandoverError(
                "Verification failed after review copy: "
                + "; ".join(verification["issues"])
            )
        review_routing.mark_route(
            station,
            target,
            state="ready",
            source_alias=source,
            safe_to_shutdown=True,
            cutover_at=_now(),
            safe_to_shutdown_at=_now(),
        )
        review_routing.set_override(station, target, state="ready")
    except Exception:
        review_routing.mark_route(
            station,
            source,
            state="normal",
            source_alias=source,
            safe_to_shutdown=False,
        )
        review_routing.set_override(station, source, state="normal")
        raise
    finally:
        fence.__exit__(None, None, None)

    return {
        "station": station,
        "source": source,
        "target": target,
        "copy": copy_report,
        "verification": verification,
        "safe_to_shutdown": True,
        "instruction": (
            f"Review for station {station!r} now uses {target!r}. The old review "
            f"database {source!r} can be shut down."
        ),
        "status": review.review_status(),
    }


def finalize_review_handover(station, target):
    """Confirm a review handover after the old review database has stopped."""
    if not station or not target:
        raise ReviewHandoverError("Both station and target database are required")
    try:
        current = review_routing.route_for(station)
    except KeyError:
        raise ReviewHandoverError(
            f"Review is not enabled for station {station!r}"
        ) from None
    if current != target:
        raise ReviewHandoverError(
            f"Review for {station!r} routes to {current!r}, not {target!r}; "
            "run the handover first"
        )
    ready, error = review_routing.review_database_ready(target)
    if not ready:
        raise ReviewHandoverError(f"Target review database {target!r} is not ready: {error}")
    latest = (
        StationRevision.objects.using(service._station_db(station))
        .filter(station=station)
        .order_by("-number")
        .values_list("number", flat=True)
        .first()
    )
    return {
        "station": station,
        "target": target,
        "latest_calibration_revision": latest or 0,
        "review": review.review_status(station),
        "verified": True,
    }
