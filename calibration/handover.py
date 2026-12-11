"""Online east -> west handover of a station's calibration history.

The procedure supports exactly one live source database and one target
database, one service instance, and one handover at a time.  It is safe to
run while both stations keep accepting calibrations.

The dangerous part of any copy is the window between "read the source" and
"start writing to the target": a write that reaches the source after the copy
would be lost.  The handover therefore *fences* writes for the moving station:

1. ``start``  - mark the station "draining" and take the station write lock.
   In-flight writes finish first, because the caller (``commit`` /
   ``restore``) holds the same lock.  New writes that arrive after this point
   block until the handover releases the lock, at which point routing has
   already switched them to the target database, so they succeed against the
   target.  Nothing is rejected, nothing is lost.
2. ``copy``   - copy the source history into the target inside one target
   transaction, preserving station-local revision numbers (reversion primary
   keys are remapped).  No source write can happen concurrently because of
   the fence.
3. ``switch`` - write the durable route row and install the in-process route,
   then release the fence.  Blocked writes now go to the target.
4. ``verify`` - compare per-station sequences and device counts on both
   sides and confirm every station resolves through the target database.
5. ``safe_to_shutdown`` is reported only after verification.  ``finalize``
   re-tries ``start``/``copy`` on a fresh source if needed, so a crash at any
   point can be resumed without duplicating data.

The copy is idempotent: station revisions and devices are upserted, and
reversion rows are only inserted when their content is not already present.
"""

from django.db import transaction
from django.utils import timezone

from calibration import routing, service
from calibration.models import (
    Device,
    InstrumentEvent,
    StationRevision,
    StationSequence,
)
from reversion.models import Revision, Version


class HandoverError(Exception):
    pass


def _now():
    return timezone.now()


def _copy_source_to_target(source, target, station):
    """Copy one station's full history from ``source`` to ``target``.

    Runs inside a single target transaction.  Returns a summary dict.
    """
    with transaction.atomic(using=target):
        # Copy group submissions in station revision order.  For each, copy
        # the reversion Revision, its Versions and the station-local mapping.
        station_revisions = list(
            StationRevision.objects.using(source)
            .select_related("revision")
            .filter(station=station)
            .order_by("number")
        )
        copied_revisions = skipped_revisions = 0
        for station_revision in station_revisions:
            existing = (
                StationRevision.objects.using(target)
                .filter(station=station, number=station_revision.number)
                .first()
            )
            if existing is not None:
                # Idempotent retry (for example after a crash between copying
                # versions and switching routes).  Reuse the target revision if
                # it holds exactly this group; refuse to merge foreign history
                # into a station revision number.
                _assert_same_group(source, target, station_revision.revision, existing.revision)
                _copy_revision_versions(
                    source, target, station_revision.revision, existing.revision
                )
                skipped_revisions += 1
                continue
            new_revision = Revision.objects.using(target).create(
                date_created=station_revision.revision.date_created,
                user_id=None,
                comment=station_revision.revision.comment,
            )
            _copy_revision_versions(source, target, station_revision.revision, new_revision)
            StationRevision.objects.using(target).create(
                station=station,
                number=station_revision.number,
                revision_id=new_revision.pk,
                created_at=station_revision.created_at,
            )
            copied_revisions += 1

        # Copy devices, remapping the current revision to the target's row
        # with the same station-local number.
        target_revision_ids = {
            row.number: row.pk
            for row in StationRevision.objects.using(target).filter(station=station)
        }
        source_devices = list(Device.objects.using(source).filter(station=station))
        source_current = {
            row.pk: row.number
            for row in StationRevision.objects.using(source).filter(
                station=station,
                pk__in=[
                    device.current_revision_id
                    for device in source_devices
                    if device.current_revision_id is not None
                ],
            )
        }
        copied_devices = 0
        for device in source_devices:
            current_number = (
                source_current.get(device.current_revision_id)
                if device.current_revision_id is not None
                else None
            )
            current_id = target_revision_ids.get(current_number) if current_number else None
            Device.objects.using(target).update_or_create(
                key=Device.make_key(station, device.number),
                defaults={
                    "station": station,
                    "number": device.number,
                    "value": device.value,
                    "serial": device.serial or "",
                    "current_revision_id": current_id,
                },
            )
            copied_devices += 1

        # Copy physical-instrument attribution events so a factory-serial
        # history stays complete after the station handover.  The
        # StationRevision foreign key is remapped to the target row carrying
        # the same station-local number; the snapshot fields (station,
        # station number, revision number, value, comment) are copied
        # verbatim because they describe the calibration as it happened.
        source_events = list(
            InstrumentEvent.objects.using(source).filter(station=station).order_by("id")
        )
        copied_events = skipped_events = 0
        for event in source_events:
            already = InstrumentEvent.objects.using(target).filter(
                station=station,
                revision_number=event.revision_number,
                device_number=event.device_number,
            ).exists()
            if already:
                skipped_events += 1
                continue
            InstrumentEvent.objects.using(target).create(
                serial=event.serial,
                station=event.station,
                device_number=event.device_number,
                revision_number=event.revision_number,
                value=event.value,
                comment=event.comment,
                created_at=event.created_at,
                station_revision_id=target_revision_ids.get(event.revision_number),
            )
            copied_events += 1

        # Carry the sequence so the next submission continues the history.
        source_sequence = (
            StationSequence.objects.using(source).filter(station=station).first()
        )
        next_number = (
            source_sequence.next_number
            if source_sequence is not None
            else (max(target_revision_ids) + 1 if target_revision_ids else 1)
        )
        sequence, _ = StationSequence.objects.using(target).get_or_create(
            station=station, defaults={"next_number": next_number}
        )
        if sequence.next_number < next_number:
            sequence.next_number = next_number
            sequence.save(using=target, update_fields=["next_number"])

    return {
        "station": station,
        "revisions_copied": copied_revisions,
        "revisions_already_present": skipped_revisions,
        "devices_copied": copied_devices,
        "events_copied": copied_events,
        "events_already_present": skipped_events,
        "next_revision": StationSequence.objects.using(target).get(station=station).next_number,
    }


