"""Models for station-scoped calibration history.

The managed history itself lives in django-reversion's ``Revision`` and
``Version`` tables: every calibration submission (including a group restore)
creates one ``Revision`` and one ``Version`` per device in the group.

Django-reversion numbers revisions with a database-wide primary key, which is
not stable when two independently operated databases are merged.  The models
below add a *station-local* revision number on top of the reversion history:

``StationRevision``   maps ``(station, number)`` to one reversion ``Revision``.
``StationSequence``   allocates the next station-local number under a row lock.
``Device``            current value and current station revision per device.
``StationRoute``      persisted station -> database routing state.

The station-local number is the only revision identifier the service exposes.
It is preserved verbatim by the east -> west handover, while the underlying
reversion primary keys are remapped when rows are copied into the west
database.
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


# The managed history of a device is exactly the group submissions recorded by
# django-reversion; devices are therefore registered for version control.
# ``device`` fields are serialised as JSON.  Registration is idempotent so the
# app can also be imported from migrations.
if not reversion.is_registered(Device):
    reversion.register(Device, object_id_field="key")
