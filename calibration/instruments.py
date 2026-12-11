"""Physical-instrument (factory serial) registry, transfer and serial writes.

The station service (:mod:`calibration.service`) still owns every calibration
revision and the station-local numbering.  This module adds the layer that ties
a *physical instrument*, identified by its unique factory serial, to the
station slot it currently occupies:

* :func:`register_instrument` binds a serial to an existing ``(station,
  number)`` slot and back-fills attribution for the slot's earlier revisions,
  so the serial's complete history starts with the instrument that was in the
  slot all along.
* :func:`transfer_instrument` moves a registered instrument to a free slot of
  (possibly another) station.  The destination slot must be empty; the source
  slot's binding is released afterwards so its number can be assigned to a
  replacement.  The current calibration value is carried over unchanged and
  no calibration revision is created.
* :func:`commit_instrument` submits one calibration **by serial**.  The serial
  is authoritative; a client-supplied ``(station, number)`` hint is only used
  for observability.  Resolution and the write happen under the station fence
  with a re-check loop, so a request that blocks while a transfer moves the
  instrument wakes up and writes to the instrument's new slot exactly once --
  even when it carried the old station number as a hint.
* :func:`read_instrument` merges the immutable :class:`InstrumentEvent` rows
  from every station database the serial has occupied into one complete,
  ordered history.  Each entry keeps the station, station-local number,
  station-local revision, value and comment as they were at calibration time.

The registry and the move timeline live in the control database; the
attribution events live in each station database and commit atomically with
their revision.
"""

from contextlib import contextmanager
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from calibration import routing, service
from calibration.routing import control_db
from calibration.models import (
    Device,
    Instrument,
    InstrumentEvent,
    InstrumentMove,
    StationRevision,
)
from reversion.models import Version


class InstrumentError(service.CalibrationError):
    """Base class for instrument-registry failures."""


class UnknownInstrument(InstrumentError):
    pass


class InvalidInstrumentRequest(InstrumentError):
    pass


class InstrumentAlreadyRegistered(InstrumentError):
    pass


class InstrumentSlotOccupied(InstrumentError):
    """A slot is already bound to a different registered instrument."""


class DestinationOccupied(InstrumentError):
    """A transfer target station/number is already occupied."""


@dataclass(frozen=True)
class InstrumentSubmission:
    serial: str
    station: str
    device: int
    revision: int
    value: int
    comment: str
    hint_station: str | None
    hint_device: int | None
    hint_matched: bool

    def as_dict(self):
        return {
            "serial": self.serial,
            "station": self.station,
            "device": self.device,
            "number": self.device,
            "station_number": self.device,
            "revision": self.revision,
            "value": self.value,
            "comment": self.comment,
            "hint_station": self.hint_station,
            "hint_device": self.hint_device,
            "hint_matched": self.hint_matched,
        }


# ---------------------------------------------------------------------------
# Validation / helpers
# ---------------------------------------------------------------------------


def normalise_serial(serial):
    if serial is None:
        raise InvalidInstrumentRequest("A factory serial number ('serial') is required")
    text = str(serial).strip()
    if not text:
        raise InvalidInstrumentRequest("Factory serial number must not be empty")
    if len(text) > 191:
        raise InvalidInstrumentRequest("Factory serial number is too long (max 191 characters)")
    return text


def _parse_integer(value, name):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise InvalidInstrumentRequest(f"{name} must be an integer: {value!r}") from None


def parse_hint(hint):
    """Normalise an optional last-known ``(station, number)`` hint.

    Accepted shapes: ``{"station": "east", "device": 7}`` (also ``number`` /
    ``device_number`` / ``station_number``), a ``(station, number)`` tuple,
    or ``None``.  The hint is never authoritative for routing.
    """
    if hint is None:
        return None, None
    if isinstance(hint, dict):
        station = hint.get("station") or hint.get("station_name")
        number = hint.get("device", hint.get("number", hint.get("device_number", hint.get("station_number"))))
    elif isinstance(hint, (tuple, list)) and len(hint) == 2:
        station, number = hint
    else:
        raise InvalidInstrumentRequest("Hint must be an object with 'station' and 'device'/'number'")
    if station is not None:
        station = str(station).strip()
        if not station:
            station = None
    if number is not None and number != "":
        number = _parse_integer(number, "hint device number")
    else:
        number = None
    return station, number


