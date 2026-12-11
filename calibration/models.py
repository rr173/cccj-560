"""Models for station-scoped calibration history and physical instruments.

The managed history itself lives in django-reversion's ``Revision`` and
``Version`` tables: every calibration submission (including a group restore)
creates one ``Revision`` and one ``Version`` per device in the group.

Django-reversion numbers revisions with a database-wide primary key, which is
not stable when two independently operated databases are merged.  The models
below add a *station-local* revision number on top of the reversion history:

``StationRevision``   maps ``(station, number)`` to one reversion ``Revision``.
``StationSequence``   allocates the next station-local number under a row lock.
``Device``            one station slot: current value and current revision.
``StationRoute``      persisted station -> database routing state.

Physical instruments (the things moved between stations) are tracked by their
unique factory serial number in the *control* database:

``Instrument``        serial -> the single station slot it currently occupies.
``InstrumentMove``    append-only register/transfer occupation timeline.
``InstrumentEvent``   one immutable attribution row per calibration of a
                      registered instrument, stored in the *station* database
                      of the calibration so it commits atomically with the
                      ``StationRevision``.  It keeps the station, station-local
                      number and revision number, value and comment as they were
                      at calibration time.

The review (re-check) workflow keeps its data in independently replaceable
review PostgreSQL databases, never in the station databases:

``ReviewRoute``       persisted station -> review-database routing, in the
                      control database (the review handover's durable state).
``ReviewConfig``      per-station enablement and the "review starts after this
                      station-local revision" boundary, in the review database.
``ReviewItem``        exactly one successful group submission, keyed by
                      ``(station, number)`` with a frozen snapshot of the whole
                      group, its state and the single claim token.
``ReviewOutcome``     the immutable approved/returned conclusion of a closed
                      item, written in the same transaction as the close.

The station-local number is the only revision identifier the service exposes.
It is preserved verbatim by the east -> west station handover, while the
underlying reversion primary keys are remapped when rows are copied into the
west database.
"""

from django.db import models

import reversion


class StationSequence(models.Model):
    """Next station-local revision number to hand out.

    A row lock on this record serialises all managed writes for one station.
    That makes number allocation gapless/ordered and lets a group restore
    verify its expected current revisions without a check-then-write race.
    """

    station = models.CharField(max_length=64, primary_key=True)
    next_number = models.BigIntegerField(default=1)

    class Meta:
        app_label = "calibration"

    def __str__(self):
        return f"{self.station}: next revision {self.next_number}"


class StationRevision(models.Model):
    """A group submission, addressable by its station-local number."""

    station = models.CharField(max_length=64, db_index=True)
    number = models.BigIntegerField()
    revision = models.OneToOneField(
        "reversion.Revision",
        on_delete=models.CASCADE,
        related_name="calibration_station_revision",
    )
    created_at = models.DateTimeField(db_index=True)

    class Meta:
        app_label = "calibration"
        ordering = ("station", "number")
        constraints = [
            models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_stationrevision_station_number_uniq",
            ),
        ]

    def __str__(self):
        return f"{self.station} revision {self.number}"


class Device(models.Model):
    """A station-local device and its current calibration.

    ``number`` is the station-local integer device number.  Two stations may
    use the same number; the pair ``(station, number)`` is unique.

    ``key`` (``"<station>:<number>"``) is the identity django-reversion stores
    in ``Version.object_id``.  The database primary key is not used because it
    is remapped when a station's history is copied to another database during
    a handover, while the station-local device number must not change.
    """

    station = models.CharField(max_length=64, db_index=True)
    number = models.BigIntegerField()
    key = models.CharField(max_length=191, unique=True, editable=False)
    value = models.BigIntegerField()
    # Factory serial of the physical instrument currently occupying this
    # slot.  Empty means the slot is not bound to a registered instrument.
    # The binding is part of the station database transaction, so a
    # calibration is attributed to exactly the instrument that occupied the
    # slot when its revision was written.  Historical attribution itself is
    # kept in ``InstrumentEvent`` rows and is never rewritten by a rebinding.
    serial = models.CharField(max_length=191, blank=True, default="", db_index=True)
    current_revision = models.ForeignKey(
        StationRevision,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="current_devices",
    )

    class Meta:
        app_label = "calibration"
        ordering = ("station", "number")
        constraints = [
            models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_device_station_number_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=("station", "number"), name="calibration_device_lookup"),
        ]

    @staticmethod
    def make_key(station, number):
        return f"{station}:{int(number)}"

    def save(self, *args, **kwargs):
        self.key = self.make_key(self.station, self.number)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.station}/{self.number}={self.value}"


class StationRoute(models.Model):
    """Persisted routing state, stored in the control database.

    ``db_alias`` is the alias that currently serves the station.  The row is
    written during handover, so a restarted service keeps sending the retired
    station to the target database even after the old database is gone.
    """

    station = models.CharField(max_length=64, primary_key=True)
    db_alias = models.CharField(max_length=64)
    source_alias = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=32, default="normal", db_index=True)
    safe_to_shutdown = models.BooleanField(default=False)
    started_at = models.DateTimeField(blank=True, null=True)
    cutover_at = models.DateTimeField(blank=True, null=True)
    safe_to_shutdown_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "calibration"

    def __str__(self):
        return f"{self.station} -> {self.db_alias} ({self.state})"


