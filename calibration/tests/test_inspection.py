"""Tests for the patrol inspection verification entry point.

Covers the CAL2/ZIP parsing rules, manifest gating, calibration cutoff basis,
deduplication/conflicts, per-file error isolation and the HTTP contract.
"""

import io
import json
import os
import struct
import tempfile
import zipfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase

from calibration import inspection, routing, service
from calibration.models import Device, StationRevision

MAGIC = b"CAL2"


def cal_bytes(records=(), magic=MAGIC):
    return magic + b"".join(struct.pack("<qqq", device, sample, value) for device, sample, value in records)


def zip_bytes(members, compression=zipfile.ZIP_DEFLATED):
    """Build a ZIP from ``{name: raw_bytes}`` and return its bytes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def corrupt_crc(zip_data, member_name, flip_offset=2):
    """Flip bytes inside one member's compressed payload to break its CRC."""
    data = bytearray(zip_data)
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as archive:
        info = archive.getinfo(member_name)
        offset = info.header_offset
        name_len = struct.unpack("<H", data[offset + 26:offset + 28])[0]
        extra_len = struct.unpack("<H", data[offset + 28:offset + 30])[0]
        data_start = offset + 30 + name_len + extra_len
    data[data_start + flip_offset] ^= 0xFF
    return bytes(data)


