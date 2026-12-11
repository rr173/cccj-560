#!/usr/bin/env python3
"""Time individual aggregation SQL statements."""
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
entries = inspection.normalize_manifest(manifest)
names = [n for n, _ in entries]
assignments = {n: tuple(d) for n, d in entries}

fh = open(f"{DATA}/inspection-100mib.zip", "rb")
zf = zipfile.ZipFile(fh)
infos = inspection._validate_archive_members(zf, names)
info_by_name = {i.filename: i for i in infos if not i.filename.endswith("/")}
conn, path = inspection._build_record_store()
reports = []
for file_id, name in enumerate(names):
    reports.append(inspection._parse_member(zf, info_by_name[name], set(assignments[name]), conn, file_id))
conn.commit()
ok_ids = [i for i, r in enumerate(reports) if r.status == "ok"]
keep = ",".join(map(str, ok_ids))
conn.execute(f"DELETE FROM rec WHERE file_id NOT IN ({keep})")
conn.commit()
print("rows after delete:", conn.execute("SELECT COUNT(*) FROM rec").fetchone()[0])


def timed(label, sql, params=()):
    t = time.perf_counter()
    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    print(f"{label}: {time.perf_counter() - t:.2f}s ({len(rows)} rows)")
    return rows


timed("create index", "CREATE INDEX idx_rec_dsv ON rec(device, sample, value)")
conn.commit()
timed("seen devices", "SELECT DISTINCT device FROM rec")
timed("conflict pairs",
      "SELECT device, sample FROM rec GROUP BY device, sample HAVING COUNT(DISTINCT value) > 1")
conn.execute("CREATE TEMP TABLE conflict (device INTEGER, sample INTEGER)")
conn.executemany("INSERT INTO conflict VALUES (?,?)", [])
conn.execute("CREATE TEMP TABLE cal (device INTEGER PRIMARY KEY, cal_value INTEGER)")
conn.executemany("INSERT INTO cal VALUES (?,?)", [(7, 1000), (8, 2000)])

# EXPLAIN QUERY PLAN for the stats query
plan = conn.execute(
    "EXPLAIN QUERY PLAN SELECT g.device, "
    "SUM(CASE WHEN ABS(g.value - k.cal_value) > ? THEN 1 ELSE 0 END), "
    "MIN(CASE WHEN ABS(g.value - k.cal_value) > ? THEN g.sample END) "
    "FROM (SELECT device, sample, value FROM rec GROUP BY device, sample, value) g "
    "JOIN cal k ON k.device = g.device "
    "LEFT JOIN conflict cf ON cf.device = g.device AND cf.sample = g.sample "
    "WHERE cf.device IS NULL GROUP BY g.device",
    (10, 10),
).fetchall()
for row in plan:
    print("PLAN:", row)

timed("stats query",
      "SELECT g.device, "
      "SUM(CASE WHEN ABS(g.value - k.cal_value) > ? THEN 1 ELSE 0 END), "
      "MIN(CASE WHEN ABS(g.value - k.cal_value) > ? THEN g.sample END) "
      "FROM (SELECT device, sample, value FROM rec GROUP BY device, sample, value) g "
      "JOIN cal k ON k.device = g.device "
      "LEFT JOIN conflict cf ON cf.device = g.device AND cf.sample = g.sample "
      "WHERE cf.device IS NULL GROUP BY g.device",
      (10, 10))
timed("earliest device 8",
      "SELECT g.value FROM (SELECT device, sample, value FROM rec GROUP BY device, sample, value) g "
      "JOIN cal k ON k.device = g.device "
      "LEFT JOIN conflict cf ON cf.device = g.device AND cf.sample = g.sample "
      "WHERE cf.device IS NULL AND g.device = ? AND ABS(g.value - k.cal_value) > ? "
      "ORDER BY g.sample ASC LIMIT 1", (8, 10))

# Compare: direct per-device aggregation without the global group subquery
timed("direct stats device 8",
      "SELECT COUNT(DISTINCT sample), MIN(sample) FROM rec WHERE device=? AND ABS(value-?)>? "
      "AND sample NOT IN (SELECT sample FROM conflict WHERE device=?)",
      (8, 2000, 10, 8))

conn.close()
os.unlink(path)
zf.close()
fh.close()
