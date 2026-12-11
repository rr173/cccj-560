#!/usr/bin/env python3
"""Stage-by-stage timing of the inspection pipeline on the scale package."""
import json
import os
import sys
import time
import zipfile

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/demo")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")

import django  # noqa: E402

django.setup()

from calibration import inspection  # noqa: E402

DATA = "/tmp/inspect-accept"
manifest = json.loads(open(f"{DATA}/manifest.json").read())
manifest_entries = inspection.normalize_manifest(manifest)
manifest_names = [n for n, _ in manifest_entries]
assignments = {n: tuple(d) for n, d in manifest_entries}
manifest_devices = sorted({d for ds in assignments.values() for d in ds})

t = time.perf_counter()
fh = open(f"{DATA}/inspection-100mib.zip", "rb")
zf = zipfile.ZipFile(fh)
infos = inspection._validate_archive_members(zf, manifest_names)
info_by_name = {i.filename: i for i in infos if not i.filename.endswith("/")}
print(f"open+validate zip: {time.perf_counter() - t:.2f}s")

conn, path = inspection._build_record_store()
t = time.perf_counter()
reports = []
for file_id, name in enumerate(manifest_names):
    ts = time.perf_counter()
    rep = inspection._parse_member(zf, info_by_name[name], set(assignments[name]), conn, file_id)
    reports.append(rep)
    print(f"  parse {name}: {time.perf_counter() - ts:.2f}s status={rep.status} "
          f"records={rep.records} err={rep.error}")
conn.commit()
print(f"parse all + commit: {time.perf_counter() - t:.2f}s")

ok_ids = [i for i, r in enumerate(reports) if r.status == "ok"]
t = time.perf_counter()
keep = ",".join(map(str, ok_ids))
conn.execute(f"DELETE FROM rec WHERE file_id NOT IN ({keep})")
conn.commit()
print(f"delete invalid rows: {time.perf_counter() - t:.2f}s")

t = time.perf_counter()
basis = inspection._calibration_basis("east", manifest_devices, 1)
print(f"calibration basis: {time.perf_counter() - t:.2f}s -> {basis}")

t = time.perf_counter()
seen, conflicts, stats = inspection._aggregate(conn, basis, 10)
print(f"aggregate: {time.perf_counter() - t:.2f}s")
print("seen:", seen)
print("stats:", json.dumps(stats))
print("conflicts:", conflicts)

conn.close()
os.unlink(path)
zf.close()
fh.close()
