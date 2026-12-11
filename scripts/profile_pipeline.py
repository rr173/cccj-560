#!/usr/bin/env python3
"""Profile inspection.verify_inspection on the generated scale package."""
import cProfile
import json
import os
import pstats
import sys
import time

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/demo")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo_project.settings")

import django  # noqa: E402

django.setup()

from calibration import inspection  # noqa: E402

DATA = "/tmp/inspect-accept"
manifest = json.loads(open(f"{DATA}/manifest.json").read())
zip_path = f"{DATA}/inspection-100mib.zip"

# Warm up DB connection / caches not needed; time the whole call.
t0 = time.monotonic()
with open(zip_path, "rb") as fh:
    report = inspection.verify_inspection("east", 1, 10, manifest, fh)
print(f"whole verify: {time.monotonic() - t0:.1f}s")
print("summary:", json.dumps(report["summary"]))

# cProfile run for function-level detail.
pr = cProfile.Profile()
t0 = time.monotonic()
pr.enable()
with open(zip_path, "rb") as fh:
    inspection.verify_inspection("east", 1, 10, manifest, fh)
pr.disable()
print(f"profiled verify: {time.monotonic() - t0:.1f}s")
stats = pstats.Stats(pr)
stats.sort_stats("cumulative").print_stats(25)