class InspectionServiceTestCase(TestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        StationRevision.objects.using("east").all().delete()
        Device.objects.using("east").all().delete()
        service.import_initial("east", [(1, 100), (2, 200), (3, 300)])

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def verify(self, manifest, members, cutoff=1, tolerance=0, package=None):
        if package is None:
            package = io.BytesIO(zip_bytes(members))
        return inspection.verify_inspection("east", cutoff, tolerance, manifest, package)

    def device(self, report, number):
        return next(device for device in report["devices"] if device["device"] == number)

    def file_report(self, report, name):
        return next(item for item in report["files"] if item["name"] == name)


class BasisTests(InspectionServiceTestCase):
    def test_latest_revision_at_or_before_cutoff_is_basis(self):
        service.commit("east", [(1, 120)], comment="r2")
        service.commit("east", [(1, 130)], comment="r3")
        manifest = {"a.cal": [1]}
        members = {"a.cal": cal_bytes([(1, 1, 130)])}

        report = self.verify(manifest, members, cutoff=2, tolerance=0)
        device = self.device(report, 1)
        self.assertEqual(device["status"], "verified")
        self.assertEqual(device["calibration_revision"], 2)
        self.assertEqual(device["calibration_value"], 120)

        report = self.verify(manifest, members, cutoff=3, tolerance=0)
        device = self.device(report, 1)
        self.assertEqual(device["calibration_revision"], 3)
        self.assertEqual(device["calibration_value"], 130)

    def test_same_value_writeback_counts_as_calibration(self):
        # Revision 2 writes device 1 back with the identical value; it must
        # become the basis at cutoff 2 (revision number 2, value unchanged).
        number = service.commit("east", [(1, 100)], comment="write back same value")
        self.assertEqual(number, 2)
        report = self.verify(
            {"a.cal": [1]}, {"a.cal": cal_bytes([(1, 1, 100)])}, cutoff=2, tolerance=0
        )
        device = self.device(report, 1)
        self.assertEqual(device["calibration_revision"], 2)
        self.assertEqual(device["calibration_value"], 100)

    def test_unknown_cutoff_and_station(self):
        with self.assertRaises(service.UnknownRevision):
            self.verify({"a.cal": [1]}, {"a.cal": cal_bytes()}, cutoff=99)
        with self.assertRaises(service.UnknownStation):
            inspection.verify_inspection(
                "north", 1, 0, {"a.cal": [1]}, io.BytesIO(zip_bytes({"a.cal": cal_bytes()}))
            )

    def test_device_without_any_calibration_is_no_basis(self):
        report = self.verify(
            {"a.cal": [99]}, {"a.cal": cal_bytes([(99, 1, 5)])}, cutoff=1
        )
        device = self.device(report, 99)
        self.assertEqual(device["status"], "no_calibration_basis")
        self.assertEqual(device["reasons"], ["no_calibration"])
        self.assertNotIn("over_limit_sample_count", device)
        self.assertNotIn("first_over_limit", device)


class OverLimitAndDedupTests(InspectionServiceTestCase):
    def test_over_limit_count_and_earliest_sample(self):
        # Basis for device 1 is revision 1 value 100; tolerance 5.
        records = [
            (1, 9, 107),   # over (diff 7), sample 9
            (1, 2, 106),   # over (diff 6), earliest over sample 2
            (1, 3, 105),   # exactly tolerance -> not over
            (1, 4, 110),   # over
            (1, 1, 100),   # exact calibration -> not over
        ]
        report = self.verify(
            {"a.cal": [1]}, {"a.cal": cal_bytes(records)}, cutoff=1, tolerance=5
        )
        device = self.device(report, 1)
        self.assertEqual(device["status"], "verified")
        self.assertEqual(device["calibration_revision"], 1)
        self.assertEqual(device["calibration_value"], 100)
        # Samples 2 (106, diff 6), 4 (110, diff 10) and 9 (107, diff 7) are
        # over the strict tolerance of 5; sample 3 at exactly 105 is not.
        self.assertEqual(device["over_limit_sample_count"], 3)
        self.assertEqual(device["first_over_limit"], {"sample": 2, "value": 106})

    def test_tolerance_is_strict(self):
        report = self.verify(
            {"a.cal": [1]},
            {"a.cal": cal_bytes([(1, 1, 101), (1, 2, 99), (1, 3, 100)])},
            cutoff=1,
            tolerance=1,
        )
        device = self.device(report, 1)
        self.assertEqual(device["over_limit_sample_count"], 0)
        self.assertIsNone(device["first_over_limit"])

    def test_duplicate_same_value_records_count_once_across_files(self):
        duplicate = [(1, 1, 101), (1, 1, 101), (1, 2, 101)]
        members = {
            "a.cal": cal_bytes(duplicate),
            "b.cal": cal_bytes([(1, 1, 101)]),  # same (device, sample, value) again
        }
        manifest = {"a.cal": [1], "b.cal": [1]}
        report = self.verify(manifest, members, cutoff=1, tolerance=0)
        device = self.device(report, 1)
        self.assertEqual(device["status"], "verified")
        # Distinct over-limit samples are 1 and 2 -> count 2; earliest is 1.
        self.assertEqual(device["over_limit_sample_count"], 2)
        self.assertEqual(device["first_over_limit"], {"sample": 1, "value": 101})
        self.assertTrue(all(f["status"] == "ok" for f in report["files"]))

    def test_records_are_not_sorted_by_sample(self):
        report = self.verify(
            {"a.cal": [2]},
            {"a.cal": cal_bytes([(2, 30, 210), (2, 10, 205), (2, 20, 201)])},
            cutoff=1,
            tolerance=0,
        )
        device = self.device(report, 2)
        self.assertEqual(device["over_limit_sample_count"], 3)
        self.assertEqual(device["first_over_limit"], {"sample": 10, "value": 205})


class ConflictTests(InspectionServiceTestCase):
    def test_conflicting_values_across_files_blocks_only_that_device(self):
        members = {
            "a.cal": cal_bytes([(1, 5, 100), (1, 6, 100)]),
            "b.cal": cal_bytes([(1, 5, 102)]),
            "c.cal": cal_bytes([(2, 1, 201)]),
        }
        manifest = {"a.cal": [1], "b.cal": [1], "c.cal": [2]}
        report = self.verify(manifest, members, cutoff=1, tolerance=0)

        conflicting = self.device(report, 1)
        self.assertEqual(conflicting["status"], "evidence_incomplete")
        self.assertIn("conflicting_values", conflicting["reasons"])
        self.assertEqual(
            conflicting["conflicts"],
            [{"sample": 5, "values": [100, 102], "files": ["a.cal", "b.cal"]}],
        )
        self.assertEqual(conflicting["affected_files"], ["a.cal", "b.cal"])

        other = self.device(report, 2)
        self.assertEqual(other["status"], "verified")
        self.assertEqual(other["over_limit_sample_count"], 1)
        self.assertEqual(other["first_over_limit"], {"sample": 1, "value": 201})

    def test_conflict_within_one_file_reports_that_file(self):
        report = self.verify(
            {"a.cal": [1]},
            {"a.cal": cal_bytes([(1, 7, 1), (1, 7, 2)])},
            cutoff=1,
        )
        device = self.device(report, 1)
        self.assertEqual(device["status"], "evidence_incomplete")
        self.assertEqual(
            device["conflicts"][0],
            {"sample": 7, "values": [1, 2], "files": ["a.cal"]},
        )

    def test_same_value_repeated_in_conflict_pair_is_not_conflict(self):
        members = {
            "a.cal": cal_bytes([(1, 4, 50), (1, 4, 50)]),
            "b.cal": cal_bytes([(1, 4, 50)]),
        }
        report = self.verify({"a.cal": [1], "b.cal": [1]}, members, cutoff=1, tolerance=0)
        device = self.device(report, 1)
        self.assertEqual(device["status"], "verified")
        self.assertEqual(device["over_limit_sample_count"], 1)


class FileErrorTests(InspectionServiceTestCase):
    def test_bad_magic_is_reported_per_file(self):
        members = {
            "good.cal": cal_bytes([(1, 1, 100)]),
            "bad.cal": b"XXXX" + struct.pack("<qqq", 2, 1, 200),
        }
        manifest = {"good.cal": [1], "bad.cal": [2]}
        report = self.verify(manifest, members, cutoff=1)

        bad = self.file_report(report, "bad.cal")
        self.assertEqual(bad["status"], "error")
        self.assertEqual(bad["error"], "bad_magic")
        good = self.file_report(report, "good.cal")
        self.assertEqual(good["status"], "ok")

        self.assertEqual(self.device(report, 1)["status"], "verified")
        bad_device = self.device(report, 2)
        self.assertEqual(bad_device["status"], "evidence_incomplete")
        self.assertIn("invalid_file", bad_device["reasons"])
        self.assertEqual(bad_device["file_errors"][0]["error"], "bad_magic")

    def test_truncated_record_is_reported(self):
        bad_content = MAGIC + struct.pack("<qqq", 1, 1, 100) + b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a"
        report = self.verify(
            {"a.cal": [1]}, {"a.cal": bad_content}, cutoff=1
        )
        bad = self.file_report(report, "a.cal")
        self.assertEqual(bad["error"], "truncated_record")
        self.assertEqual(self.device(report, 1)["status"], "evidence_incomplete")

    def test_crc_failure_is_reported(self):
        good = cal_bytes([(1, 1, 100)])
        bad = cal_bytes([(2, 1, 200), (2, 2, 201)])
        archive = zip_bytes({"a.cal": good, "bad.cal": bad})
        archive = corrupt_crc(archive, "bad.cal")
        report = self.verify(
            {"a.cal": [1], "bad.cal": [2]}, None, cutoff=1, package=io.BytesIO(archive)
        )
        bad_report = self.file_report(report, "bad.cal")
        self.assertEqual(bad_report["status"], "error")
        self.assertEqual(bad_report["error"], "member_checksum_failed")
        self.assertEqual(self.file_report(report, "a.cal")["status"], "ok")
        self.assertEqual(self.device(report, 1)["status"], "verified")
        self.assertEqual(self.device(report, 2)["status"], "evidence_incomplete")

    def test_stored_and_deflate_members_both_supported(self):
        for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            report = self.verify(
                {"a.cal": [1]},
                {"a.cal": cal_bytes([(1, 1, 106)])},
                cutoff=1,
                tolerance=5,
                package=io.BytesIO(zip_bytes({"a.cal": cal_bytes([(1, 1, 106)])}, compression)),
            )
            self.assertEqual(self.device(report, 1)["over_limit_sample_count"], 1)

    def test_unexpected_device_numbers_flag_file(self):
        report = self.verify(
            {"a.cal": [1]},
            {"a.cal": cal_bytes([(1, 1, 100), (2, 1, 200)])},
            cutoff=1,
        )
        file_report = self.file_report(report, "a.cal")
        self.assertEqual(file_report["status"], "error")
        self.assertEqual(file_report["error"], "unexpected_device")
        self.assertEqual(file_report["unexpected_devices"], [2])
        device = self.device(report, 1)
        self.assertEqual(device["status"], "evidence_incomplete")
        self.assertIn("invalid_file", device["reasons"])

    def test_missing_file_reported_and_device_blocked_even_with_good_file(self):
        members = {"a.cal": cal_bytes([(1, 1, 100)])}
        manifest = {"a.cal": [1], "b.cal": [1]}
        report = self.verify(manifest, members, cutoff=1)
        missing = self.file_report(report, "b.cal")
        self.assertEqual(missing["status"], "missing")
        self.assertEqual(missing["error"], "missing_file")
        device = self.device(report, 1)
        self.assertEqual(device["status"], "evidence_incomplete")
        self.assertIn("missing_file", device["reasons"])
        self.assertIn("b.cal", device["affected_files"])
        # The good file's readings must not produce a conclusion.
        self.assertNotIn("calibration_revision", device)

    def test_device_shared_by_good_and_invalid_file_is_incomplete(self):
        # The acceptance shape: device 1 is covered by a good file and the
        # damaged tail member; device 2 is covered only by good files.
        members = {
            "good1.cal": cal_bytes([(1, 1, 100), (1, 2, 107)]),
            "good2.cal": cal_bytes([(2, 1, 201)]),
            "tail.cal": MAGIC + struct.pack("<qqq", 1, 3, 999) + b"\x00" * 7,
        }
        manifest = {"good1.cal": [1], "good2.cal": [2], "tail.cal": [1]}
        report = self.verify(manifest, members, cutoff=1, tolerance=0)

        shared = self.device(report, 1)
        self.assertEqual(shared["status"], "evidence_incomplete")
        self.assertIn("invalid_file", shared["reasons"])
        self.assertEqual(self.file_report(report, "tail.cal")["error"], "truncated_record")

        solo = self.device(report, 2)
        self.assertEqual(solo["status"], "verified")
        self.assertEqual(solo["calibration_revision"], 1)
        self.assertEqual(solo["over_limit_sample_count"], 1)
        self.assertEqual(solo["first_over_limit"], {"sample": 1, "value": 201})

    def test_valid_file_without_device_records_is_no_samples(self):
        report = self.verify(
            {"a.cal": [1]}, {"a.cal": MAGIC}, cutoff=1
        )
        self.assertEqual(self.file_report(report, "a.cal")["status"], "ok")
        device = self.device(report, 1)
        self.assertEqual(device["status"], "evidence_incomplete")
        self.assertEqual(device["reasons"], ["no_samples"])


class WholePackageRejectionTests(InspectionServiceTestCase):
    def test_unreadable_archive_rejects_whole_package(self):
        with self.assertRaises(inspection.InspectionRejected) as ctx:
            self.verify({"a.cal": [1]}, None, package=io.BytesIO(b"this is not a zip"))
        self.assertEqual(ctx.exception.code, "archive_unreadable")
        self.assertEqual(ctx.exception.status, 400)

    def test_extra_archive_file_rejects(self):
        archive = zip_bytes(
            {"a.cal": cal_bytes([(1, 1, 100)]), "notes.txt": b"oops"}
        )
        with self.assertRaises(inspection.InspectionRejected) as ctx:
            self.verify({"a.cal": [1]}, None, package=io.BytesIO(archive))
        self.assertEqual(ctx.exception.code, "unexpected_files")
        self.assertIn("notes.txt", ctx.exception.extra["files"])

    def test_duplicate_member_names_reject(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("a.cal", cal_bytes([(1, 1, 100)]))
            zf.writestr("a.cal", cal_bytes([(1, 2, 100)]))
        with self.assertRaises(inspection.InspectionRejected) as ctx:
            self.verify({"a.cal": [1]}, None, package=io.BytesIO(archive.getvalue()))
        self.assertEqual(ctx.exception.code, "duplicate_members")
        self.assertIn("a.cal", ctx.exception.extra["duplicates"])

    def test_cut_archive_central_directory_rejects(self):
        archive = zip_bytes({"a.cal": cal_bytes([(1, 1, 100)])})
        with self.assertRaises(inspection.InspectionRejected):
            self.verify(
                {"a.cal": [1]},
                None,
                package=io.BytesIO(archive[: len(archive) - 40]),
            )


class ManifestShapeTests(InspectionServiceTestCase):
    def test_manifest_shapes_equivalent(self):
        members = {"a.cal": cal_bytes([(1, 1, 100)])}
        shapes = [
            {"a.cal": [1]},
            [{"name": "a.cal", "devices": [1]}],
            {"files": [{"filename": "a.cal", "device_numbers": [1]}]},
            json.dumps({"a.cal": [1]}),
        ]
        for manifest in shapes:
            report = inspection.verify_inspection(
                "east", 1, 0, manifest, io.BytesIO(zip_bytes(members))
            )
            self.assertEqual(self.device(report, 1)["status"], "verified", manifest)

    def test_bad_manifest(self):
        good = io.BytesIO(zip_bytes({"a.cal": cal_bytes()}))
        for bad in (None, {"nope": [1]}, [{"name": "a.txt", "devices": [1]}], []):
            with self.assertRaises(inspection.InvalidInspectionRequest):
                inspection.verify_inspection("east", 1, 0, bad, good)

    def test_negative_tolerance_rejected(self):
        with self.assertRaises(inspection.InvalidInspectionRequest):
            inspection.verify_inspection(
                "east", 1, -1, {"a.cal": [1]}, io.BytesIO(zip_bytes({"a.cal": cal_bytes()}))
            )


class InspectionHttpTests(TestCase):
    databases = {"default", "east", "west"}

    def setUp(self):
        super().setUp()
        routing.clear_overrides()
        routing.invalidate_cache()
        StationRevision.objects.using("east").all().delete()
        Device.objects.using("east").all().delete()
        service.import_initial("east", [(1, 100), (2, 200)])
        self.client = Client()

    def tearDown(self):
        routing.clear_overrides()
        routing.invalidate_cache()
        super().tearDown()

    def post_multipart(self, path, manifest, members, fields=None):
        archive = zip_bytes(members)
        upload = SimpleUploadedFile(
            "inspection.zip", archive, content_type="application/zip"
        )
        data = {
            "revision": "1",
            "tolerance": "5",
            "manifest": json.dumps(manifest),
            "package": upload,
        }
        if fields:
            data.update(fields)
        return self.client.post(path, data=data)

    def test_http_verify_endpoint(self):
        manifest = {"a.cal": [1], "b.cal": [2]}
        members = {
            "a.cal": cal_bytes([(1, 1, 106), (1, 2, 100)]),
            "b.cal": cal_bytes([(2, 1, 200)]),
        }
        response = self.post_multipart(
            "/calibration/api/stations/east/inspections/verify/", manifest, members
        )
        self.assertEqual(response.status_code, 200, response.content)
        report = response.json()
        self.assertEqual(report["station"], "east")
        self.assertEqual(report["cutoff_revision"], 1)
        self.assertEqual(report["tolerance"], 5)
        d1 = next(d for d in report["devices"] if d["device"] == 1)
        self.assertEqual(d1["status"], "verified")
        self.assertEqual(d1["over_limit_sample_count"], 1)
        self.assertEqual(d1["first_over_limit"], {"sample": 1, "value": 106})
        d2 = next(d for d in report["devices"] if d["device"] == 2)
        self.assertEqual(d2["status"], "verified")
        self.assertEqual(d2["over_limit_sample_count"], 0)
        self.assertEqual(report["summary"]["evidence_incomplete"], 0)

    def test_http_alias_without_verify_suffix(self):
        response = self.post_multipart(
            "/calibration/api/stations/east/inspections/",
            {"a.cal": [1]},
            {"a.cal": cal_bytes([(1, 1, 100)])},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["devices"][0]["status"], "verified")

    def test_http_whole_package_rejection_is_400(self):
        response = self.post_multipart(
            "/calibration/api/stations/east/inspections/verify/",
            {"a.cal": [1]},
            {"a.cal": cal_bytes([(1, 1, 100)]), "extra.cal": cal_bytes()},
        )
        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertEqual(payload["error"], "unexpected_files")
        self.assertIn("extra.cal", payload["files"])

    def test_http_file_error_still_returns_200_with_partial_results(self):
        response = self.post_multipart(
            "/calibration/api/stations/east/inspections/verify/",
            {"a.cal": [1], "b.cal": [2]},
            {"a.cal": cal_bytes([(1, 1, 100)]), "b.cal": b"BADMAGIC"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        report = response.json()
        by_device = {d["device"]: d for d in report["devices"]}
        self.assertEqual(by_device[1]["status"], "verified")
        self.assertEqual(by_device[2]["status"], "evidence_incomplete")
        self.assertEqual(report["summary"]["files_error"], 1)

    def test_http_validation_errors(self):
        response = self.client.post(
            "/calibration/api/stations/east/inspections/verify/",
            data={"revision": "1", "tolerance": "-2", "manifest": "{}"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_request")

        response = self.post_multipart(
            "/calibration/api/stations/north/inspections/verify/",
            {"a.cal": [1]},
            {"a.cal": cal_bytes()},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "unknown_station")

        response = self.post_multipart(
            "/calibration/api/stations/east/inspections/verify/",
            {"a.cal": [1]},
            {"a.cal": cal_bytes()},
            fields={"revision": "99"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "unknown_revision")

    def test_http_json_base64_submission(self):
        archive = zip_bytes({"a.cal": cal_bytes([(1, 1, 107)])})
        body = {
            "revision": 1,
            "tolerance": 0,
            "manifest": {"a.cal": [1]},
            "package": __import__("base64").b64encode(archive).decode("ascii"),
        }
        response = self.client.post(
            "/calibration/api/stations/east/inspections/verify/",
            data=json.dumps(body),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        device = response.json()["devices"][0]
        self.assertEqual(device["first_over_limit"], {"sample": 1, "value": 107})

    def test_http_requires_post(self):
        response = self.client.get("/calibration/api/stations/east/inspections/verify/")
        self.assertEqual(response.status_code, 405)

    def test_http_alternate_inspections_path(self):
        response = self.post_multipart(
            "/calibration/api/inspections/east/verify/",
            {"a.cal": [1]},
            {"a.cal": cal_bytes([(1, 1, 100)])},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["devices"][0]["status"], "verified")

    def test_http_raw_zip_body_with_query_parameters(self):
        import urllib.parse

        manifest = {"a.cal": [1]}
        archive = zip_bytes({"a.cal": cal_bytes([(1, 1, 107)])})
        query = urllib.parse.urlencode(
            {"revision": "1", "tolerance": "0", "manifest": json.dumps(manifest)}
        )
        response = self.client.post(
            f"/calibration/api/stations/east/inspections/verify/?{query}",
            data=archive,
            content_type="application/zip",
        )
        self.assertEqual(response.status_code, 200, response.content)
        device = response.json()["devices"][0]
        self.assertEqual(device["status"], "verified")
        self.assertEqual(device["first_over_limit"], {"sample": 1, "value": 107})

    def test_http_scalars_embedded_in_manifest(self):
        manifest = {
            "files": [{"name": "a.cal", "devices": [1]}],
            "revision": 1,
            "tolerance": 0,
        }
        upload = SimpleUploadedFile(
            "i.zip",
            zip_bytes({"a.cal": cal_bytes([(1, 1, 101)])}),
            content_type="application/zip",
        )
        response = self.client.post(
            "/calibration/api/stations/east/inspections/verify/",
            data={"manifest": json.dumps(manifest), "package": upload},
        )
        self.assertEqual(response.status_code, 200, response.content)
        device = response.json()["devices"][0]
        self.assertEqual(device["over_limit_sample_count"], 1)
        self.assertEqual(device["first_over_limit"], {"sample": 1, "value": 101})


class TempFileCleanupTests(InspectionServiceTestCase):
    def test_temp_sqlite_files_are_removed(self):
        before = set(os.listdir(tempfile.gettempdir()))
        self.verify({"a.cal": [1]}, {"a.cal": cal_bytes([(1, 1, 1)])})
        after = set(os.listdir(tempfile.gettempdir()))
        leftovers = [name for name in (after - before) if name.startswith("cal-inspect-")]
        self.assertEqual(leftovers, [])
