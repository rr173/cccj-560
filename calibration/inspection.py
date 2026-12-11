"""Inspection verification entry point.

A patrol inspection package is a ZIP archive of ``.cal`` collector files.
Each ``.cal`` member starts with the ``CAL2`` magic followed by a sequence of
fixed-width records, each containing three little-endian signed 64-bit
integers: ``(device_number, sample_number, measured_value)``.

The inspection manifest is submitted *independently* of the archive.  It lists
the expected file names and the device numbers each file is responsible for.
Because the manifest is independent, a file that cannot be read at all still
tells us which devices lose their evidence.

The verification rules implemented here are:

* The calibration basis for a device is the latest station revision with a
  station-local number at or below the supplied cutoff that records a version
  for that device.  A submission that writes the same value back still creates
  such a revision and therefore counts.
* A measured sample is over limit exactly when
  ``abs(measured - calibration) > tolerance`` (strictly greater).
* Same ``(device, sample, value)`` records are de-duplicated.  Different values
  for the same ``(device, sample)`` across records that passed the per-file
  format checks make the device ``evidence_incomplete`` and report the
  conflicting sample plus the involved files.
* Bad magic, truncated records and member checksum failures are reported per
  file and never block unaffected devices.
* An unreadable archive, archive members absent from the manifest, or duplicate
  member names reject the *whole* package before any device result is produced.

Memory discipline
-----------------

The acceptance package expands to roughly 100 MiB (millions of records).  The
parser therefore never materialises a file or the record set in Python
memory: members are read through fixed-size reads and records are streamed into
a per-request file-backed SQLite database.  All de-duplication, conflict and
over-limit aggregation is performed by SQL over bounded cursors.  The only
in-memory state is the manifest, the per-file report and the small set of
manifest devices.
"""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import tempfile
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from typing import Any, BinaryIO, Iterable

from django.contrib.contenttypes.models import ContentType
from reversion.models import Version

from calibration.models import Device, StationRevision

# NOTE: ``calibration.service`` is imported lazily inside
# :func:`_calibration_basis` to avoid an import cycle: ``service`` re-exports
# this module's public entry point at the bottom of its own module.

MAGIC = b"CAL2"
RECORD_SIZE = 24
RECORD_STRUCT = struct.Struct("<qqq")
READ_CHUNK = 1 << 20
INSERT_BATCH = 10_000

# Per-file error codes surfaced in the report.
ERR_BAD_MAGIC = "bad_magic"
ERR_TRUNCATED = "truncated_record"
ERR_CHECKSUM = "member_checksum_failed"
ERR_UNEXPECTED_DEVICE = "unexpected_device"
ERR_INVALID_RECORD = "invalid_record"
ERR_MISSING = "missing_file"

# Device outcome codes.
STATUS_VERIFIED = "verified"
STATUS_NO_CALIBRATION = "no_calibration_basis"
STATUS_INCOMPLETE = "evidence_incomplete"

REASON_MISSING_FILE = "missing_file"
REASON_INVALID_FILE = "invalid_file"
REASON_CONFLICT = "conflicting_values"
REASON_NO_SAMPLES = "no_samples"
REASON_NO_CALIBRATION = "no_calibration"


class InspectionError(Exception):
    """Base class for inspection request problems."""


class InvalidInspectionRequest(InspectionError):
    """The parameters or manifest are malformed (HTTP 400)."""


class InspectionRejected(InspectionError):
    """The whole package must be rejected (HTTP 4xx).

    Carries the stable ``error`` code and optional detail payload merged into
    the JSON error response.
    """

    def __init__(self, code, message, status=400, **extra):
        self.code = code
        self.status = status
        self.message = message
        self.extra = extra
        super().__init__(message)

    def as_dict(self):
        payload = {"error": self.code, "message": self.message}
        payload.update(self.extra)
        return payload


# ---------------------------------------------------------------------------
# Manifest and parameter parsing
# ---------------------------------------------------------------------------

_NAME_KEYS = ("name", "filename", "file_name", "path", "arcname", "file")
_DEVICE_KEYS = (
    "devices",
    "device_numbers",
    "device_ids",
    "device_list",
    "device",
    "numbers",
)