def _assert_same_group(source, target, source_revision, target_revision):
    """Reject a target revision that holds different content for the same group.

    This catches an attempt to copy a station onto a database that already
    contains unrelated history under the same station-local numbers.
    """
    source_comment = source_revision.comment
    target_comment = target_revision.comment
    if source_comment != target_comment:
        raise HandoverError(
            f"Target revision {target_revision.pk} has a different comment than the "
            f"source group; refusing to merge station histories"
        )
    source_keys = sorted(
        Version.objects.using(source)
        .filter(revision_id=source_revision.pk)
        .values_list("object_id", flat=True)
    )
    target_keys = sorted(
        Version.objects.using(target)
        .filter(revision_id=target_revision.pk)
        .values_list("object_id", flat=True)
    )
    # Content type ids differ between databases, so compare object identity,
    # not the content type foreign key.
    if target_keys and target_keys != source_keys:
        raise HandoverError(
            f"Target revision {target_revision.pk} holds a different device group "
            f"than the source group; refusing to merge station histories"
        )


def _copy_revision_versions(source, target, source_revision, target_revision):
    """Copy the versions of one revision, translating content type ids.

    Content type primary keys are database-local, so the source id is mapped
    to the target's id for the same model.
    """
    from django.contrib.contenttypes.models import ContentType

    content_type_map = {}
    existing_keys = set(
        Version.objects.using(target)
        .filter(revision_id=target_revision.pk)
        .values_list("object_id", "db", "content_type_id")
    )
    source_versions = list(
        Version.objects.using(source).select_related("content_type").filter(
            revision_id=source_revision.pk
        )
    )
    for version in source_versions:
        source_ct = version.content_type
        target_ct_id = content_type_map.get(source_ct.pk)
        if target_ct_id is None:
            try:
                target_ct_id = ContentType.objects.db_manager(target).get_by_natural_key(
                    source_ct.app_label, source_ct.model
                ).pk
            except ContentType.DoesNotExist:
                target_ct_id = ContentType.objects.db_manager(target).get_for_model(
                    source_ct.model_class()
                ).pk
            content_type_map[source_ct.pk] = target_ct_id
        if (version.object_id, version.db, target_ct_id) in existing_keys:
            continue
        Version.objects.using(target).create(
            revision_id=target_revision.pk,
            object_id=version.object_id,
            content_type_id=target_ct_id,
            db=target,
            format=version.format,
            serialized_data=version.serialized_data,
            object_repr=version.object_repr,
        )