class ReviewRoute(models.Model):
    """Persisted review-database routing state, stored in the control database.

    One row per station that has review enabled.  ``db_alias`` is the review
    PostgreSQL database currently holding that station's review work; the row
    is rewritten atomically with the review handover cut-over, so a restarted
    service (or a new team using a fresh process) keeps resolving every
    station's work -- including credentials issued before the handover -- on
    the new review database once the old one is gone.
    """

    station = models.CharField(max_length=64, primary_key=True)
    db_alias = models.CharField(max_length=64)
    source_alias = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=32, default="normal", db_index=True)
    safe_to_shutdown = models.BooleanField(default=False)
    started_at = models.DateTimeField(blank=True, null=True)
    cutover_at = models.DateTimeField(blank=True, null=True)
    safe_to_shutdown_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "calibration"

    def __str__(self):
        return f"review {self.station} -> {self.db_alias} ({self.state})"


class ReviewConfig(models.Model):
    """Per-station enablement of the review workflow, stored in the review DB.

    ``start_after`` is the station-local revision number the review starts
    *after*: every successful group submission with a station-local number
    strictly greater than it creates one piece of review work.  An empty
    station is enabled with ``0`` so its first revision is reviewed.
    """

    station = models.CharField(max_length=64, primary_key=True)
    start_after = models.BigIntegerField(default=0)
    enabled_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "calibration"

    def __str__(self):
        return f"review config {self.station} after {self.start_after}"


class ReviewItem(models.Model):
    """One piece of review work: exactly one successful calibration group.

    The identity is the pair ``(station, number)`` -- the station name and the
    station-local revision number the group was confirmed with.  Two stations
    may use the same number; their rows never merge because ``station`` is part
    of the unique key and every lookup is station-scoped.

    The whole group (devices, values at confirmation time and the original
    comment) is frozen into ``snapshot`` at creation.  A claim therefore
    returns the group *as it was submitted*, never a device's current value,
    and the snapshot survives both station-database handovers and the review
    database handover without any join back to the calibration databases.

    ``token`` is the credential issued to the one successful claimant.  It is
    copied verbatim by the review handover, so a token issued by the old team
    stays valid on the new review database after the old one is stopped, and
    its item can never be re-claimed.
    """

    STATE_PENDING = "pending"
    STATE_CLAIMED = "claimed"
    STATE_CLOSED = "closed"
    STATE_CHOICES = (
        (STATE_PENDING, "pending"),
        (STATE_CLAIMED, "claimed"),
        (STATE_CLOSED, "closed"),
    )

    station = models.CharField(max_length=64, db_index=True)
    number = models.BigIntegerField()
    state = models.CharField(max_length=16, choices=STATE_CHOICES, default=STATE_PENDING, db_index=True)
    comment = models.TextField(blank=True, default="")
    snapshot = models.JSONField(default=dict)
    token = models.CharField(max_length=64, blank=True, default="", db_index=True)
    claimed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        app_label = "calibration"
        ordering = ("station", "number")
        constraints = [
            models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_reviewitem_station_number_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=("station", "state"), name="cal_review_st_state"),
        ]

    def as_dict(self):
        payload = {
            "station": self.station,
            "revision": self.number,
            "state": self.state,
            "comment": self.comment,
            "devices": list(self.snapshot.get("devices", [])),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if self.claimed_at is not None:
            payload["claimed_at"] = self.claimed_at.isoformat()
        return payload

    def __str__(self):
        return f"review {self.station} revision {self.number} ({self.state})"


class ReviewOutcome(models.Model):
    """The immutable conclusion of one closed piece of review work.

    Written in the same transaction as the item's transition to ``closed``.
    The unique ``(station, number)`` constraint together with the request
    comparison makes a re-sent conclusion idempotent: the same token with the
    same verdict and remark returns the original result and never inserts a
    second row or changes the verdict.
    """

    VERDICT_APPROVED = "approved"
    VERDICT_RETURNED = "returned"
    VERDICT_CHOICES = (
        (VERDICT_APPROVED, "approved"),
        (VERDICT_RETURNED, "returned"),
    )

    station = models.CharField(max_length=64, db_index=True)
    number = models.BigIntegerField()
    verdict = models.CharField(max_length=16, choices=VERDICT_CHOICES)
    remark = models.TextField(blank=True, default="")
    token = models.CharField(max_length=64, db_index=True)
    item = models.ForeignKey(
        ReviewItem,
        on_delete=models.CASCADE,
        related_name="outcomes",
    )
    closed_at = models.DateTimeField(db_index=True)

    class Meta:
        app_label = "calibration"
        ordering = ("station", "number")
        constraints = [
            models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_reviewoutcome_station_number_uniq",
            ),
        ]

    def as_dict(self):
        return {
            "station": self.station,
            "revision": self.number,
            "state": ReviewItem.STATE_CLOSED,
            "verdict": self.verdict,
            "remark": self.remark,
            "closed_at": self.closed_at.isoformat() if self.closed_at else None,
        }

    def __str__(self):
        return f"review outcome {self.station} revision {self.number}: {self.verdict}"