def parse_integer(value, *, name, minimum=None, non_negative=False):
    """Coerce a JSON/form scalar to a Python ``int``.

    Accepts real integers, integral floats and decimal strings.  Booleans are
    rejected so that ``true`` cannot silently become revision ``1``.
    """
    if isinstance(value, bool):
        raise InvalidInspectionRequest(f"'{name}' must be an integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str):
        try:
            number = int(value.strip())
        except ValueError:
            raise InvalidInspectionRequest(
                f"'{name}' must be an integer: {value!r}"
            ) from None
    else:
        raise InvalidInspectionRequest(f"'{name}' must be an integer")
    if non_negative and number < 0:
        raise InvalidInspectionRequest(f"'{name}' must be a non-negative integer")
    if minimum is not None and number < minimum:
        raise InvalidInspectionRequest(f"'{name}' must be at least {minimum}")
    return number


def _device_id(raw):
    if isinstance(raw, bool):
        raise InvalidInspectionRequest("Manifest device numbers must be integers")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError:
            raise InvalidInspectionRequest(
                f"Manifest device number must be an integer: {raw!r}"
            ) from None
    if isinstance(raw, dict):
        for key in ("device", "number", "id", "device_number"):
            if key in raw:
                return _device_id(raw[key])
    raise InvalidInspectionRequest(f"Manifest device entry is not a device number: {raw!r}")


def _manifest_entry(raw):
    if isinstance(raw, dict):
        name = None
        for key in _NAME_KEYS:
            if key in raw and raw[key] is not None:
                name = raw[key]
                break
        devices_raw = None
        for key in _DEVICE_KEYS:
            if key in raw and raw[key] is not None:
                devices_raw = raw[key]
                break
        if name is None or devices_raw is None:
            raise InvalidInspectionRequest(
                "Each manifest entry needs a file name and a 'devices' list"
            )
        if isinstance(devices_raw, (int, str, float)) and not isinstance(
            devices_raw, bool
        ):
            devices_raw = [devices_raw]
        if not isinstance(devices_raw, (list, tuple)):
            raise InvalidInspectionRequest(
                f"Manifest entry for {name!r} has a device list that is not an array"
            )
        return str(name), [_device_id(item) for item in devices_raw]
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        name, devices_raw = raw
        if isinstance(devices_raw, (int, str)):
            devices_raw = [devices_raw]
        return str(name), [_device_id(item) for item in devices_raw]
    raise InvalidInspectionRequest(f"Unrecognised manifest entry: {raw!r}")


def normalize_manifest(manifest: Any) -> list[tuple[str, list[int]]]:
    """Normalise any supported manifest shape to ``[(file_name, [devices])]``.

    Supported shapes:

    * ``{"a.cal": [1, 2], "b.cal": [3]}`` (file name -> device numbers)
    * ``[{"name": "a.cal", "devices": [1, 2]}, ...]``
    * ``{"files": [{"name": "a.cal", "devices": [1, 2]}]}``
    * A JSON string encoding any of the above.
    """
    if isinstance(manifest, str):
        try:
            manifest = json.loads(manifest)
        except json.JSONDecodeError as exc:
            raise InvalidInspectionRequest(
                f"Manifest is not valid JSON: {exc.msg}"
            ) from None
    if manifest is None:
        raise InvalidInspectionRequest("'manifest' is required")

    entries: list[tuple[str, list[int]]] = []
    if isinstance(manifest, dict):
        if isinstance(manifest.get("files"), list):
            entries = [_manifest_entry(item) for item in manifest["files"]]
        else:
            for name, devices in manifest.items():
                entries.append(_manifest_entry({"name": str(name), "devices": devices}))
    elif isinstance(manifest, list):
        entries = [_manifest_entry(item) for item in manifest]
    else:
        raise InvalidInspectionRequest("Manifest must be an object or a list")

    if not entries:
        raise InvalidInspectionRequest("Manifest must list at least one file")

    normalized: list[tuple[str, list[int]]] = []
    seen_names: set[str] = set()
    for name, devices in entries:
        if not name:
            raise InvalidInspectionRequest("Manifest contains an empty file name")
        if not name.lower().endswith(".cal"):
            raise InvalidInspectionRequest(
                f"Manifest file {name!r} must end with .cal"
            )
        if name in seen_names:
            raise InvalidInspectionRequest(f"Manifest lists file {name!r} more than once")
        seen_names.add(name)
        # Preserve assignment order but drop accidental duplicates.
        unique_devices: list[int] = []
        for device in devices:
            if device not in unique_devices:
                unique_devices.append(device)
        if not unique_devices:
            raise InvalidInspectionRequest(
                f"Manifest file {name!r} must assign at least one device"
            )
        normalized.append((name, unique_devices))
    return normalized


# ---------------------------------------------------------------------------
# ZIP / CAL2 streaming
# ---------------------------------------------------------------------------


@dataclass
class FileReport:
    name: str
    status: str = "ok"  # ok | error | missing
    error: str | None = None
    message: str | None = None
    records: int = 0
    unexpected_devices: list[int] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "error": self.error,
            "message": self.message,
            "records": self.records,
            "unexpected_devices": self.unexpected_devices or [],
        }


