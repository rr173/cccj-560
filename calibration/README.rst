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
  ``(station, number)`` is unique.  A device row is the *slot* at a station;
  its reversion key ``"<station>:<number>"`` is the identity stored in every
  historical version of that slot.
* **Instrument** -- a physical meter identified by its unique factory serial
  number (``serial``).  An instrument occupies exactly one station slot at a
  time; the control-database ``Instrument`` registry maps serial -> current
  ``(station, number)`` and the append-only ``InstrumentMove`` timeline records
  registrations and transfers.
* **Instrument event** -- one immutable ``InstrumentEvent`` row in the
  station database of a calibration, written in the same transaction as the
  ``StationRevision``.  It records the serial together with the station,
  station-local number, station-local revision, value and comment *as they
  were at calibration time*.  Serial-number history is the merge of these
  rows across every station database the instrument has occupied.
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
``api/instruments/``           GET list registered instruments; POST register
``api/instruments/register/``  POST bind a factory serial to a station slot
``api/instruments/transfer/``   POST move a serial to a free station number
``api/instruments/<serial>/``  GET current position/value + full history
``api/instruments/<serial>/history/`` GET the serial's ordered history
``api/instruments/<serial>/calibrations/`` POST calibrate by serial
``api/instruments/<serial>/transfer/`` POST transfer that serial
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

Physical instruments and factory serials
-----------------------------------------

Station numbers identify *slots*, not physical meters: east and west can both
have device ``7``, and a slot number is reassigned after an instrument moves.
The instrument layer adds the stable identity (the factory serial) on top of
the station history without changing the existing station+revision contract.

Registration (administrator)::

    POST /calibration/api/instruments/register/
    {"serial": "SN-EAST-007", "station": "east", "device": 7,
     "label": "East slot 7 reference meter"}

The slot normally already exists with history; every earlier revision of that
``(station, number)`` slot is back-filled onto the serial (entries already
attributed to another serial are never rewritten).  Registering the same
serial at the same slot is idempotent.  A serial already registered at another
slot must be moved with a transfer.  The management equivalent is
``manage.py calibration_instrument register SN-EAST-007 east 7`` and the
``calibration.admin`` admin site exposes the registry and event tables.

Transfer (administrator) moves a registered instrument to a **free** slot of
(usually another) station::

    POST /calibration/api/instruments/transfer/
    {"serial": "SN-EAST-007", "station": "west", "device": 8,
     "comment": "east 7 -> west free slot"}

(The destination may also be spelled ``target_station``/``target_device``;
``POST /api/instruments/<serial>/transfer/`` with the same body works too.)

* A destination that already has a device row or a registered instrument is
  rejected with HTTP 409 ``destination_occupied``; nothing is changed.
* The current calibration value is carried to the new slot unchanged and the
  transfer creates **no** calibration revision and **no** history entry.
* The source slot's ``Device.serial`` binding is released, so the old station
  number (for example east ``7``) can afterwards be registered to a replacement
  instrument with ``register``.
* The transfer takes the station write fences for both stations in sorted
  order (in-process locks plus PostgreSQL advisory locks on the control
  database), and serial writes resolve their slot inside the fence with a
  re-check loop.  A calibration that blocks while a transfer moves its serial
  wakes up on the new slot and is written exactly once.

Serial-based calibration (continuous clients)::

    POST /calibration/api/instruments/SN-EAST-007/calibrations/
    {"value": 12345, "comment": "continuous check",
     "station": "east", "device": 7}

The optional ``station``/``device`` pair is the **hint** copied from the
previous successful response (the client may also send a ``hint`` object).
The serial is always authoritative: if the hint is stale (the instrument has
moved and its old number was reassigned to a replacement), the write is routed
to the serial's current slot and the response reports what was actually used::

    201 {"serial": "SN-EAST-007", "station": "west", "device": 8,
         "number": 8, "revision": 42, "value": 12345, "comment": "...",
         "hint_station": "east", "hint_device": 7, "hint_matched": false}

The client should keep the returned ``station``/``device``/``revision`` for
its next hint and its own records.  The Python client has matching methods
``CalibrationClient.register_instrument``,
``transfer_instrument``, ``commit_instrument`` (returns the full response
mapping), ``instrument`` and ``instrument_history``.

Reads::

    GET /calibration/api/instruments/SN-EAST-007/
    GET /calibration/api/instruments/SN-EAST-007/history/

The view returns the current slot and value plus the complete chronological
history merged from every station database the serial has occupied.  Each
entry is ``{"serial", "station", "device"|"number", "revision", "value",
"comment", "created_at"}`` -- the station, in-station number and station-local
revision as they were at calibration time.  Every successful serial submission
creates exactly one ``InstrumentEvent`` (and one station revision/version),
including an unchanged-value write-back; group restores of a bound slot are
attributed the same way.

The original station-scoped reads keep their exact meaning:
``GET /api/stations/east/revisions/<n>/`` still returns the group that was
calibrated at that revision, whose device ``7`` version holds the value the
instrument had then.  Reassigning east/7 to a replacement only changes the
current ``Device`` row and new revisions; it never rewrites old reversion
versions or ``InstrumentEvent`` rows, so the moved instrument's serial history
and the station+revision history agree about which physical instrument was
calibrated.

