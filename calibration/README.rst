Calibration service
===================

A station-scoped calibration service built on django-reversion, shared by two
stations (``east`` and ``west``) and designed for an online east -> west
database handover.

Concepts
--------

* **Station** -- a name such as ``east`` or ``west``.  Each station owns a set
  of devices and an independent revision sequence.
* **Device** -- an integer station-local number and an integer calibration
  value.  Two stations may use the same device number; the pair
  ``(station, number)`` is unique.
* **Revision** -- one group submission.  A submission sets one or more devices
  of one station; all changes take effect together and the submission becomes
  the *current revision* of every device in the group, even if a value was
  written back unchanged.
* **Managed history** -- the django-reversion ``Revision`` / ``Version`` rows
  recorded for a group submission.  Each group is one reversion revision with
  one version per device.

### Station-local revision numbers

django-reversion numbers revisions with a database-wide primary key.  If two
databases are merged, both sides can contain reversion revision ``1`` for
different calibrations, so that number is not a stable business identifier.
The service therefore keeps a ``StationRevision(station, number)`` mapping and
only exposes the *station-local* number.  Revision ``1`` exists once per
station.  The local numbers are preserved by the handover; any reversion
primary keys are remapped during the copy.

### Stable version identity

Reversion stores the versioned object's identity in ``Version.object_id``.  A
device's database primary key can change when its history is copied, so
devices are registered with ``object_id_field="key"`` and ``key`` is the
stable string ``"<station>:<number>"``.

### Group-atomic writes and current revisions

Every submission runs in one transaction and one reversion revision.  Device
rows are updated inside the same transaction, then their
``current_revision`` foreign key is pointed at the new group.  Group restores
are submissions too, so the original historical revision stays queryable.

Writes for a station are serialised by an in-process lock plus, on PostgreSQL,
a session-level advisory lock on the control database.  Reads do not take the
fence.  This makes the "check expected revisions, then write" sequence of a
restore race-free and makes the handover's copy window free of concurrent
source writes.

Entry points
------------

In-process:

.. code:: python

    from calibration import service

    service.commit("east", {1: 10, 2: 20}, comment="evening check")  # -> 1
    service.read_group("east")                                       # values + revisions
    service.read_revision("east", 1)                                 # historical group
    snapshot = service.read_expected_current("east", 1)
    service.restore("east", 1, {d["device"]: d["expected_revision"] for d in snapshot["devices"]})

HTTP (mount ``calibration.urls`` under ``/calibration/``):

============================== ====== ============================================
Endpoint                       Method Purpose
============================== ====== ============================================
``api/stations/<s>/devices/``  GET    current values and revisions (``?numbers=1,2``)
``api/stations/<s>/calibrations/`` POST one group submission -> new revision
``api/stations/<s>/revisions/<n>/`` GET historical group, values and comment
``api/stations/<s>/revisions/<n>/expected-current/`` GET history + current revisions
``api/stations/<s>/restores/`` POST guarded restore (409 on conflict)
``status/``                    GET    routes, readiness, latest revisions
``api/routes/reload/``         POST   reload routing from durable storage
``api/handover/start/<s>/``    POST   copy + switch a station to a target DB
``api/handover/finalize/<s>/`` POST   confirm after the old DB is stopped
============================== ====== ============================================

A submission body is ``{"devices": {"1": 10, "2": 20}, "comment": "..."}``
(a list of ``{"device": 1, "value": 10}`` entries is also accepted).  Conflict
responses have status 409, ``"error": "revision_conflict"`` and a per-device
``conflicts`` list, and change nothing.

Guarded restores
----------------

``GET .../revisions/<n>/expected-current/`` returns the historical values
together with each member's current revision.  Pass that body back (or the
equivalent ``{"revision": n, "devices": [{"device": 1,
"expected_revision": 5}]}``) to ``POST .../restores/``.

* The restore succeeds only if **every** member's actual current revision
  matches the expectation.  The restored values are written as a new group
  submission; the original revision remains readable.
* If any member has a newer revision the whole request conflicts: no device
  changes and no revision is created.
* Calibrations of devices outside the group do not affect the check.
* A change from A to B and back to A still advances the device's current
  revision, so an older expectation correctly fails.
* Because the expectations are station-local numbers, a snapshot taken before
  the handover can be applied after the old database is gone.

Handover (east -> west)
-----------------------

Routing is persisted in the ``calibration_stationroute`` table in
``CALIBRATION_CONTROL_DB`` and overrides ``settings.CALIBRATION_STATIONS``.

1. Run ``manage.py calibration_handover east west`` (or
   ``POST api/handover/start/east/`` with ``{"target": "west"}``) while the
   service is live.
2. The call fences writes, copies the station's history into the target,
   verifies revision and device counts, writes the durable route, installs the
   in-process route and releases the fence.  Writes that arrived during the
   copy block and then execute on the target, so nothing is lost.
3. When the report says ``"safe_to_shutdown": true``, the old database can be
   stopped.  ``manage.py calibration_reload_routes`` (or
   ``POST api/routes/reload/``) reloads routing in a fresh process; the
   retired station resolves to the target database.
4. ``manage.py calibration_handover east west --finalize`` re-verifies the
   target.

The procedure supports one service instance, one live source database and one
east -> west handover.

Configuration
-------------

.. code:: python

    DATABASES = {...}  # control, east and west aliases

    CALIBRATION_STATIONS = {"east": "east", "west": "west"}
    CALIBRATION_CONTROL_DB = "default"   # holds StationRoute only

Per-station history (devices, station revisions, sequences) lives in the
station's own database.  ``INSTALLED_APPS`` must contain ``calibration`` and
``reversion``.

Commands
--------

* ``calibration_import <station> N=V ...`` -- create a station's initial group
  submission from legacy devices (revision 1 for a new station).
* ``calibration_handover <station> <target> [--finalize] [--json]``.
* ``calibration_reload_routes [--no-verify]``.

Verification
------------

``demo/acceptance.py`` runs the live scenario against two PostgreSQL servers:
two station clients write continuously while east is handed over, including
requests in flight across the cut-over, and checks that no legitimate
read/write fails unexpectedly.  ``demo/post_shutdown.py`` runs in a fresh
process after the east server is stopped and verifies both stations, revision
number continuity and a cross-handover restore.  ``demo/http_acceptance.py``
drives the same flows through the HTTP API with ``CalibrationClient``.
