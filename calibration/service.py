"""The shared calibration service entry point.

All managed calibration writes go through :func:`commit` (and the guarded
:func:`restore`).  Reads go through :func:`read_group`, :func:`read_revision`
and :func:`read_expected_current`.

Design notes
------------

* Each station has an independent integer revision sequence.  The first
  submission on either station is revision ``1`` even though both databases
  start their reversion primary keys at 1.
* A submission is one django-reversion revision containing one version per
  touched device.  Every device in the group is written -- including devices
  whose value is unchanged -- so a revision is always the *current revision*
  of every device it contains.
* Station-local writes are serialised by an in-process station lock plus, on
  PostgreSQL, a cross-process advisory lock on the control database, and by
  locking the station's ``StationSequence`` row and the affected device rows.
  That makes the "check expected revisions, then write" sequence atomic and
  makes the handover copy window free of concurrent source writes.
* Restores never rewrite history: they create a new group submission and the
  original revision stays queryable.
"""

import hashlib
import threading
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import connections, transaction
from django.utils import timezone

import reversion
from reversion.models import Version
from reversion.signals import post_revision_commit

from calibration import routing
from calibration import review
from calibration.routing import control_db
from calibration.models import (
    Device,
    InstrumentEvent,
    StationRevision,
    StationSequence,
)


class CalibrationError(Exception):
    """Base class for expected operational failures."""


class UnknownStation(CalibrationError):
    pass


class UnknownDevice(CalibrationError):
    pass


class InvalidValue(CalibrationError):
    pass


class UnknownRevision(CalibrationError):
    pass


class InvalidRestoreRequest(CalibrationError):
    pass


class RevisionConflict(CalibrationError):
    """One or more expected current revisions no longer match."""

    def __init__(self, station, number, conflicts):
        self.station = station
        self.number = number
        self.conflicts = conflicts
        super().__init__(
            "station {station} revision {number} cannot be restored: "
            "{count} device(s) changed".format(
                station=station, number=number, count=len(conflicts)
            )
        )

    def as_dict(self):
        return {
            "error": "revision_conflict",
            "message": str(self),
            "station": self.station,
            "revision": self.number,
            "conflicts": self.conflicts,
        }


@dataclass(frozen=True)
class DeviceState:
    number: int
    value: int
    revision: int

    def as_dict(self):
        return {"device": self.number, "value": self.value, "revision": self.revision}


@dataclass(frozen=True)
class RevisionState:
    station: str
    revision: int
    comment: str
    created_at: str
    devices: tuple

    def as_dict(self):
        return {
            "station": self.station,
            "revision": self.revision,
            "comment": self.comment,
            "created_at": self.created_at,
            "devices": [device.as_dict() for device in self.devices],
        }


# ---------------------------------------------------------------------------
# Per-station write serialisation
# ---------------------------------------------------------------------------

_station_locks = {}
_station_locks_guard = threading.Lock()


def station_lock(station):
    """Return the process-wide write lock for a station."""
    with _station_locks_guard:
        lock = _station_locks.get(station)
        if lock is None:
            lock = threading.RLock()
            _station_locks[station] = lock
        return lock


def fence_key(station):
    """Integer key for a PostgreSQL advisory lock fencing a station."""
    # Stable across processes and restarts; the "CALS" prefix keeps it out of
    # the range usually used by other applications.
    digest = hashlib.sha1(f"calibration:{station}".encode("utf-8")).hexdigest()
    return int(digest[:15], 16) - (1 << 59)


@contextmanager
def station_fence(station, db=None):
    """Cross-process fence for managed writes to one station.

    The in-process lock serialises callers inside this worker.  On PostgreSQL
    a session-level advisory lock on the control database additionally
    serialises workers and the handover copy across processes.  Readers never
    take the fence.

    Callers must resolve the station's database *inside* this block: a writer
    that blocks while a handover copies must wake up on the new route, not
    write to the retired database.  The optional ``db`` argument is accepted
    for compatibility (handover passes the source alias) but the advisory
    backend is always the control database.

    The lock is held for the duration of the block and released in
    ``finally``, so a crashed worker cannot wedge the station.
    """
    lock = station_lock(station)
    with lock:
        connection = None
        acquired = False
        # The cross-process fence lives on the CONTROL database (the same
        # database that persists routes and the instrument registry), so the
        # advisory-lock backend must be chosen from the control connection's
        # vendor -- not from the station alias a caller happened to pass as a
        # hint.  A deployment with a SQLite control database therefore uses
        # the in-process lock only instead of issuing PG-only SQL on SQLite.
        control_alias = control_db()
        if connections[control_alias].vendor == "postgresql":
            # Use the control connection so the advisory lock cannot be
            # released early by an unrelated commit on a station connection.
            # Session-level advisory locks survive transaction commits.
            connection = connections[control_alias]
            if connection.connection is None:
                connection.connect()
            if not connection.in_atomic_block:  # pragma: no cover - defensive
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_lock(%s)", [fence_key(station)])
                acquired = True
        # The lock may only have become available after a handover/transfer
        # finished in another worker; pick up the route it published.  This
        # also refreshes the cache on non-PostgreSQL control deployments.
        routing.refresh_station(station)
        try:
            yield
        finally:
            if acquired:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_advisory_unlock(%s)", [fence_key(station)])
                except Exception:  # pragma: no cover - connection already lost
                    pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _station_db(station):
    try:
        return routing.route_for(station)
    except KeyError:
        raise UnknownStation(f"Unknown calibration station: {station!r}") from None