The end-to-end scenario (east 7 -> west free 8, west original 7 writing
throughout, east 7 filled by a replacement, stale old-number hints,
concurrent route reloads, exact-once verification of all three instruments)
is implemented in ``demo/instrument_acceptance.py`` and is covered by
``calibration/tests/test_instruments.py`` (SQLite and PostgreSQL).

Review (re-check) workflow
--------------------------

Quality reviewers re-check confirmed calibration groups without coupling
their data to the station databases.  Review is enabled per station at a
"start after this station-local revision" boundary (``0`` covers every
revision, including on an empty station)::

    POST /calibration/api/reviews/enable/
    {"station": "east", "start_after": 0, "database": "review_old"}

Afterwards every *successful* group submission creates exactly one review
item, identified by the pair ``(station, station-local revision number)``.
A group submission is one item, never one per device, and the item freezes
the whole group (devices, the values at confirmation time and the original
comment) in its snapshot: a claim returns the group as it was submitted,
not a device's current value.  Failed submissions create nothing.  Revisions
at or before the boundary never appear, and an item already recorded at a
later enablement is never duplicated.

Reviewer operations::

    GET  /calibration/api/reviews/pending/             # both stations
    GET  /calibration/api/reviews/pending/east/        # one station
    POST /calibration/api/reviews/east/3/claim/        # -> {"token": "...", ...}
    POST /calibration/api/reviews/east/3/close/
         {"token": "...", "verdict": "approved", "remark": "..."}
    GET  /calibration/api/reviews/east/3/              # item + closed verdict

* Concurrent claims of the same item leave exactly one winner; the losers
  get HTTP 409 ``review_conflict``.  Claimed and closed items leave the
  pending list and the same item can never be re-claimed.
* A claim does not expire; it stays claimable only by its token holder.
* Closing without a valid token (or with another station's token) is
  rejected with 403 ``invalid_token``; an unknown item is 404.
* Re-sending the *same* token with the *same* verdict and remark returns the
  original conclusion (``"replayed": true``) without adding an outcome row or
  changing the verdict; a different verdict/remark against a closed item is
  rejected with 409.  Verdicts are ``approved`` or ``returned``.
* Two stations may hold the same station-local number with different
  content; their items never merge and their tokens are not interchangeable.
* The pending query reconciles first: revisions confirmed before the query
  and never claimed during it cannot be missing.  Items changing during the
  query are reported in the state they had when read.

The review data lives in its own PostgreSQL databases (``ReviewConfig``,
``ReviewItem``, ``ReviewOutcome``), separate from the two station
calibration databases, which keep running untouched when the review
database is replaced.  ``ReviewRoute`` rows in the control database persist
the per-station routing.

Replacing the review database (review handover)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

While both stations keep accepting calibrations and reviewers keep
working, an administrator moves one station's review work to a new
PostgreSQL database::

    POST /calibration/api/reviews/handover/start/east/
    {"target": "review_new"}
    POST /calibration/api/reviews/routes/reload/      # fresh-process style

The procedure takes the per-station review fence (an advisory lock in the
separate review lock space, so calibration writes never block), reconciles
the source, copies every item with its state, token and frozen snapshot and
every conclusion verbatim, back-fills calibrations confirmed during the
window, verifies source and target, then publishes the durable route.  The
report's ``safe_to_shutdown`` is the signal that the old review database may
be stopped.  After it is stopped:

* credentials issued before the handover still settle their items on the
  new database (tokens are copied, not reissued);
* a claimed item can never be re-claimed by the new team;
* a pre-handover conclusion can be re-sent and returns the original result;
* ``GET`` by the original ``(station, revision)`` finds the same pending,
  claimed or closed state.

The end-to-end scenario (same-numbered different-content sheets per
station, one old-team claim held across the cut, continuous station writers
and quality client, physical stop of the old review PostgreSQL server,
post-shutdown token settlement and reconciliation) is implemented in
``demo/review_acceptance.py``; unit/HTTP/PostgreSQL coverage lives in
``calibration/tests/test_review.py``.  Management equivalents are
``calibration_review``, ``calibration_review_handover`` and
``calibration_review_reload_routes``.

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
* ``calibration_instrument register <serial> <station> <device> [--label L]
  [--value V]`` -- bind a factory serial to an existing slot (back-filling its
  history).
* ``calibration_instrument transfer <serial> <target-station> <target-device>
  [--comment C]`` -- move a registered instrument to a free slot.
* ``calibration_instrument show <serial>`` / ``calibration_instrument list`` --
  inspect the registry and merged serial history.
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
``demo/instrument_acceptance.py`` drives the factory-serial transfer scenario
(three instruments, two+ concurrent serial writers from independent client
threads/processes, stale old-number hints, route reloads) over HTTP and
verifies every acknowledged revision against each serial's merged history;
``calibration/tests/test_instruments.py`` covers registration back-fill,
occupied-target rejection, stale-hint routing, slot reassignment isolation,
exact-once history and concurrent transfers on both SQLite and PostgreSQL.