@contextmanager
def multi_station_fence(stations):
    """Acquire station fences for several stations in sorted order.

    Sorting gives every multi-station operation (a transfer touches source and
    destination) one global lock order, preventing cross-process advisory-lock
    deadlocks.  Single-station writers only ever take one fence.
    """
    from contextlib import ExitStack

    with ExitStack() as stack:
        for station in sorted({station for station in stations if station}):
            stack.enter_context(service.station_fence(station))
        yield


def _content_type(db):
    from django.contrib.contenttypes.models import ContentType

    return ContentType.objects.db_manager(db).get_for_model(Device)


def backfill_slot_events(db, serial, station, number):
    """Attribute all existing revisions of slot ``(station, number)`` to serial.

    Runs when an existing device is registered with a factory serial.  Entries
    that already carry an :class:`InstrumentEvent` (for example after an
    idempotent retry or a previous binding) are left untouched, so a later
    reassignment of the slot to a replacement never re-attributes the old
    instrument's history.
    """
    content_type_id = _content_type(db).pk
    key = Device.make_key(station, number)
    versions = Version.objects.using(db).filter(content_type_id=content_type_id, object_id=key)
    backfilled = 0
    for version in versions:
        station_revision = (
            StationRevision.objects.using(db)
            .filter(station=station, revision_id=version.revision_id)
            .first()
        )
        if station_revision is None:
            # The version belongs to a revision whose station mapping lives in
            # another database (for example after a station handover); it is
            # not part of this station's local history here.
            continue
        already = InstrumentEvent.objects.using(db).filter(
            station=station,
            revision_number=station_revision.number,
            device_number=number,
        ).exists()
        if already:
            continue
        try:
            value = int(version.field_dict["value"])
        except (KeyError, TypeError, ValueError):
            continue
        comment = (
            Version.objects.using(db)
            .filter(pk=version.pk)
            .values_list("revision__comment", flat=True)
            .first()
        )
        InstrumentEvent.objects.using(db).create(
            serial=serial,
            station=station,
            device_number=number,
            revision_number=station_revision.number,
            value=value,
            comment=comment or "",
            created_at=station_revision.created_at,
            station_revision=station_revision,
        )
        backfilled += 1
    return backfilled


# ---------------------------------------------------------------------------
# Administration: registration and transfer
# ---------------------------------------------------------------------------


def register_instrument(serial, station, number, label="", initial_value=None):
    """Register the correspondence between a factory serial and a station slot.

    The slot normally already exists with calibration history; that history is
    back-filled onto the serial.  If the slot does not exist yet it is created
    at ``initial_value`` (default 0) without creating a calibration revision.

    Registering the same serial at the same slot again is idempotent and
    returns the current instrument view.  A serial already registered at
    another slot must be moved with :func:`transfer_instrument`.
    """
    serial = normalise_serial(serial)
    station = str(station).strip()
    if not station:
        raise InvalidInstrumentRequest("'station' is required")
    number = _parse_integer(number, "device number")
    cdb = control_db()

    existing = Instrument.objects.using(cdb).filter(serial=serial).first()
    if existing is not None:
        if existing.station == station and int(existing.number) == number:
            return read_instrument(serial)
        raise InstrumentAlreadyRegistered(
            f"Serial {serial!r} is already registered at {existing.station}/{existing.number}; "
            "use transfer to move it"
        )

    # Resolve (and validate) the station database before touching anything.
    db = service._station_db(station)

    with service.station_fence(station):
        # Re-resolve inside the fence: a route reload/handover may have moved
        # the station while we waited.
        routing.refresh_station(station)
        db = service._station_db(station)
        with transaction.atomic(using=db):
            device = (
                Device.objects.using(db)
                .select_for_update()
                .filter(station=station, number=number)
                .first()
            )
            if device is not None and device.serial and device.serial != serial:
                raise InstrumentSlotOccupied(
                    f"Slot {station}/{number} is already bound to serial {device.serial!r}"
                )
            if device is None:
                value = 0 if initial_value is None else _parse_integer(initial_value, "initial value")
                device = Device(station=station, number=number, value=value, serial=serial)
                device.save(using=db)
            else:
                device.serial = serial
                device.save(using=db, update_fields=None)
                backfill_slot_events(db, serial, station, number)

            # Publish the registry row and the register timeline event in the
            # control database.  If this fails the station transaction rolls
            # back with it because the exception propagates through both
            # atomic blocks.
            with transaction.atomic(using=cdb):
                if Instrument.objects.using(cdb).filter(serial=serial).exists():
                    raise InstrumentAlreadyRegistered(f"Serial {serial!r} is already registered")
                if Instrument.objects.using(cdb).filter(station=station, number=number).exists():
                    raise InstrumentSlotOccupied(
                        f"Slot {station}/{number} is occupied by another registered instrument"
                    )
                instrument = Instrument.objects.using(cdb).create(
                    serial=serial, station=station, number=number, label=(label or "")[:191]
                )
                InstrumentMove.objects.using(cdb).create(
                    instrument=instrument,
                    serial=serial,
                    kind=InstrumentMove.KIND_REGISTER,
                    to_station=station,
                    to_number=number,
                )

    return read_instrument(serial)