def _normalise_device_updates(updates):
    """Validate and de-duplicate a submission.

    ``updates`` is an iterable of ``(device_number, value)`` pairs.  Duplicate
    device numbers keep the last value, matching mapping-update semantics.
    """
    if not updates:
        raise InvalidRestoreRequest("A calibration submission needs at least one device")
    if isinstance(updates, dict):
        updates = updates.items()
    normalised = {}
    for number, value in updates:
        try:
            number = int(number)
        except (TypeError, ValueError):
            raise UnknownDevice(f"Device number must be an integer: {number!r}") from None
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise InvalidValue(f"Calibration value must be an integer: {value!r}") from None
        normalised[number] = value
    return normalised


def _lock_sequence(station, db):
    sequence = (
        StationSequence.objects.using(db).select_for_update().filter(station=station).first()
    )
    if sequence is None:
        sequence = StationSequence.objects.using(db).create(station=station)
        sequence = StationSequence.objects.using(db).select_for_update().get(pk=sequence.pk)
    return sequence


def _next_number(sequence, db):
    number = sequence.next_number
    sequence.next_number = number + 1
    sequence.save(using=db, update_fields=["next_number"])
    return number


def _device_rows(station, numbers, db, lock=False):
    queryset = Device.objects.using(db).filter(station=station, number__in=list(numbers))
    if lock:
        queryset = queryset.select_for_update()
    return {device.number: device for device in queryset}


def _current_revision_numbers(db, station, devices):
    revision_pks = {
        device.current_revision_id for device in devices if device.current_revision_id is not None
    }
    if not revision_pks:
        return {}
    return {
        row.pk: row.number
        for row in StationRevision.objects.using(db).filter(
            station=station, pk__in=revision_pks
        )
    }


def _device_content_type(db):
    from django.contrib.contenttypes.models import ContentType

    return ContentType.objects.db_manager(db).get_for_model(Device)


def _device_number(version):
    """Recover the station-local device number from a reversion version.

    ``Version.object_id`` holds :meth:`Device.make_key`, which is stable across
    the database remapping performed by a handover.
    """
    key = version.object_id
    try:
        return int(key.rsplit(":", 1)[1])
    except (AttributeError, IndexError, ValueError):
        raise CalibrationError(
            f"Version {version.pk} has an unexpected device key: {key!r}"
        ) from None


def _device_versions(db, revision_id):
    """Versions of devices in one group submission.

    Filtering by content type and reversion id (rather than by the ``db``
    field) keeps historical revisions readable after a handover, when the same
    rows are served from a different database alias.
    """
    return list(
        Version.objects.using(db)
        .filter(
            content_type_id=_device_content_type(db).pk,
            revision_id=revision_id,
        )
        .order_by("object_id")
    )


def _capture_revision(db, operation):
    """Run ``operation`` in a reversion block and return the Revision it made.

    ``post_revision_commit`` is a process-wide signal, so the receiver is
    scoped to the calling thread: two stations committing concurrently in
    different threads must not capture each other's revision.
    """
    captured = []
    thread_id = threading.get_ident()

    def receiver(sender, revision, versions, **kwargs):
        if threading.get_ident() == thread_id:
            captured.append(revision)

    post_revision_commit.connect(receiver, weak=False)
    try:
        with reversion.create_revision(using=db, manage_manually=True, atomic=False):
            operation()
    finally:
        post_revision_commit.disconnect(receiver)
    if not captured:  # pragma: no cover - defensive
        raise CalibrationError("django-reversion did not commit a revision")
    return captured[-1]