class _MemberFormatError(Exception):
    """A member failed a semantic format check (bad record / truncation)."""

    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(message)


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read up to ``size`` bytes, returning a short final chunk at EOF."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _iter_records(stream: BinaryIO):
    """Yield ``(device, sample, value)`` records from a CAL2 body stream.

    Reads the member in large chunks and unpacks complete 24-byte records in
    bulk, keeping only a sub-record tail between chunks.  At clean EOF any
    leftover 1..23 bytes means a truncated final record and raises
    :class:`_MemberFormatError`.
    """
    leftover = b""
    unpack = RECORD_STRUCT.iter_unpack
    while True:
        chunk = stream.read(READ_CHUNK)
        if not chunk:
            break
        data = leftover + chunk
        complete = len(data) - (len(data) % RECORD_SIZE)
        if complete:
            yield from unpack(data[:complete])
        leftover = data[complete:]
    if leftover:
        raise _MemberFormatError(
            ERR_TRUNCATED,
            f"Truncated record: {len(leftover)} trailing byte(s), "
            f"expected {RECORD_SIZE}",
        )


def _open_zip(package: BinaryIO | str | os.PathLike[str]) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(package)  # type: ignore[arg-type]
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        raise InspectionRejected(
            "archive_unreadable",
            "Uploaded package is not a readable ZIP archive: " + str(exc),
        ) from None


def _validate_archive_members(
    zf: zipfile.ZipFile, manifest_names: list[str]
) -> list[zipfile.ZipInfo]:
    """Whole-package gates: duplicate members and out-of-manifest files."""
    infos = zf.infolist()
    names = [info.filename for info in infos]
    duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
    if duplicates:
        raise InspectionRejected(
            "duplicate_members",
            "ZIP archive contains duplicate member names: " + ", ".join(duplicates),
            duplicates=duplicates,
        )
    manifest_set = set(manifest_names)
    # Directory entries (names ending in "/") are not collector files.
    members = [name for name in names if not name.endswith("/")]
    extra = sorted(name for name in members if name not in manifest_set)
    if extra:
        raise InspectionRejected(
            "unexpected_files",
            "ZIP archive contains files not listed in the manifest: " + ", ".join(extra),
            files=extra,
        )
    return infos


def _parse_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    assigned: set[int],
    conn: sqlite3.Connection,
    file_id: int,
) -> FileReport:
    """Stream one ``.cal`` member into the record table.

    Returns the per-file report.  Every failure is contained here so one bad
    member never stops the rest of the package.
    """
    report = FileReport(name=info.filename)
    batch: list[tuple[int, int, int, int]] = []
    unexpected: list[int] = []

    def flush() -> None:
        if batch:
            conn.executemany(
                "INSERT INTO rec (file_id, device, sample, value) "
                "VALUES (?, ?, ?, ?)",
                batch,
            )
            batch.clear()

    try:
        with zf.open(info) as stream:
            magic = _read_exact(stream, len(MAGIC))
            if magic != MAGIC:
                report.status = "error"
                report.error = ERR_BAD_MAGIC
                report.message = (
                    f"Expected magic {MAGIC!r}, got {magic[:4]!r}"
                    if magic
                    else "Member is empty or too short for the CAL2 magic"
                )
                return report

            for device, sample, value in _iter_records(stream):
                if sample <= 0:
                    raise _MemberFormatError(
                        ERR_INVALID_RECORD, f"Sample number must be positive, got {sample}"
                    )
                report.records += 1
                if device not in assigned and device not in unexpected:
                    unexpected.append(device)
                batch.append((file_id, device, sample, value))
                if len(batch) >= INSERT_BATCH:
                    flush()
    except _MemberFormatError as exc:
        report.status = "error"
        report.error = exc.code
        report.message = exc.message
        batch.clear()  # partial rows are filtered out by file id later
        return report
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, struct.error) as exc:
        report.status = "error"
        report.error = ERR_CHECKSUM
        report.message = f"Member integrity check failed: {type(exc).__name__}: {exc}"
        batch.clear()  # partial rows are filtered out by file id later
        return report

    flush()

    if unexpected:
        report.unexpected_devices = sorted(unexpected)
        if report.status == "ok":
            report.status = "error"
            report.error = ERR_UNEXPECTED_DEVICE
            report.message = (
                "File contains device numbers it is not responsible for: "
                + ", ".join(map(str, report.unexpected_devices))
            )
    return report