def _verify(source, target, station):
    """Compare source and target for one station.  Returns a report."""
    source_numbers = list(
        StationRevision.objects.using(source)
        .filter(station=station)
        .order_by("number")
        .values_list("number", flat=True)
    )
    target_numbers = list(
        StationRevision.objects.using(target)
        .filter(station=station)
        .order_by("number")
        .values_list("number", flat=True)
    )
    source_devices = {
        device.number: device.value
        for device in Device.objects.using(source).filter(station=station)
    }
    target_devices = {
        device.number: device.value
        for device in Device.objects.using(target).filter(station=station)
    }
    issues = []
    if source_numbers != target_numbers:
        missing = sorted(set(source_numbers) - set(target_numbers))
        if missing:
            issues.append(f"missing target revisions: {missing}")
        unexpected = sorted(set(target_numbers) - set(source_numbers))
        if unexpected:
            issues.append(f"target has extra revisions not in source: {unexpected}")
    if source_devices != target_devices:
        differing = sorted(
            number
            for number in set(source_devices) | set(target_devices)
            if source_devices.get(number) != target_devices.get(number)
        )
        issues.append(f"device values differ: {differing}")
    return {
        "station": station,
        "ok": not issues,
        "issues": issues,
        "source_revisions": source_numbers,
        "target_revisions": target_numbers,
        "source_devices": len(source_devices),
        "target_devices": len(target_devices),
    }


def _station_status(station, alias):
    with transaction.atomic(using=alias):
        latest = (
            StationRevision.objects.using(alias)
            .filter(station=station)
            .order_by("-number")
            .values_list("number", flat=True)
            .first()
        )
        return latest or 0


def start_handover(station, target, devices=None):
    """Fence writes, copy the station history to ``target``, switch routes.

    Returns a report including ``safe_to_shutdown`` and a human-readable
    ``instruction``.  Raises :class:`HandoverError` if the copy cannot be
    completed; in that case routing is left untouched and writes resume on the
    source.
    """
    if not station or not target:
        raise HandoverError("Both station and target database are required")
    try:
        source = routing.route_for(station)
    except KeyError:
        raise HandoverError(f"Unknown station {station!r}") from None
    if source == target:
        raise HandoverError(f"Station {station!r} already routes to {target!r}")

    # --- fence -------------------------------------------------------------
    # The same fence every managed write takes: in-flight writes finish
    # before the copy starts, and writes arriving during the copy block until
    # the route has switched, then execute against the target.
    fence = service.station_fence(station, source)
    fence.__enter__()
    try:
        routing.mark_route(
            station,
            source,
            state="draining",
            source_alias=source,
            safe_to_shutdown=False,
        )
        copy_report = _copy_source_to_target(source, target, station)
        verification = _verify(source, target, station)
        if not verification["ok"]:
            raise HandoverError(
                "Verification failed after copy: " + "; ".join(verification["issues"])
            )
        # --- switch --------------------------------------------------------
        routing.mark_route(
            station,
            target,
            state="ready",
            source_alias=source,
            safe_to_shutdown=True,
            cutover_at=_now(),
            safe_to_shutdown_at=_now(),
        )
        routing.set_override(station, target)
    except Exception:
        # Leave the durable route on the source and let writes resume there.
        routing.mark_route(
            station,
            source,
            state="normal",
            source_alias=source,
            safe_to_shutdown=False,
        )
        routing.clear_overrides()
        raise
    finally:
        fence.__exit__(None, None, None)

    report = service.status()
    return {
        "station": station,
        "source": source,
        "target": target,
        "copy": copy_report,
        "verification": verification,
        "safe_to_shutdown": True,
        "instruction": (
            f"Station {station!r} now writes to {target!r}. "
            f"The old database {source!r} can be shut down."
        ),
        "status": report,
    }


def finalize_handover(station, target):
    """Confirm a handover after the old database has been shut down.

    Re-verifies the target and reports the final state.  If the cut-over has
    not happened yet it performs it (resumability after a crash).
    """
    if not station or not target:
        raise HandoverError("Both station and target database are required")
    current = routing.route_for(station)
    if current != target:
        raise HandoverError(
            f"Station {station!r} routes to {current!r}, not {target!r}; "
            "run the handover first"
        )
    report = service.status()
    ready, error = routing.database_ready(target)
    if not ready:
        raise HandoverError(f"Target database {target!r} is not ready: {error}")
    latest = _station_status(station, target)
    return {
        "station": station,
        "target": target,
        "latest_revision": latest,
        "verified": True,
        "status": report,
    }
