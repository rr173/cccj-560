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
``api/stations/<s>/inspections/`` POST patrol inspection ZIP verify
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

Patrol inspection verification
------------------------------

After a patrol round the inspector submits the station name, an *existing*
station-local cutoff revision, a non-negative integer tolerance, a collection
manifest and a ZIP archive of the collector ``.cal`` files::

    POST /calibration/api/stations/<station>/inspections/verify/
    Content-Type: multipart/form-data

    revision=12                      # existing station-local cutoff (inclusive)
    tolerance=2                      # non-negative integer absolute tolerance
    manifest={"a.cal": [1, 2], "b.cal": [3]}   # file name -> devices it covers
    package=@inspection.zip          # the ZIP of .cal files

The manifest is independent of the archive.  It is accepted as a file-name to
device-number mapping, as ``[{"name": "a.cal", "devices": [1, 2]}]`` or as
``{"files": [...]}`` (JSON string or field).  The ZIP may use stored or Deflate
members and every member must be listed in the manifest; the route
``.../inspections/`` and the alternative ``api/inspections/<station>/verify/``
are aliases.  A raw ZIP body with ``?revision=&tolerance=&manifest=`` is also
accepted, as is JSON with a base64 ``package``.

Each ``.cal`` member starts with the ``CAL2`` magic followed by records of
three little-endian signed 64-bit integers: device number, positive sample
number and measured value (24 bytes each).  Records may span files and arrive
unsorted.  The service streams the archive and aggregates through a
per-request file-backed SQLite store, so a ~100 MiB package keeps the service
RSS increment well under 64 MiB.

Calibration basis and limits:

* For each manifest device the basis is the latest station revision
  ``<= revision`` that contains a version of the device, together with that
  revision's station-local number and calibration value.  Writing the same
  value back is a real submission and counts.
* A sample is over limit only when
  ``abs(measured - calibration_value) > tolerance`` (the boundary is allowed).
* Identical ``(device, sample, value)`` records count once.  Different values
  for the same ``(device, sample)`` in records that passed per-file checks make
  that device ``evidence_incomplete``; the response reports the conflicting
  sample numbers, values and involved files.  Conflicts never affect other
  devices.

Response (HTTP 200 whenever the package itself was accepted)::

    {
      "station": "east", "cutoff_revision": 12, "tolerance": 2,
      "files": [
        {"name": "a.cal", "status": "ok", "error": null, "records": 12000},
        {"name": "tail.cal", "status": "error",
         "error": "truncated_record", "message": "...", "records": 5000}
      ],
      "devices": [
        {"device": 1, "status": "verified",
         "calibration_revision": 11, "calibration_value": 1000, "tolerance": 2,
         "over_limit_sample_count": 3,
         "first_over_limit": {"sample": 7, "value": 1009}},
        {"device": 2, "status": "no_calibration_basis", "reasons": ["no_calibration"]},
        {"device": 3, "status": "evidence_incomplete",
         "reasons": ["invalid_file", "conflicting_values"],
         "affected_files": ["tail.cal", "a.cal"],
         "file_errors": [{"name": "tail.cal", "error": "truncated_record"}],
         "conflicts": [{"sample": 9, "values": [1000, 1003],
                        "files": ["a.cal", "tail.cal"]}]}
      ],
      "summary": {"files_ok": 1, "files_error": 1, "files_missing": 0,
                 "verified": 1, "no_calibration_basis": 1,
                 "evidence_incomplete": 1}
    }

Per-file ``error`` codes are ``bad_magic``, ``truncated_record``,
``member_checksum_failed`` (ZIP CRC/integrity), ``unexpected_device`` (a file
contains a device it is not assigned to) and ``missing_file`` (a manifest
member is absent from the ZIP).  A device assigned to any missing or invalid
file is ``evidence_incomplete`` even when another good file covers it; a
manifest device with no valid samples is likewise incomplete.  Bad files never
block unaffected devices and the same process keeps serving later packages.

Whole-package rejection (HTTP 400, no device results): an unreadable ZIP
(``archive_unreadable``), duplicate member names (``duplicate_members``) or
members not present in the manifest (``unexpected_files``).  Unknown stations
return 404 ``unknown_station`` and a cutoff that is not an existing revision
returns 404 ``unknown_revision``; malformed parameters or manifest return 400
``invalid_request``.

In-process entry point::

    from calibration import service

    report = service.verify_inspection(
        "east", cutoff_revision=12, tolerance=2,
        manifest={"a.cal": [1, 2]}, package=zip_file_or_path,
    )

The HTTP client has a matching streaming method:
``CalibrationClient.verify_inspection(station, revision, tolerance, manifest,
package_path)``.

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