def transfer_instrument(serial, target_station, target_number, comment=""):
    """Move a registered instrument to a free slot of another station.

    Raises :class:`UnknownInstrument` if the serial is not registered and
    :class:`DestinationOccupied` if the target ``(station, number)`` already
    has a device or a registered instrument.  The current value is preserved
    and no calibration is written.  After the move the source slot is
    unbound and may be registered to a replacement instrument.
    """
    serial = normalise_serial(serial)
    target_station = str(target_station).strip()
    if not target_station:
        raise InvalidInstrumentRequest("Target 'station' is required")
    target_number = _parse_integer(target_number, "target device number")
    cdb = control_db()

    while True:
        instrument = Instrument.objects.using(cdb).filter(serial=serial).first()
        if instrument is None:
            raise UnknownInstrument(f"No instrument registered with serial {serial!r}")
        src_station = instrument.station
        src_number = int(instrument.number)

        if src_station == target_station and src_number == target_number:
            # Idempotent no-op (e.g. a retried transfer after a crash).
            return read_instrument(serial)

        # Validate both stations are routable before taking locks.
        service._station_db(src_station)
        dst_db = service._station_db(target_station)

        with multi_station_fence((src_station, target_station)):
            routing.refresh_station(src_station)
            routing.refresh_station(target_station)
            src_db = service._station_db(src_station)
            dst_db = service._station_db(target_station)

            current = Instrument.objects.using(cdb).filter(serial=serial).first()
            if current is None:
                raise UnknownInstrument(f"No instrument registered with serial {serial!r}")
            if (current.station, int(current.number)) != (src_station, src_number):
                # Another transfer completed while we waited for the fences;
                # re-evaluate against the new occupation.
                continue
            if current.station == target_station and int(current.number) == target_number:
                return read_instrument(serial)

            # --- Destination must be free in both the registry and the
            # station's device table.
            if Instrument.objects.using(cdb).filter(
                station=target_station, number=target_number
            ).exists():
                raise DestinationOccupied(
                    f"Destination {target_station}/{target_number} is occupied by a "
                    "registered instrument"
                )

            # Lock and read the source slot inside the SOURCE database's own
            # transaction (select_for_update is only valid there).  The
            # station fences already serialise every writer/transfer touching
            # either station for the whole operation.
            with transaction.atomic(using=src_db):
                src_device = (
                    Device.objects.using(src_db)
                    .select_for_update()
                    .filter(station=src_station, number=src_number)
                    .first()
                )
                if src_device is None:
                    raise InstrumentError(
                        f"Source slot {src_station}/{src_number} has no device row"
                    )
                if src_device.serial and src_device.serial != serial:
                    raise InstrumentSlotOccupied(
                        f"Source slot {src_station}/{src_number} is bound to "
                        f"{src_device.serial!r}, not {serial!r}"
                    )
                src_value = src_device.value

            # Create (or resume creating) the destination slot carrying the
            # current value.  This is deliberately NOT a calibration revision:
            # the transfer must not reset or append to the instrument history.
            with transaction.atomic(using=dst_db):
                target_device = (
                    Device.objects.using(dst_db)
                    .select_for_update()
                    .filter(station=target_station, number=target_number)
                    .first()
                )
                if target_device is not None and target_device.serial != serial:
                    raise DestinationOccupied(
                        f"Destination {target_station}/{target_number} is already in use "
                        f"(device value {target_device.value})"
                    )
                if target_device is None:
                    Device.objects.using(dst_db).create(
                        station=target_station,
                        number=target_number,
                        value=src_value,
                        serial=serial,
                    )

            # Release the old slot so its number can be assigned to a
            # replacement.  QuerySet.update bypasses reversion (no revision is
            # created) and leaves all historical versions untouched.
            with transaction.atomic(using=src_db):
                updated = (
                    Device.objects.using(src_db)
                    .filter(station=src_station, number=src_number)
                    .update(serial="")
                )
                if not updated:  # pragma: no cover - locked row existed above
                    raise InstrumentError(f"Source slot {src_station}/{src_number} disappeared")

            with transaction.atomic(using=cdb):
                moved = Instrument.objects.using(cdb).filter(pk=current.pk).update(
                    station=target_station, number=target_number
                )
                if not moved:  # pragma: no cover
                    raise UnknownInstrument(f"No instrument registered with serial {serial!r}")
                InstrumentMove.objects.using(cdb).create(
                    instrument_id=current.pk,
                    serial=serial,
                    kind=InstrumentMove.KIND_TRANSFER,
                    from_station=src_station,
                    from_number=src_number,
                    to_station=target_station,
                    to_number=target_number,
                    comment=(comment or "")[:1000],
                )

            # Build the response while still holding both station fences: no
            # writer can be mid-transaction on either side, so the merged
            # serial read sees a stable point (and SQLite shared-cache tests
            # do not trip a table lock under the live writer threads).
            return read_instrument(serial)

    # The loop always returns from inside the fence block; this is only here
    # to satisfy control-flow analysis.
    raise InstrumentError(f"Transfer of {serial!r} did not complete")  # pragma: no cover