def _save_group(station, db, number, changes, comment):
    """Write one group submission inside the caller's transaction.

    ``changes`` maps device number -> (value, Device row or None when new).
    Returns the created :class:`StationRevision`.

    Every touched slot that is currently bound to a registered factory serial
    also gets one immutable :class:`InstrumentEvent` in the same transaction, so
    serial-number history is complete and exactly-once for every submission,
    including unchanged-value write-backs and group restores.
    """

    saved = []

    def operation():
        reversion.set_comment(comment)
        for device_number, (value, device) in changes.items():
            if device is None:
                device = Device(station=station, number=device_number)
            device.value = value
            # Save first so the version is kept (reversion only stores
            # versions whose object currently exists), then force the device
            # into the revision even when its value did not change.
            device.save(using=db)
            reversion.add_to_revision(device, model_db=db)
            saved.append((device_number, value, device))

    revision = _capture_revision(db, operation)
    created_at = timezone.now()
    station_revision = StationRevision.objects.using(db).create(
        station=station,
        number=number,
        revision_id=revision.pk,
        created_at=created_at,
    )
    Device.objects.using(db).filter(station=station, number__in=list(changes)).update(
        current_revision_id=station_revision.pk
    )
    events = [
        InstrumentEvent(
            serial=device.serial,
            station=station,
            device_number=device_number,
            revision_number=number,
            value=value,
            comment=comment or "",
            created_at=created_at,
            station_revision=station_revision,
        )
        for device_number, value, device in saved
        if getattr(device, "serial", "")
    ]
    if events:
        InstrumentEvent.objects.using(db).bulk_create(events)
    return station_revision


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def commit(station, updates, comment=""):
    """Apply one calibration submission atomically.

    ``updates`` is an iterable of ``(device_number, value)`` pairs.  Returns
    the new station-local revision number.  A device that has not been seen
    before is registered by its first submission; see :func:`register_devices`
    for explicit provisioning.
    """
    changes = _normalise_device_updates(updates)
    with station_fence(station):
        # Resolve routing inside the fence: if we blocked during a handover,
        # the route has already switched and the write must go to the target.
        db = _station_db(station)
        with transaction.atomic(using=db):
            sequence = _lock_sequence(station, db)
            devices = _device_rows(station, changes.keys(), db, lock=True)
            number = _next_number(sequence, db)
            station_revision = _save_group(
                station,
                db,
                number,
                {
                    device_number: (value, devices.get(device_number))
                    for device_number, value in changes.items()
                },
                comment,
            )
    # The calibration is durably committed.  Record the review item (if the
    # workflow is enabled) outside the station transaction so the review
    # database can never hold up or roll back an acknowledged calibration.
    review.record_revision(station, station_revision.number)
    return station_revision.number


def register_devices(station, devices, comment="Device registration."):
    """Provision devices without changing an existing calibration.

    ``devices`` is an iterable of ``(number, initial_value)`` pairs.  Existing
    devices keep their current value and revision.  Returns the new revision
    number, or ``None`` if every device already existed.
    """
    pairs = _normalise_device_updates(devices)
    with station_fence(station):
        db = _station_db(station)
        with transaction.atomic(using=db):
            sequence = _lock_sequence(station, db)
            existing = set(
                Device.objects.using(db)
                .filter(station=station, number__in=list(pairs))
                .values_list("number", flat=True)
            )
            missing = {number: value for number, value in pairs.items() if number not in existing}
            if not missing:
                return None
            number = _next_number(sequence, db)
            station_revision = _save_group(
                station,
                db,
                number,
                {device_number: (value, None) for device_number, value in missing.items()},
                comment,
            )
        review.record_revision(station, station_revision.number)
    return station_revision.number


def import_initial(station, devices, comment="Initial calibration import."):
    """Create the first group submission for a station from legacy data.

    ``devices`` is an iterable of ``(number, value)`` pairs.  The import is a
    normal managed submission, so the initial revision numbers are allocated
    in station submission order (the import is revision 1 if the station is
    new) and each device's current revision points at it.
    """
    with station_fence(station):
        db = _station_db(station)
        with transaction.atomic(using=db):
            if StationRevision.objects.using(db).filter(station=station).exists():
                raise CalibrationError(
                    f"Station {station!r} already has revisions; use commit instead"
                )
            changes = _normalise_device_updates(devices)
            sequence = _lock_sequence(station, db)
            number = _next_number(sequence, db)
            existing = set(
                Device.objects.using(db)
                .filter(station=station, number__in=list(changes))
                .values_list("number", flat=True)
            )
            if existing:
                raise CalibrationError(
                    "Devices already exist: " + ", ".join(map(str, sorted(existing)))
                )
            station_revision = _save_group(
                station,
                db,
                number,
                {device_number: (value, None) for device_number, value in changes.items()},
                comment,
            )
        review.record_revision(station, station_revision.number)
    return station_revision.number


