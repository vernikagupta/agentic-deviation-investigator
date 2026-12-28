# WHAT: Unit tests for src/pipeline/upload_landing.py (first upload, idempotency, and conflict routing).
# WHY: Proves conflict quarantine, .conflict.json metadata, and manifest-last ordering work safely
#      WITHOUT touching real AWS S3 or risking live data.
#
# FLOW:
# 1. Build a tiny FakeS3Client that stores uploaded files + MD5 ETags in memory (acts like S3).
# 2. Test first upload: CSV goes to landing/drops/ first, manifest.json goes LAST.
# 3. Test re-upload with identical content: skipped cleanly, 0 uploads, 0 conflicts.
# 4. Test same-size edit (1 character changed): routed to landing/conflicts/ with reason="hash_mismatch"
#    + .conflict.json sidecar, original untouched, manifest.json held back.
# 5. Test different-size edit (extra row added): routed to landing/conflicts/ with reason="size_mismatch".

import hashlib
import json
from pathlib import Path

from botocore.exceptions import ClientError

from src.pipeline.upload_landing import upload_all_drops, upload_system_drop, write_run_record


class FakeS3Client:
    """In-memory stand-in for boto3 S3 client."""

    def __init__(self):
        self.objects = {}  # key -> {"body": bytes, "etag": str, "size": int}
        self.upload_order = []  # records the exact sequence of keys uploaded

    def upload_file(self, local_path, bucket, key):
        body = Path(local_path).read_bytes()
        etag = hashlib.md5(body).hexdigest()
        self.objects[key] = {"body": body, "etag": f'"{etag}"', "size": len(body)}
        self.upload_order.append(key)

    def put_object(self, Bucket, Key, Body, ContentType=None):
        etag = hashlib.md5(Body).hexdigest()
        self.objects[Key] = {"body": Body, "etag": f'"{etag}"', "size": len(Body)}
        self.upload_order.append(Key)

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}},
                "HeadObject",
            )
        obj = self.objects[Key]
        return {"ContentLength": obj["size"], "ETag": obj["etag"]}

    def list_objects_v2(self, Bucket, Prefix, MaxKeys=1000):
        contents = [{"Key": k} for k in self.objects if k.startswith(Prefix)][:MaxKeys]
        return {"Contents": contents, "KeyCount": len(contents)}

    def get_paginator(self, name):
        s3 = self

        class FakePaginator:
            def paginate(self, Bucket, Prefix):
                contents = [
                    {"Key": k, "Size": v["size"], "ETag": v["etag"]}
                    for k, v in s3.objects.items()
                    if k.startswith(Prefix)
                ]
                return [{"Contents": contents}]

        return FakePaginator()


def _write_sample_drop(tmp_path, csv_text):
    sys_dir = tmp_path / "2024-10-01" / "mes"
    sys_dir.mkdir(parents=True, exist_ok=True)
    (sys_dir / "batches.csv").write_text(csv_text, encoding="utf-8", newline="\n")
    manifest = {
        "drop_date": "2024-10-01",
        "system": "mes",
        "files": {"batches.csv": 1},
    }
    (sys_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_first_upload_and_idempotent_retry(tmp_path):
    s3 = FakeS3Client()
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\n")

    # 1st run: uploads CSV first, manifest.json LAST
    first = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path, is_backfill=True)
    assert first == {"status": "ok", "uploaded": 2, "skipped": 0, "conflicts": 0, "delay_days": None}
    assert s3.upload_order == [
        "landing/drops/2024-10-01/mes/batches.csv",
        "landing/drops/2024-10-01/mes/manifest.json",
    ]

    # 2nd run with exact same content: skips both files
    second = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path, is_backfill=True)
    assert second == {"status": "ok", "uploaded": 0, "skipped": 2, "conflicts": 0, "delay_days": None}