class Instrument(models.Model):
    """A physical instrument identified by its unique factory serial number.

    The row lives in the control database and is the global authority for the
    question "which station slot does this instrument occupy right now?".
    A serial is unique and an instrument occupies exactly one
    ``(station, number)`` pair at a time; the unique slot constraint also
    guarantees a slot is never registered to two instruments simultaneously.

    Moving an instrument between stations is a transfer: the registry row is
    updated to the destination slot, a fresh :class:`Device` row carrying the
    current value is created at the destination, and the source slot's
    ``Device.serial`` binding is released so the old station number can be
    assigned to a replacement instrument.  The transfer never writes a
    calibration revision and never resets the current value.
    """

    serial = models.CharField(max_length=191, unique=True)
    station = models.CharField(max_length=64, db_index=True)
    number = models.BigIntegerField()
    label = models.CharField(max_length=191, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "calibration"
        ordering = ("serial",)
        constraints = [
            models.UniqueConstraint(
                fields=("station", "number"),
                name="calibration_instrument_slot_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=("station", "number"), name="cal_inst_slot_idx"),
        ]

    def __str__(self):
        return f"{self.serial} at {self.station}/{self.number}"


class InstrumentMove(models.Model):
    """Append-only occupation timeline for one instrument.

    A ``register`` row records the initial binding of a serial to an existing
    slot; a ``transfer`` row records a move from one slot to another.  The set
    of stations appearing here (plus the current :class:`Instrument`) tells
    serial-history reads which station databases may contain this instrument's
    :class:`InstrumentEvent` rows.
    """

    KIND_REGISTER = "register"
    KIND_TRANSFER = "transfer"
    KINDS = (
        (KIND_REGISTER, "register"),
        (KIND_TRANSFER, "transfer"),
    )

    instrument = models.ForeignKey(
        Instrument,
        on_delete=models.CASCADE,
        related_name="moves",
    )
    serial = models.CharField(max_length=191, db_index=True)
    kind = models.CharField(max_length=32, choices=KINDS, default=KIND_REGISTER)
    from_station = models.CharField(max_length=64, blank=True, default="")
    from_number = models.BigIntegerField(blank=True, null=True)
    to_station = models.CharField(max_length=64)
    to_number = models.BigIntegerField()
    comment = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        app_label = "calibration"
        ordering = ("created_at", "id")

    def __str__(self):
        if self.kind == self.KIND_TRANSFER:
            return f"{self.serial}: {self.from_station}/{self.from_number} -> {self.to_station}/{self.to_number}"
        return f"{self.serial}: registered at {self.to_station}/{self.to_number}"


class InstrumentEvent(models.Model):
    """One calibration entry of a registered physical instrument.

    Stored in the station database of the submission and created in the same
    transaction as the :class:`StationRevision`, so a successful commit always
    has exactly one event per calibrated instrument and an event can never
    exist without its revision.

    The row is an immutable snapshot: ``station``/``device_number`` are the
    slot the instrument occupied *at that time*, ``revision_number`` is the
    station-local revision allocated then, and ``value``/``comment`` are the
    submitted value and remark.  Later reassignment of the station number to
    another instrument never touches these rows, which is what keeps both the
    serial history and the station+revision history stable.
    """

    serial = models.CharField(max_length=191, db_index=True)
    station = models.CharField(max_length=64, db_index=True)
    device_number = models.BigIntegerField()
    revision_number = models.BigIntegerField()
    value = models.BigIntegerField()
    comment = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(db_index=True)
    station_revision = models.ForeignKey(
        StationRevision,
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        related_name="instrument_events",
    )

    class Meta:
        app_label = "calibration"
        ordering = ("created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("station", "revision_number", "device_number"),
                name="calibration_instrumentevent_entry_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=("serial", "created_at"), name="cal_iev_serial_time"),
            models.Index(
                fields=("serial", "station", "revision_number"),
                name="cal_iev_serial_rev",
            ),
        ]

    def as_dict(self):
        return {
            "serial": self.serial,
            "station": self.station,
            "device": self.device_number,
            "number": self.device_number,
            "revision": self.revision_number,
            "value": self.value,
            "comment": self.comment,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

    def __str__(self):
        return (
            f"{self.serial} @ {self.station}/{self.device_number} "
            f"rev {self.revision_number} = {self.value}"
        )


# The managed history of a device is exactly the group submissions recorded by
# django-reversion; devices are therefore registered for version control.
# ``device`` fields are serialised as JSON.  Registration is idempotent so the
# app can also be imported from migrations.
if not reversion.is_registered(Device):
    reversion.register(Device, object_id_field="key")