def restore(station, revision, expected_revisions, comment=""):
    """Restore a historical group if every member is still current.

    ``expected_revisions`` maps device number -> the revision number the
    caller observed as current.  ``None`` means "the device had no revision".

    If any member's actual current revision differs, ``RevisionConflict`` is
    raised before anything is written: no device changes and no revision is
    created.  On success the historical values are written as a *new* group
    submission, leaving the original revision queryable.
    """
    expected = {}
    for number, expected_number in dict(expected_revisions).items():
        try:
            number = int(number)
        except (TypeError, ValueError):
            raise InvalidRestoreRequest(f"Device number must be an integer: {number!r}") from None
        if expected_number is None:
            expected[number] = None
            continue
        try:
            expected[number] = int(expected_number)
        except (TypeError, ValueError):
            raise InvalidRestoreRequest(
                f"Expected revision for device {number} must be an integer or null"
            ) from None

    with station_fence(station):
        db = _station_db(station)
        with transaction.atomic(using=db):
            # Serialise against concurrent submissions for this station.
            sequence = _lock_sequence(station, db)
            try:
                station_revision = (
                    StationRevision.objects.using(db)
                    .select_related("revision")
                    .get(station=station, number=int(revision))
                )
            except (StationRevision.DoesNotExist, ValueError):
                raise UnknownRevision(f"Station {station} has no revision {revision}") from None
            versions = _device_versions(db, station_revision.revision_id)
            if not versions:
                raise UnknownRevision(f"Station {station} revision {revision} is empty")
            historical = {
                _device_number(version): int(version.field_dict["value"]) for version in versions
            }
            extra = sorted(set(expected) - set(historical))
            if extra:
                raise InvalidRestoreRequest(
                    "Expected revisions given for device(s) not in the revision: "
                    + ", ".join(map(str, extra))
                )
            missing = sorted(set(historical) - set(expected))
            if missing:
                raise InvalidRestoreRequest(
                    "Missing expected revision for device(s): "
                    + ", ".join(map(str, missing))
                )
            devices = _device_rows(station, historical.keys(), db, lock=True)
            revision_numbers = _current_revision_numbers(db, station, devices.values())
            conflicts = []
            for number in sorted(historical):
                device = devices.get(number)
                current_number = (
                    revision_numbers.get(device.current_revision_id)
                    if device is not None and device.current_revision_id is not None
                    else None
                )
                if current_number != expected[number]:
                    conflicts.append(
                        {
                            "device": number,
                            "expected_revision": expected[number],
                            "current_revision": current_number,
                        }
                    )
            if conflicts:
                raise RevisionConflict(station, int(revision), conflicts)
            new_number = _next_number(sequence, db)
            _save_group(
                station,
                db,
                new_number,
                {number: (value, devices.get(number)) for number, value in historical.items()},
                comment or f"Restore of revision {revision}",
            )
        review.record_revision(station, new_number)
        return new_number


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def read_group(station, numbers=None):
    """Return the current value and current revision of a group of devices.

    Returning a group implies a single point in time, so the reads happen in
    one transaction (repeatable read on PostgreSQL).
    """
    db = _station_db(station)
    wanted = None
    if numbers is not None:
        wanted = sorted({int(number) for number in numbers})
    with transaction.atomic(using=db):
        queryset = Device.objects.using(db).filter(station=station).order_by("number")
        if wanted is not None:
            queryset = queryset.filter(number__in=wanted)
        devices = list(queryset)
        revision_numbers = _current_revision_numbers(db, station, devices)
        states = tuple(
            DeviceState(
                number=device.number,
                value=device.value,
                revision=revision_numbers.get(device.current_revision_id),
            )
            for device in devices
        )
    if wanted is not None:
        found = {state.number for state in states}
        missing = sorted(set(wanted) - found)
        if missing:
            raise UnknownDevice(
                "Station {station} has no device(s) {missing}".format(
                    station=station, missing=", ".join(map(str, missing))
                )
            )
    return {
        "station": station,
        "revision": max(
            (state.revision for state in states if state.revision is not None), default=0
        ),
        "devices": [state.as_dict() for state in states],
    }