# ---------------------------------------------------------------------------
# Serial-number calibration writes
# ---------------------------------------------------------------------------


def commit_instrument(serial, value, comment="", hint=None):
    """Submit one calibration for the instrument identified by serial.

    ``hint`` is an optional ``{"station": ..., "device": ...}`` value copied
    from the client's previous successful response.  It never determines the
    target: the registry's current occupation of the serial is authoritative.
    This is what lets a client keep using an old ``(station, number)`` hint
    after the instrument moved and the old slot was reassigned.

    Returns an :class:`InstrumentSubmission` whose ``station``/``device``/
    ``revision`` are the values actually used by this submission.
    """
    serial = normalise_serial(serial)
    value = _parse_integer(value, "value")
    hint_station, hint_device = parse_hint(hint)
    cdb = control_db()

    while True:
        instrument = Instrument.objects.using(cdb).filter(serial=serial).first()
        if instrument is None:
            raise UnknownInstrument(f"No instrument registered with serial {serial!r}")
        station = instrument.station
        number = int(instrument.number)

        # The fence is resolved inside the loop and re-checked after acquiring
        # it, mirroring service.commit's routing-inside-the-fence rule.  If a
        # transfer moved the serial while we queued, the re-check fails and we
        # take the new station's fence instead; the write is never sent to the
        # old slot.
        with service.station_fence(station):
            routing.refresh_station(station)
            current = Instrument.objects.using(cdb).filter(serial=serial).first()
            if current is None:
                raise UnknownInstrument(f"No instrument registered with serial {serial!r}")
            if (current.station, int(current.number)) != (station, number):
                continue

            revision = service.commit(station, {number: value}, comment=comment or "")

        hint_matched = (
            (hint_station is None or hint_station == station)
            and (hint_device is None or hint_device == number)
        )
        return InstrumentSubmission(
            serial=serial,
            station=station,
            device=number,
            revision=revision,
            value=value,
            comment=comment or "",
            hint_station=hint_station,
            hint_device=hint_device,
            hint_matched=hint_matched,
        )


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def _stations_touched(serial, instrument):
    stations = []
    moves = InstrumentMove.objects.using(control_db()).filter(serial=serial)
    for move in moves:
        if move.from_station and move.from_station not in stations:
            stations.append(move.from_station)
        if move.to_station and move.to_station not in stations:
            stations.append(move.to_station)
    if instrument.station not in stations:
        stations.append(instrument.station)
    return stations