def test_same_size_content_change_goes_to_conflicts(tmp_path):
    s3 = FakeS3Client()
    original_csv = "batch_id,status\nB001,OPEN\n"
    changed_csv = "batch_id,status\nB002,OPEN\n"  # exact same byte length, 1 char changed!
    assert len(original_csv) == len(changed_csv)

    # First upload puts original safely into landing/drops/
    _write_sample_drop(tmp_path, original_csv)
    upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)
    s3.upload_order.clear()

    # Now overwrite local file with same-size different content and re-run
    _write_sample_drop(tmp_path, changed_csv)
    result = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)

    assert result["status"] == "conflict"
    assert result["conflicts"] == 1

    # Original file in landing/drops/ MUST remain untouched
    orig_key = "landing/drops/2024-10-01/mes/batches.csv"
    assert s3.objects[orig_key]["body"].decode("utf-8") == original_csv

    # Conflicting file + .conflict.json sidecar MUST exist in landing/conflicts/ with D-014 unique name
    conflict_keys = [
        k for k in s3.objects
        if k.startswith("landing/conflicts/2024-10-01/mes/batches__") and k.endswith(".csv")
    ]
    assert len(conflict_keys) == 1
    conflict_key = conflict_keys[0]
    sidecar_key = f"{conflict_key}.conflict.json"
    assert s3.objects[conflict_key]["body"].decode("utf-8") == changed_csv

    sidecar = json.loads(s3.objects[sidecar_key]["body"].decode("utf-8"))
    assert sidecar["reason"] == "hash_mismatch"
    assert sidecar["original_file"] == orig_key
    assert sidecar["conflict_file"] == conflict_key
    assert sidecar["original_size"] == sidecar["new_size"]
    assert sidecar["original_etag"] != sidecar["new_md5"]
    assert sidecar["new_md5"][:8] in conflict_key
    assert "when_received" in sidecar

    # manifest.json MUST NOT have been re-uploaded
    assert "landing/drops/2024-10-01/mes/manifest.json" not in s3.upload_order


def test_different_size_content_change_goes_to_conflicts(tmp_path):
    s3 = FakeS3Client()
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\n")
    upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)

    # Second drop has an extra row -> different size
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\nB002,OPEN\n")
    result = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)

    assert result["status"] == "conflict"
    sidecar_keys = [
        k for k in s3.objects
        if k.startswith("landing/conflicts/2024-10-01/mes/batches__") and k.endswith(".conflict.json")
    ]
    assert len(sidecar_keys) == 1
    sidecar = json.loads(s3.objects[sidecar_keys[0]]["body"].decode("utf-8"))
    assert sidecar["reason"] == "size_mismatch"
    assert sidecar["new_size"] > sidecar["original_size"]


def test_empty_file_is_kept_in_landing(tmp_path):
    s3 = FakeS3Client()
    _write_sample_drop(tmp_path, "")  # 0-byte empty file

    result = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path, is_backfill=True)

    assert result == {"status": "ok", "uploaded": 2, "skipped": 0, "conflicts": 0, "delay_days": None}
    orig_key = "landing/drops/2024-10-01/mes/batches.csv"
    assert orig_key in s3.objects
    assert s3.objects[orig_key]["size"] == 0


def test_unmanifested_extra_file_and_duplicate_content_kept(tmp_path, caplog):
    s3 = FakeS3Client()
    csv_text = "batch_id,status\nB001,OPEN\n"
    _write_sample_drop(tmp_path, csv_text)

    # Add an extra file NOT listed in manifest.json, with the EXACT same content
    extra_path = tmp_path / "2024-10-01" / "mes" / "batches_copy.csv"
    extra_path.write_text(csv_text, encoding="utf-8", newline="\n")

    with caplog.at_level("WARNING", logger="landing_uploader"):
        result = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path, is_backfill=True)

    # All 3 files (batches.csv, batches_copy.csv, manifest.json) are kept in Landing
    assert result == {"status": "ok", "uploaded": 3, "skipped": 0, "conflicts": 0, "delay_days": None}
    assert "landing/drops/2024-10-01/mes/batches.csv" in s3.objects
    assert "landing/drops/2024-10-01/mes/batches_copy.csv" in s3.objects
    assert "UNMANIFESTED FILE 2024-10-01/mes/batches_copy.csv" in caplog.text
    assert "DUPLICATE CONTENT 2024-10-01/mes/batches_copy.csv matches batches.csv" in caplog.text