def read_revision(station, revision):
    """Read a historical group: devices, values at that time and the comment."""
    db = _station_db(station)
    with transaction.atomic(using=db):
        try:
            station_revision = (
                StationRevision.objects.using(db)
                .select_related("revision")
                .get(station=station, number=int(revision))
            )
        except (StationRevision.DoesNotExist, ValueError):
            raise UnknownRevision(f"Station {station} has no revision {revision}") from None
        versions = _device_versions(db, station_revision.revision_id)
        devices = tuple(
            DeviceState(
                number=_device_number(version),
                value=int(version.field_dict["value"]),
                revision=station_revision.number,
            )
            for version in versions
        )
        return RevisionState(
            station=station,
            revision=station_revision.number,
            comment=station_revision.revision.comment,
            created_at=station_revision.created_at.isoformat(),
            devices=devices,
        )


def read_expected_current(station, revision):
    """Snapshot a historical group together with each member's current revision.

    The result can be fed verbatim to :func:`restore`, even after a handover
    to another database.  The revision numbers are station-local, so they
    survive the handover.
    """
    state = read_revision(station, revision)
    current = {
        device["device"]: device["revision"] for device in read_group(station)["devices"]
    }
    return {
        "station": station,
        "revision": state.revision,
        "comment": state.comment,
        "created_at": state.created_at,
        "devices": [
            {
                "device": device.number,
                "value": device.value,
                "expected_revision": current.get(device.number),
            }
            for device in state.devices
        ],
    }


def status():
    """Operational summary for the admin endpoints."""
    report = routing.readiness()
    report["routes"] = {}
    for station in sorted(routing.configured_stations()):
        try:
            db = routing.route_for(station)
        except KeyError:
            continue
        try:
            with transaction.atomic(using=db):
                latest = (
                    StationRevision.objects.using(db)
                    .filter(station=station)
                    .order_by("-number")
                    .values_list("number", flat=True)
                    .first()
                )
                device_count = Device.objects.using(db).filter(station=station).count()
        except Exception as exc:  # pragma: no cover - unreachable database
            report["routes"][station] = {"database": db, "error": str(exc)}
            continue
        report["routes"][station] = {
            "database": db,
            "latest_revision": latest or 0,
            "devices": device_count,
            "state": routing.route_state(station),
        }
    # Review (re-check) data plane summary; review uses its own databases, so a
    # review outage must not make the calibration status call fail.
    try:
        report["review"] = review.review_status()
    except Exception as exc:  # pragma: no cover - review plane unreachable
        report["review"] = {"enabled": {}, "errors": {"review": str(exc)}}
    return report


# Patrol inspection verification lives in :mod:`calibration.inspection`; the
# re-export keeps ``calibration.service`` the single in-process entry point.
from calibration.inspection import (  # noqa: E402
    InspectionRejected,
    InvalidInspectionRequest,
    verify_inspection,
)

# Physical-instrument (factory serial) registry and transfers live in
# :mod:`calibration.instruments`, which calls back into this module's
# ``commit`` and station fence.  The names are therefore re-exported lazily
# (PEP 562) so ``from calibration import service`` stays the single in-process
# entry point without an import cycle.
_INSTRUMENT_EXPORTS = {
    "register_instrument": "register_instrument",
    "transfer_instrument": "transfer_instrument",
    "move_instrument": "transfer_instrument",
    "commit_instrument": "commit_instrument",
    "commit_by_serial": "commit_instrument",
    "read_instrument": "read_instrument",
    "get_instrument": "read_instrument",
    "instrument_history": "instrument_history",
    "list_instruments": "list_instruments",
    "InstrumentError": "InstrumentError",
    "UnknownInstrument": "UnknownInstrument",
    "InvalidInstrumentRequest": "InvalidInstrumentRequest",
    "InstrumentAlreadyRegistered": "InstrumentAlreadyRegistered",
    "InstrumentSlotOccupied": "InstrumentSlotOccupied",
    "DestinationOccupied": "DestinationOccupied",
}


def __getattr__(name):
    target = _INSTRUMENT_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from calibration import instruments as _instruments

    return getattr(_instruments, target)


__all__ = [
    "CalibrationError",
    "UnknownStation",
    "UnknownDevice",
    "InvalidValue",
    "UnknownRevision",
    "InvalidRestoreRequest",
    "RevisionConflict",
    "DeviceState",
    "RevisionState",
    "commit",
    "register_devices",
    "import_initial",
    "restore",
    "read_group",
    "read_revision",
    "read_expected_current",
    "status",
    "verify_inspection",
    "InspectionRejected",
    "InvalidInspectionRequest",
    *_INSTRUMENT_EXPORTS.keys(),
]