def instrument_history(serial):
    """Return the complete chronological calibration history of a serial.

    Events are merged from every station database the instrument has occupied.
    Each entry is a plain dict with the fields required by the contract:
    ``station``, ``device``/``number``, ``revision``, ``value``, ``comment``
    and ``created_at`` as recorded at calibration time.
    """
    serial = normalise_serial(serial)
    cdb = control_db()
    instrument = Instrument.objects.using(cdb).filter(serial=serial).first()
    if instrument is None:
        raise UnknownInstrument(f"No instrument registered with serial {serial!r}")

    events = []
    for station in _stations_touched(serial, instrument):
        try:
            db = routing.route_for(station)
        except KeyError:
            continue
        events.extend(InstrumentEvent.objects.using(db).filter(serial=serial))

    def sort_key(event):
        created = event.created_at
        if created is None:
            created = timezone.datetime.min.replace(tzinfo=timezone.utc)
        elif timezone.is_naive(created):  # pragma: no cover - USE_TZ=True
            created = timezone.make_aware(created)
        return (created, event.station, event.revision_number, event.device_number)

    events.sort(key=sort_key)
    return [event.as_dict() for event in events]


def _current_slot_state(instrument):
    """Return ``(value, revision_number, revision_station)`` for current slot."""
    try:
        db = routing.route_for(instrument.station)
    except KeyError:
        return None, None, instrument.station
    device = (
        Device.objects.using(db)
        .filter(station=instrument.station, number=int(instrument.number))
        .first()
    )
    if device is None:
        return None, None, instrument.station
    revision_number = None
    if device.current_revision_id is not None:
        revision = (
            StationRevision.objects.using(db)
            .filter(pk=device.current_revision_id)
            .values_list("number", flat=True)
            .first()
        )
        revision_number = revision
    return device.value, revision_number, instrument.station


def read_instrument(serial):
    """Current value/position plus the full history of one physical instrument."""
    serial = normalise_serial(serial)
    cdb = control_db()
    instrument = Instrument.objects.using(cdb).filter(serial=serial).first()
    if instrument is None:
        raise UnknownInstrument(f"No instrument registered with serial {serial!r}")

    history = instrument_history(serial)
    value, revision_number, revision_station = _current_slot_state(instrument)
    if value is None and history:
        # The registry points at a slot whose device row is temporarily
        # unavailable; the last immutable event still gives the last value.
        last = history[-1]
        value = last["value"]
        revision_number = last["revision"]
        revision_station = last["station"]

    moves = [
        {
            "kind": move.kind,
            "from_station": move.from_station or None,
            "from_device": move.from_number,
            "from_number": move.from_number,
            "to_station": move.to_station,
            "to_device": move.to_number,
            "to_number": move.to_number,
            "comment": move.comment,
            "created_at": move.created_at.isoformat() if move.created_at else None,
        }
        for move in InstrumentMove.objects.using(cdb).filter(serial=serial).order_by("created_at", "id")
    ]

    return {
        "serial": serial,
        "label": instrument.label,
        "station": instrument.station,
        "device": int(instrument.number),
        "number": int(instrument.number),
        "station_number": int(instrument.number),
        "value": value,
        "revision": revision_number,
        "revision_station": revision_station,
        "registered_at": instrument.created_at.isoformat() if instrument.created_at else None,
        "updated_at": instrument.updated_at.isoformat() if instrument.updated_at else None,
        "moves": moves,
        "history": history,
        "history_count": len(history),
    }


def list_instruments():
    """Summarise every registered instrument and its current calibration."""
    cdb = control_db()
    instruments = list(Instrument.objects.using(cdb).order_by("serial"))
    items = []
    for instrument in instruments:
        value, revision, revision_station = _current_slot_state(instrument)
        items.append(
            {
                "serial": instrument.serial,
                "label": instrument.label,
                "station": instrument.station,
                "device": int(instrument.number),
                "number": int(instrument.number),
                "value": value,
                "revision": revision,
                "revision_station": revision_station,
            }
        )
    return {"instruments": items, "count": len(items)}


__all__ = [
    "InstrumentError",
    "UnknownInstrument",
    "InvalidInstrumentRequest",
    "InstrumentAlreadyRegistered",
    "InstrumentSlotOccupied",
    "DestinationOccupied",
    "InstrumentSubmission",
    "register_instrument",
    "transfer_instrument",
    "commit_instrument",
    "read_instrument",
    "instrument_history",
    "list_instruments",
    "normalise_serial",
    "parse_hint",
]