def test_write_run_record():
    s3 = FakeS3Client()
    summary = {
        "system_drops": 2,
        "uploaded": 3,
        "skipped": 1,
        "conflicts": 1,
        "problem_systems": [("2024-10-01", "mes", "conflict")],
    }

    run_key = write_run_record(s3, "test-bucket", summary)

    assert run_key.startswith("landing/_runs/")
    assert run_key.endswith(".json")
    saved = json.loads(s3.objects[run_key]["body"].decode("utf-8"))
    assert saved["system_drops_checked"] == 2
    assert saved["files_uploaded"] == 3
    assert saved["files_skipped"] == 1
    assert saved["conflicts"] == 1
    assert saved["problem_systems"] == [
        {"drop_date": "2024-10-01", "system": "mes", "reason": "conflict"}
    ]
    assert "run_time_utc" in saved


def test_repeated_run_does_not_duplicate_same_conflict(tmp_path):
    s3 = FakeS3Client()
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\n")
    upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)

    # Same conflicting file arrives twice on repeated runs
    _write_sample_drop(tmp_path, "batch_id,status\nB002,OPEN\n")
    first_conflict = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)
    second_conflict = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)

    assert first_conflict["status"] == "conflict"
    assert second_conflict["status"] == "conflict"

    conflict_csvs = [
        k for k in s3.objects
        if k.startswith("landing/conflicts/2024-10-01/mes/batches__") and k.endswith(".csv")
    ]
    assert len(conflict_csvs) == 1  # NO duplicate conflict copy written!

    # A truly DIFFERENT 3rd version (new MD5) MUST still be saved separately
    _write_sample_drop(tmp_path, "batch_id,status\nB003,OPEN\n")
    third_conflict = upload_system_drop("2024-10-01", "mes", s3, bucket="test-bucket", drops_dir=tmp_path)
    assert third_conflict["status"] == "conflict"

    conflict_csvs = [
        k for k in s3.objects
        if k.startswith("landing/conflicts/2024-10-01/mes/batches__") and k.endswith(".csv")
    ]
    assert len(conflict_csvs) == 2  # Both unique conflicting versions preserved!


def test_one_failing_system_does_not_stop_others(tmp_path):
    s3 = FakeS3Client()

    # Good system: mes
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\n")

    # Broken system: historian has corrupted manifest.json (invalid JSON)
    bad_dir = tmp_path / "2024-10-01" / "historian"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "manifest.json").write_text("{not valid json", encoding="utf-8")

    summary = upload_all_drops(s3, bucket="test-bucket", drops_dir=tmp_path, max_workers=2)

    # mes MUST still upload cleanly even though historian crashed
    assert "landing/drops/2024-10-01/mes/batches.csv" in s3.objects
    assert "landing/drops/2024-10-01/mes/manifest.json" in s3.objects
    assert summary["uploaded"] == 2
    assert len(summary["problem_systems"]) == 1
    assert summary["problem_systems"][0][1] == "historian"
    assert summary["problem_systems"][0][2].startswith("error: JSONDecodeError")
    # Run record MUST still be saved
    assert any(k.startswith("landing/_runs/") for k in s3.objects)


def test_freshness_check_logs_silent_daily_systems(tmp_path, caplog):
    s3 = FakeS3Client()
    # Only mes sends a drop on 2024-10-01; autoclave, environment, historian, line are silent
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\n")

    with caplog.at_level("WARNING", logger="landing_uploader"):
        summary = upload_all_drops(s3, bucket="test-bucket", drops_dir=tmp_path, max_workers=2)

    silent_names = [sys_name for _, sys_name in summary["silent_systems"]]
    assert silent_names == ["autoclave", "environment", "historian", "line"]
    assert "SILENT SYSTEM 2024-10-01/historian" in caplog.text

    run_keys = [k for k in s3.objects if k.startswith("landing/_runs/")]
    run_record = json.loads(s3.objects[run_keys[0]]["body"].decode("utf-8"))
    assert len(run_record["silent_systems"]) == 4


def test_late_drop_logs_warning(tmp_path, caplog):
    from datetime import date

    s3 = FakeS3Client()
    _write_sample_drop(tmp_path, "batch_id,status\nB001,OPEN\n")

    # Drop is 2024-10-01, received on 2024-10-05 -> 4 days late
    with caplog.at_level("WARNING", logger="landing_uploader"):
        result = upload_system_drop(
            "2024-10-01",
            "mes",
            s3,
            bucket="test-bucket",
            drops_dir=tmp_path,
            received_date=date(2024, 10, 5),
        )

    assert result["status"] == "ok"
    assert result["delay_days"] == 4
    assert "LATE DROP 2024-10-01/mes (4 days late)" in caplog.text