# ---------------------------------------------------------------------------
# Calibration basis
# ---------------------------------------------------------------------------


def _calibration_basis(
    station: str, devices: Iterable[int], cutoff: int
) -> dict[int, tuple[int, int]]:
    """Map each device to ``(station_revision_number, calibration_value)``.

    The basis is the latest station revision ``<= cutoff`` that contains a
    version of the device.  A same-value write-back is a real group submission
    with a Version row, so it is selected exactly like any other calibration.
    """
    from calibration import service

    db = service._station_db(station)
    if not StationRevision.objects.using(db).filter(
        station=station, number=cutoff
    ).exists():
        raise service.UnknownRevision(f"Station {station} has no revision {cutoff}")
    content_type = ContentType.objects.db_manager(db).get_for_model(Device)
    basis: dict[int, tuple[int, int]] = {}
    for device in devices:
        key = Device.make_key(station, device)
        version = (
            Version.objects.using(db)
            .filter(
                content_type_id=content_type.pk,
                object_id=key,
                revision__calibration_station_revision__station=station,
                revision__calibration_station_revision__number__lte=cutoff,
            )
            .order_by("-revision__calibration_station_revision__number")
            .select_related("revision__calibration_station_revision")
            .first()
        )
        if version is None:
            continue
        station_revision = version.revision.calibration_station_revision
        try:
            value = int(version.field_dict["value"])
        except (KeyError, TypeError, ValueError):  # pragma: no cover - defensive
            continue
        basis[device] = (station_revision.number, value)
    return basis


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _build_record_store() -> tuple[sqlite3.Connection, str]:
    fd, path = tempfile.mkstemp(prefix="cal-inspect-", suffix=".sqlite3")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute("PRAGMA mmap_size=0")
    conn.execute("PRAGMA cache_size=-8192")  # ~8 MiB page cache cap
    conn.execute(
        "CREATE TABLE rec ("
        "file_id INTEGER NOT NULL, device INTEGER NOT NULL, "
        "sample INTEGER NOT NULL, value INTEGER NOT NULL)"
    )
    return conn, path


