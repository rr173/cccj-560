#!/usr/bin/env python3
"""End-to-end scale + RSS acceptance for the inspection endpoint.

Builds a ~100 MiB (decompressed) inspection ZIP with several good members and
one damaged tail member, starts the demo calibration service (Django dev
server, including its auto-reloader parent/child tree), seeds calibrations,
posts the package through ``CalibrationClient`` while sampling the summed RSS
of the service process tree, and checks:

* the shared device (good + damaged file) is ``evidence_incomplete``;
* the good-only device returns the correct calibration basis and over-limit
  statistics;
* the summed service-tree RSS peak increment stays within 64 MiB;
* the same process keeps serving a later legitimate submission.

Data is written under /tmp/inspect-accept (never inside this script's dir).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

sys.path.insert(0, "/workspace")

from calibration.client import CalibrationClient, ServiceError  # noqa: E402

DATA_DIR = Path(os.environ.get("INSPECT_ACCEPT_DIR", "/tmp/inspect-accept"))
ZIP_PATH = DATA_DIR / "inspection-100mib.zip"
SERVER_LOG = DATA_DIR / "server.log"
PORT = int(os.environ.get("INSPECT_PORT", "18080"))
BASE_URL = f"http://127.0.0.1:{PORT}/calibration/"
RSS_LIMIT_MIB = 64

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


# ---------------------------------------------------------------------------
# Package generation
# ---------------------------------------------------------------------------

def pack_records(records):
    return b"".join(struct.pack("<qqq", *record) for record in records)


def write_member(zf, name, magic_and_record_batches, compress=zipfile.ZIP_STORED):
    """Stream one member from an iterable of bytes chunks."""
    info = zipfile.ZipInfo(name)
    info.compress_type = compress
    with zf.open(info, "w") as out:
        for chunk in magic_and_record_batches:
            out.write(chunk)


def generate_package():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Record layout (sample ranges are disjoint per device across files so the
    # good files never introduce conflicting values):
    #   good-a.cal      device 7, samples 1..900000, value 1000
    #   good-b.cal      device 8, samples 1..900000, value 2000 with a few
    #                   controlled over-limit samples (+one duplicate)
    #   good-c.cal      devices 7/8 bulk filler in high sample ranges
    #   tail-damaged.cal device 7 many records then a 13-byte truncated record
    n_a = 900_000
    n_b = 900_000
    n_c = 2_300_000
    n_tail = 600_000

    over_spec = {
        3: (2020, 1),    # diff 20 > tolerance 10 -> earliest over sample 3
        7: (2150, 1),
        100: (2030, 1),
        5000: (2011, 1),
        8: (2010, 1),    # exactly tolerance -> NOT over
    }

    def batches_for_good_b():
        yield b"CAL2"
        batch = []
        for sample in range(1, n_b + 1):
            value = over_spec.get(sample, (2000, 0))[0]
            batch.append((8, sample, value))
            if sample == 3:
                # Duplicate same (device, sample, value) record.
                batch.append((8, sample, value))
            if len(batch) >= 20_000:
                yield pack_records(batch)
                batch.clear()
        if batch:
            yield pack_records(batch)

    def batches_for_good_c():
        yield b"CAL2"
        batch = []
        for i in range(n_c):
            if i % 2 == 0:
                device = 7
                sample = 1_000_000 + i // 2
                value = 1000
            else:
                device = 8
                sample = 1_500_000 + i // 2
                value = 2000
            batch.append((device, sample, value))
            if len(batch) >= 20_000:
                yield pack_records(batch)
                batch.clear()
        if batch:
            yield pack_records(batch)

    def batches_for_tail():
        yield b"CAL2"
        batch = []
        for i in range(n_tail):
            batch.append((7, 2_000_000 + i, 1000))
            if len(batch) >= 20_000:
                yield pack_records(batch)
                batch.clear()
        if batch:
            yield pack_records(batch)
        # Tail damage: 13 bytes of a partially written 24-byte record.
        yield b"\x01\x00\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x00"

    t0 = time.time()
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        write_member(zf, "good-a.cal", [b"CAL2", pack_records([(7, s, 1000) for s in range(1, n_a + 1)])])
        write_member(zf, "good-b.cal", batches_for_good_b())
        write_member(zf, "good-c.cal", batches_for_good_c())
        write_member(zf, "tail-damaged.cal", batches_for_tail())
    size = ZIP_PATH.stat().st_size

    # Decompressed size from the ZIP directory.
    with zipfile.ZipFile(ZIP_PATH) as zf:
        decompressed = sum(info.file_size for info in zf.infolist())
        names = zf.namelist()

    manifest = {
        "good-a.cal": [7],
        "good-b.cal": [8],
        "good-c.cal": [7, 8],
        "tail-damaged.cal": [7],
    }
    (DATA_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2))
    expectations = {
        "zip_bytes": size,
        "decompressed_bytes": decompressed,
        "decompressed_mib": round(decompressed / 1048576, 2),
        "members": names,
        "manifest": manifest,
        "device_shared": 7,
        "device_solo": 8,
        "solo_expected": {
            "calibration_revision": 1,
            "calibration_value": 2000,
            "tolerance": 10,
            "over_limit_sample_count": 4,
            "first_over_limit": {"sample": 3, "value": 2020},
        },
        "generation_seconds": round(time.time() - t0, 1),
    }
    (DATA_DIR / "expectations.json").write_text(json.dumps(expectations, indent=2))
    print(f"[gen] {ZIP_PATH}: zip={size/1048576:.1f} MiB "
          f"decompressed={decompressed/1048576:.2f} MiB in {expectations['generation_seconds']}s")
    if not (96 * 1024 * 1024 <= decompressed <= 112 * 1024 * 1024):
        raise SystemExit(f"Decompressed size {decompressed} outside 96..112 MiB")
    return expectations


# ---------------------------------------------------------------------------
# Process-tree RSS sampling
# ---------------------------------------------------------------------------

class TreeRssSampler(threading.Thread):
    def __init__(self, root_pid, interval=0.02):
        super().__init__(daemon=True)
        self.root_pid = root_pid
        self.interval = interval
        self.samples: list[tuple[float, int, dict[int, int]]] = []
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.is_set():
            tree = self._process_tree_rss()
            total = sum(tree.values())
            self.samples.append((time.monotonic(), total, dict(tree)))
            self._stop_event.wait(self.interval)

    def _all_processes(self):
        procs = {}
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                with open(f"/proc/{pid}/stat", "rb") as fh:
                    stat = fh.read()
                # comm is wrapped in parentheses and may contain spaces.
                close = stat.rfind(b")")
                fields = stat[close + 2:].split()
                ppid = int(fields[1])  # field 4 overall -> index 1 after comm
                rss_pages = int(fields[21])  # field 24 overall -> index 21
                procs[pid] = (ppid, rss_pages * PAGE_SIZE)
            except (FileNotFoundError, ProcessLookupError, IndexError, ValueError, PermissionError):
                continue
        return procs

    def _process_tree_rss(self):
        procs = self._all_processes()
        children: dict[int, list[int]] = {}
        for pid, (ppid, _rss) in procs.items():
            children.setdefault(ppid, []).append(pid)
        tree_rss: dict[int, int] = {}

        def walk(pid):
            if pid in tree_rss:
                return tree_rss[pid]
            rss = procs.get(pid, (None, 0))[1]
            total = rss
            for child in children.get(pid, []):
                total += walk(child)
            tree_rss[pid] = total
            return total

        walk(self.root_pid)
        # Return per-process RSS for the whole rooted tree (not collapsed).
        result = {}

        def collect(pid):
            if pid in procs:
                result[pid] = procs[pid][1]
            for child in children.get(pid, []):
                collect(child)

        collect(self.root_pid)
        return result


def wait_for_server(client, timeout=40):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            status, payload = client._request("GET", "healthz/")
            if status == 200 and payload.get("ready"):
                return
            last = payload
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    raise RuntimeError(f"Server did not become ready: {last!r}")


def start_server():
    log_handle = open(SERVER_LOG, "wb")
    proc = subprocess.Popen(
        [sys.executable, "/workspace/demo/manage.py", "runserver",
         f"127.0.0.1:{PORT}"],
        cwd="/workspace/demo",
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, log_handle


def stop_server(proc, log_handle):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.wait(timeout=10)
    except ProcessLookupError:
        pass
    finally:
        log_handle.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--regen", action="store_true", help="regenerate the package")
    parser.add_argument("--no-server", action="store_true", help="assume a server is already up")
    args = parser.parse_args()

    if args.regen or not ZIP_PATH.exists():
        expectations = generate_package()
    else:
        expectations = json.loads((DATA_DIR / "expectations.json").read_text())
        print(f"[gen] reusing {ZIP_PATH} ({expectations['decompressed_mib']} MiB)")
    manifest = expectations["manifest"]

    client = CalibrationClient(BASE_URL, timeout=600)
    proc = log_handle = None
    sampler = None
    try:
        if not args.no_server:
            proc, log_handle = start_server()
            sampler = TreeRssSampler(proc.pid)
            sampler.start()
            wait_for_server(client)
            print(f"[server] ready on {BASE_URL} (root pid {proc.pid})")

            # Fresh demo databases: seed the acceptance calibrations.
            rev = client.commit("east", {7: 1000, 8: 2000}, comment="scale acceptance seed")
            print(f"[seed] east revision {rev}")
            time.sleep(2.0)  # idle baseline window
        else:
            sampler = TreeRssSampler(os.getpid())
            sampler.start()
            time.sleep(1.0)

        # Idle baseline: median summed tree RSS over the last idle second.
        now = time.monotonic()
        idle = [total / 1048576 for ts, total, _ in sampler.samples if now - ts > 1.0]
        baseline_mib = sorted(idle)[len(idle) // 2] if idle else 0.0
        print(f"[rss] idle baseline tree RSS: {baseline_mib:.1f} MiB "
              f"({len(idle)} samples)")

        t_start = time.monotonic()
        wall0 = time.time()
        try:
            report = client.verify_inspection(
                "east", 1, 10, manifest, str(ZIP_PATH),
                package_name="inspection.zip", timeout=600,
            )
        except ServiceError as exc:
            print("[fail] inspection HTTP error:", exc.status, json.dumps(exc.payload, ensure_ascii=False)[:2000])
            if SERVER_LOG.exists():
                print(SERVER_LOG.read_text(errors="replace")[-4000:])
            raise
        wall = time.time() - wall0
        t_end = time.monotonic()
        print(f"[request] upload+response in {wall:.1f}s")

        window = [
            (ts, total / 1048576)
            for ts, total, _ in sampler.samples
            if t_start - 0.5 <= ts <= t_end + 0.5
        ]
        peak_mib = max(total for _, total in window) if window else baseline_mib
        peak_delta = peak_mib - baseline_mib
        print(f"[rss] peak tree RSS during request: {peak_mib:.1f} MiB; "
              f"peak increment: {peak_delta:.1f} MiB (limit {RSS_LIMIT_MIB})")

        # Per-process peak contribution for diagnostics.
        pid_peaks: dict[int, int] = {}
        for _ts, _total, per_proc in sampler.samples:
            for pid, rss in per_proc.items():
                pid_peaks[pid] = max(pid_peaks.get(pid, 0), rss)
        for pid, rss in sorted(pid_peaks.items(), key=lambda kv: -kv[1])[:6]:
            print(f"[rss]   pid {pid}: peak {rss / 1048576:.1f} MiB")

        (DATA_DIR / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))

        # ---- behavioural assertions -------------------------------------
        by_device = {d["device"]: d for d in report["devices"]}
        shared = by_device[expectations["device_shared"]]
        solo = by_device[expectations["device_solo"]]
        print("[result] shared device 7:", json.dumps(shared, ensure_ascii=False))
        print("[result] solo device 8:", json.dumps(solo, ensure_ascii=False))
        print("[result] files:", json.dumps(report["files"], ensure_ascii=False)[:1200])
        print("[result] summary:", json.dumps(report["summary"]))

        assert shared["status"] == "evidence_incomplete", shared
        assert "invalid_file" in shared["reasons"], shared
        tail = next(f for f in report["files"] if f["name"] == "tail-damaged.cal")
        assert tail["status"] == "error" and tail["error"] == "truncated_record", tail
        assert any(fe.get("name") == "tail-damaged.cal" for fe in shared["file_errors"]), shared

        expected = expectations["solo_expected"]
        assert solo["status"] == "verified", solo
        for key, value in expected.items():
            assert solo.get(key) == value, (key, solo.get(key), value)

        assert peak_delta <= RSS_LIMIT_MIB, f"RSS increment {peak_delta:.1f} MiB > 64"

        # Same process must keep serving later legitimate submissions.
        small_manifest = {"after.cal": [8]}
        small_zip = zipfile_bytes({
            "after.cal": b"CAL2" + struct.pack("<qqq", 8, 1, 2000),
            "bad.cal": b"NOPE" + struct.pack("<qqq", 7, 1, 1),
        })
        # manifest only lists after.cal -> bad.cal would be an extra file and
        # reject the package; instead make the bad member manifest-listed.
        small_manifest = {"after.cal": [8], "bad.cal": [7]}
        small_zip = zipfile_bytes({
            "after.cal": b"CAL2" + struct.pack("<qqq", 8, 1, 2000),
            "bad.cal": b"NOPE" + struct.pack("<qqq", 7, 1, 1),
        })
        follow = client.verify_inspection("east", 1, 10, small_manifest, small_zip)
        assert follow["devices"][0]["status"] in ("verified", "evidence_incomplete")
        follow_by = {d["device"]: d for d in follow["devices"]}
        assert follow_by[8]["status"] == "verified", follow
        assert follow_by[7]["status"] == "evidence_incomplete", follow
        print("[follow-up] same process handled a second package with a bad file OK")

        print("\nACCEPTANCE PASS: behaviour + RSS budget satisfied")
        (DATA_DIR / "rss_result.json").write_text(json.dumps({
            "baseline_mib": round(baseline_mib, 2),
            "peak_mib": round(peak_mib, 2),
            "peak_delta_mib": round(peak_delta, 2),
            "wall_seconds": round(wall, 1),
        }, indent=2))
    except AssertionError as exc:
        print("\nACCEPTANCE FAIL:", exc)
        if SERVER_LOG.exists():
            print("---- server log tail ----")
            print(SERVER_LOG.read_text(errors="replace")[-6000:])
        raise
    finally:
        if sampler is not None:
            sampler.stop()
            sampler.join(timeout=2)
        if proc is not None:
            stop_server(proc, log_handle)


def zipfile_bytes(members):
    import io
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


if __name__ == "__main__":
    main()