def _aggregate(
    conn: sqlite3.Connection,
    basis: dict[int, tuple[int, int]],
    tolerance: int,
) -> tuple[set[int], dict[int, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
    """Return ``(seen_devices, conflicts_by_device, over_limit_stats)``.

    Rows belonging to files that failed their per-file checks have already been
    removed, so the record table contains exactly the participating records.
    De-duplication, conflict detection and threshold aggregation all run in
    SQL over the covering ``(device, sample, value)`` index; only the small
    conflict result sets and one stats row per calibrated device cross into
    Python.
    """
    conn.execute(
        "CREATE INDEX idx_rec_device_sample_value ON rec(device, sample, value)"
    )
    conn.commit()

    seen_devices = {row[0] for row in conn.execute("SELECT DISTINCT device FROM rec")}

    # Conflicting (device, sample) pairs: more than one distinct value among
    # the records that passed the per-file checks.
    conflict_pairs = list(
        conn.execute(
            "SELECT device, sample FROM rec "
            "GROUP BY device, sample HAVING COUNT(DISTINCT value) > 1"
        )
    )
    conflicts_by_device: dict[int, list[dict[str, Any]]] = {}
    for device, sample in sorted(conflict_pairs):
        value_rows = conn.execute(
            "SELECT value, GROUP_CONCAT(DISTINCT file_id) FROM rec "
            "WHERE device = ? AND sample = ? GROUP BY value ORDER BY value",
            (device, sample),
        ).fetchall()
        value_to_file_ids: dict[int, set[int]] = {}
        for value, file_ids_csv in value_rows:
            ids = {int(fid) for fid in (file_ids_csv or "").split(",") if fid}
            value_to_file_ids[int(value)] = ids
        involved = sorted({fid for ids in value_to_file_ids.values() for fid in ids})
        conflicts_by_device.setdefault(device, []).append(
            {
                "sample": sample,
                "values": sorted(value_to_file_ids),
                "file_ids": involved,
            }
        )

    # Threshold statistics are computed per manifest device through the
    # covering index.  A device with conflicts is reported incomplete and
    # needs no limit conclusion; every other device has exactly one distinct
    # value per sample, so COUNT(DISTINCT sample) implements record de-dup.
    stats: dict[int, dict[str, Any]] = {}
    for device, (_revision, calibration_value) in basis.items():
        if device in conflicts_by_device:
            continue
        over_count = conn.execute(
            "SELECT COUNT(DISTINCT sample) FROM rec "
            "WHERE device = ? AND ABS(value - ?) > ?",
            (device, calibration_value, tolerance),
        ).fetchone()[0]
        over_count = int(over_count or 0)
        if over_count == 0:
            stats[device] = {
                "over_limit_sample_count": 0,
                "first_sample": None,
                "first_value": None,
            }
            continue
        earliest = conn.execute(
            "SELECT sample, MIN(value) FROM rec "
            "WHERE device = ? AND ABS(value - ?) > ? "
            "GROUP BY sample ORDER BY sample ASC LIMIT 1",
            (device, calibration_value, tolerance),
        ).fetchone()
        stats[device] = {
            "over_limit_sample_count": over_count,
            "first_sample": int(earliest[0]),
            "first_value": int(earliest[1]),
        }

    return seen_devices, conflicts_by_device, stats


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def verify_inspection(
    station: str,
    cutoff_revision: int,
    tolerance: int,
    manifest: Any,
    package: BinaryIO | str | os.PathLike[str],
) -> dict[str, Any]:
    """Verify one patrol inspection package against a calibration cutoff.

    Parameters
    ----------
    station:
        Station name (must be routable in the calibration service).
    cutoff_revision:
        Existing station-local revision number; only revisions ``<=`` it are
        used as the calibration basis.
    tolerance:
        Non-negative integer absolute tolerance.
        ``|measured - calibrated|`` strictly greater than it is over limit.
    manifest:
        The collection manifest in any shape accepted by
        :func:`normalize_manifest` (file name -> device numbers, or a list of
        entries).
    package:
        A seekable binary file object positioned at the ZIP start, or a path
        to the ZIP file.

    Returns a JSON-serialisable report with per-file and per-device results.
    Raises :class:`InspectionRejected` for whole-package rejection and
    :class:`service.UnknownStation` / :class:`service.UnknownRevision` for
    lookup failures.
    """
    if not isinstance(station, str) or not station:
        raise InvalidInspectionRequest("'station' is required")
    cutoff = parse_integer(cutoff_revision, name="revision", minimum=1)
    tol = parse_integer(tolerance, name="tolerance", non_negative=True)
    manifest_entries = normalize_manifest(manifest)
    manifest_names = [name for name, _ in manifest_entries]
    assignments = {name: tuple(devices) for name, devices in manifest_entries}
    manifest_devices = sorted(
        {device for devices in assignments.values() for device in devices}
    )

    zf = _open_zip(package)
    store_path: str | None = None
    conn: sqlite3.Connection | None = None
    file_reports: list[FileReport] = []
    try:
        infos = _validate_archive_members(zf, manifest_names)
        info_by_name = {
            info.filename: info
            for info in infos
            if not info.filename.endswith("/")
        }

        conn, store_path = _build_record_store()
        for file_id, name in enumerate(manifest_names):
            info = info_by_name.get(name)
            if info is None:
                file_reports.append(
                    FileReport(
                        name=name,
                        status="missing",
                        error=ERR_MISSING,
                        message="Manifest file is absent from the submitted ZIP archive",
                    )
                )
                continue
            file_reports.append(
                _parse_member(zf, info, set(assignments[name]), conn, file_id)
            )
        conn.commit()

        ok_ids = [idx for idx, report in enumerate(file_reports) if report.status == "ok"]
        # Discard every record coming from a missing/invalid file.  The device
        # gating below already marks the assigned devices incomplete; the rows
        # must not participate in de-duplication, conflict or limit checks.
        if ok_ids:
            keep = ",".join(str(file_id) for file_id in ok_ids)
            conn.execute(f"DELETE FROM rec WHERE file_id NOT IN ({keep})")
        else:
            conn.execute("DELETE FROM rec")
        conn.commit()

        basis = _calibration_basis(station, manifest_devices, cutoff)
        seen_devices, conflicts_by_device, over_stats = _aggregate(conn, basis, tol)

        # Resolve conflict file ids to file names now that reports exist.
        for conflicts in conflicts_by_device.values():
            for conflict in conflicts:
                conflict["files"] = [file_reports[fid].name for fid in conflict.pop("file_ids")]

        # Devices blocked by a manifest file that is missing or invalid.
        blockers: dict[int, list[FileReport]] = {}
        for report in file_reports:
            if report.status == "ok":
                continue
            for device in assignments[report.name]:
                blockers.setdefault(device, []).append(report)

        device_entries: dict[int, dict[str, Any]] = {}
        counts = {
            STATUS_VERIFIED: 0,
            STATUS_NO_CALIBRATION: 0,
            STATUS_INCOMPLETE: 0,
        }
        for device in manifest_devices:
            entry: dict[str, Any] = {"device": device}
            device_blockers = blockers.get(device, [])
            device_conflicts = conflicts_by_device.get(device, [])

            if device_blockers or device_conflicts:
                entry["status"] = STATUS_INCOMPLETE
                counts[STATUS_INCOMPLETE] += 1
                reasons: list[str] = []
                file_errors: list[dict[str, Any]] = []
                affected: set[str] = set()
                for report in device_blockers:
                    affected.add(report.name)
                    if report.status == "missing":
                        reasons.append(REASON_MISSING_FILE)
                        file_errors.append(
                            {"name": report.name, "status": "missing", "error": ERR_MISSING}
                        )
                    else:
                        reasons.append(REASON_INVALID_FILE)
                        file_errors.append(
                            {
                                "name": report.name,
                                "status": report.status,
                                "error": report.error,
                                "message": report.message,
                            }
                        )
                if device_conflicts:
                    reasons.append(REASON_CONFLICT)
                    entry["conflicts"] = device_conflicts
                    for conflict in device_conflicts:
                        affected.update(conflict["files"])
                entry["reasons"] = list(dict.fromkeys(reasons))
                entry["affected_files"] = sorted(affected)
                entry["file_errors"] = file_errors
                device_entries[device] = entry
                continue

            if device not in seen_devices:
                entry["status"] = STATUS_INCOMPLETE
                counts[STATUS_INCOMPLETE] += 1
                entry["reasons"] = [REASON_NO_SAMPLES]
                entry["affected_files"] = [
                    name
                    for name, devices in assignments.items()
                    if device in devices
                ]
                device_entries[device] = entry
                continue

            calibration = basis.get(device)
            if calibration is None:
                entry["status"] = STATUS_NO_CALIBRATION
                counts[STATUS_NO_CALIBRATION] += 1
                entry["reasons"] = [REASON_NO_CALIBRATION]
                device_entries[device] = entry
                continue

            revision_number, calibration_value = calibration
            state = over_stats.get(
                device,
                {
                    "over_limit_sample_count": 0,
                    "first_sample": None,
                    "first_value": None,
                },
            )
            entry["status"] = STATUS_VERIFIED
            counts[STATUS_VERIFIED] += 1
            entry["calibration_revision"] = revision_number
            entry["calibration_value"] = calibration_value
            entry["tolerance"] = tol
            entry["over_limit_sample_count"] = state["over_limit_sample_count"]
            if state["first_sample"] is None:
                entry["first_over_limit"] = None
            else:
                entry["first_over_limit"] = {
                    "sample": state["first_sample"],
                    "value": state["first_value"],
                }
            device_entries[device] = entry

        devices_report = [device_entries[device] for device in manifest_devices]
        return {
            "station": station,
            "cutoff_revision": cutoff,
            "tolerance": tol,
            "status": "completed",
            "manifest": [
                {"name": name, "devices": list(devices)}
                for name, devices in manifest_entries
            ],
            "files": [report.as_dict() for report in file_reports],
            "devices": devices_report,
            "summary": {
                "manifest_files": len(manifest_entries),
                "files_ok": sum(1 for r in file_reports if r.status == "ok"),
                "files_error": sum(1 for r in file_reports if r.status == "error"),
                "files_missing": sum(1 for r in file_reports if r.status == "missing"),
                "devices_total": len(manifest_devices),
                STATUS_VERIFIED: counts[STATUS_VERIFIED],
                STATUS_NO_CALIBRATION: counts[STATUS_NO_CALIBRATION],
                STATUS_INCOMPLETE: counts[STATUS_INCOMPLETE],
            },
        }
    finally:
        if conn is not None:
            conn.close()
        if store_path:
            try:
                os.unlink(store_path)
            except OSError:
                pass
        zf.close()


# Short aliases for in-process callers.
verify = verify_inspection
inspect = verify_inspection
run_inspection = verify_inspection
check_inspection = verify_inspection
inspect_package = verify_inspection
