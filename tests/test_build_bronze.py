# WHAT: Unit tests for src/pipeline/build_bronze.py (raw text preservation + D-016 v2 partitions).
# WHY: Proves approved corrections (landing/drops/<date>/v2/<system>/) build into version=2/ Parquet
#      WITHOUT overwriting v1, and proves Bronze keeps raw values like "-" untouched.

import io
import json

import pandas as pd

from src.pipeline.build_bronze import build_all_bronze, parse_manifest_key


class FakeBronzeS3:
    def __init__(self):
        self.objects = {}  # key -> bytes

    def seed(self, key, content):
        if isinstance(content, dict):
            self.objects[key] = json.dumps(content).encode("utf-8")
        elif isinstance(content, str):
            self.objects[key] = content.encode("utf-8")
        else:
            self.objects[key] = content

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body

    def get_paginator(self, name):
        s3 = self

        class FakePaginator:
            def paginate(self, Bucket, Prefix):
                contents = [{"Key": k} for k in s3.objects if k.startswith(Prefix)]
                return [{"Contents": contents}]

        return FakePaginator()


def test_parse_manifest_key_handles_v1_v2_and_ignores_old_day_manifest():
    assert parse_manifest_key("landing/drops/2024-10-01/mes/manifest.json") == ("2024-10-01", "mes", 1)
    assert parse_manifest_key("landing/drops/2024-10-01/v2/mes/manifest.json") == ("2024-10-01", "mes", 2)
    assert parse_manifest_key("landing/drops/2024-10-01/v3/historian/manifest.json") == ("2024-10-01", "historian", 3)
    # Old shared day-level manifest (4 parts) is ignored
    assert parse_manifest_key("landing/drops/2024-10-01/manifest.json") is None
    # Non-manifest files ignored
    assert parse_manifest_key("landing/drops/2024-10-01/mes/batches.csv") is None


def test_build_all_bronze_builds_v1_and_v2_without_overwriting():
    s3 = FakeBronzeS3()

    # Seed original v1 delivery (includes raw "-" to verify Bronze does NOT convert missing values)
    s3.seed("landing/drops/2024-10-01/mes/batches.csv", "batch_id,note\n001,-\n")
    s3.seed(
        "landing/drops/2024-10-01/mes/manifest.json",
        {"drop_date": "2024-10-01", "system": "mes", "files": {"batches.csv": 1}},
    )

    # Seed approved v2 correction
    s3.seed("landing/drops/2024-10-01/v2/mes/batches.csv", "batch_id,note\n001,corrected\n")
    s3.seed(
        "landing/drops/2024-10-01/v2/mes/manifest.json",
        {"drop_date": "2024-10-01", "system": "mes", "version": 2, "files": {"batches.csv": 1}},
    )

    summary = build_all_bronze(s3, bucket="test-bucket", max_workers=2)
    assert summary["written"] == 2
    assert summary["failed"] == 0

    v1_key = "bronze/mes/batches/drop_date=2024-10-01/part.parquet"
    v2_key = "bronze/mes/batches/drop_date=2024-10-01/version=2/part.parquet"
    assert v1_key in s3.objects
    assert v2_key in s3.objects

    # Verify v1 preserved raw "001" (leading zeros!) and "-" untouched
    df_v1 = pd.read_parquet(io.BytesIO(s3.objects[v1_key]))
    assert df_v1.loc[0, "batch_id"] == "001"
    assert df_v1.loc[0, "note"] == "-"
    assert df_v1.loc[0, "version"] == "1"

    # Verify v2 saved cleanly alongside v1
    df_v2 = pd.read_parquet(io.BytesIO(s3.objects[v2_key]))
    assert df_v2.loc[0, "note"] == "corrected"
    assert df_v2.loc[0, "version"] == "2"

    # Re-running Bronze MUST skip both (idempotent)
    rerun = build_all_bronze(s3, bucket="test-bucket", max_workers=2)
    assert rerun["written"] == 0
    assert rerun["skipped"] == 2

    # Run record JSON MUST be written to bronze/_runs/
    run_keys = [k for k in s3.objects if k.startswith("bronze/_runs/")]
    assert len(run_keys) >= 1
    run_record = json.loads(s3.objects[run_keys[0]].decode("utf-8"))
    assert "run_time_utc" in run_record
    assert "files_written" in run_record
    assert "files_skipped" in run_record
    assert "files_failed" in run_record


def test_row_count_mismatch_skips_file_and_logs_failure(caplog):
    s3 = FakeBronzeS3()
    s3.seed("landing/drops/2024-10-01/mes/batches.csv", "batch_id,status\nB001,OPEN\n")
    # Manifest claims 5 rows, file only has 1 -> MUST be blocked from Bronze
    s3.seed(
        "landing/drops/2024-10-01/mes/manifest.json",
        {"drop_date": "2024-10-01", "system": "mes", "files": {"batches.csv": 5}},
    )

    with caplog.at_level("WARNING", logger="build_bronze"):
        summary = build_all_bronze(s3, bucket="test-bucket", max_workers=2)

    assert summary["written"] == 0
    assert summary["failed"] == 1
    assert "bronze/mes/batches/drop_date=2024-10-01/part.parquet" not in s3.objects
    # Mismatched file + .quarantine.json audit record MUST exist in bronze/quarantine/
    q_key = "bronze/quarantine/2024-10-01/mes/batches.csv"
    q_sidecar_key = f"{q_key}.quarantine.json"
    assert q_key in s3.objects
    assert q_sidecar_key in s3.objects
    q_record = json.loads(s3.objects[q_sidecar_key].decode("utf-8"))
    assert q_record["reason"] == "row_count_mismatch"
    assert q_record["drop_date"] == "2024-10-01"
    assert q_record["system"] == "mes"
    assert q_record["details"] == {"expected_rows": 5, "actual_rows": 1}
    assert "QUARANTINED" in caplog.text


def test_manifest_metadata_mismatch_is_quarantined(caplog):
    s3 = FakeBronzeS3()
    s3.seed("landing/drops/2024-10-01/mes/batches.csv", "batch_id,status\nB001,OPEN\n")
    # Manifest claims system="historian" even though it sits inside the "mes" folder!
    s3.seed(
        "landing/drops/2024-10-01/mes/manifest.json",
        {"drop_date": "2024-10-01", "system": "historian", "files": {"batches.csv": 1}},
    )

    with caplog.at_level("WARNING", logger="build_bronze"):
        summary = build_all_bronze(s3, bucket="test-bucket", max_workers=2)

    assert summary["written"] == 0
    assert summary["failed"] == 1
    assert "bronze/mes/batches/drop_date=2024-10-01/part.parquet" not in s3.objects
    q_sidecar_key = "bronze/quarantine/2024-10-01/mes/manifest.json.quarantine.json"
    assert q_sidecar_key in s3.objects
    q_record = json.loads(s3.objects[q_sidecar_key].decode("utf-8"))
    assert q_record["reason"] == "manifest_metadata_mismatch"
    assert q_record["details"]["folder_system"] == "mes"
    assert q_record["details"]["manifest_system"] == "historian"


def test_one_failing_system_does_not_stop_others():
    s3 = FakeBronzeS3()

    # Good system: mes
    s3.seed("landing/drops/2024-10-01/mes/batches.csv", "batch_id,status\nB001,OPEN\n")
    s3.seed(
        "landing/drops/2024-10-01/mes/manifest.json",
        {"drop_date": "2024-10-01", "system": "mes", "files": {"batches.csv": 1}},
    )

    # Broken system: corrupted manifest.json
    s3.seed("landing/drops/2024-10-01/historian/manifest.json", "{not valid json")

    summary = build_all_bronze(s3, bucket="test-bucket", max_workers=2)

    # mes MUST still be written to Bronze
    assert "bronze/mes/batches/drop_date=2024-10-01/part.parquet" in s3.objects
    assert summary["written"] == 1
    assert summary["failed"] == 1
    assert len(summary["problem_entries"]) == 1
    assert summary["problem_entries"][0][1] == "historian"
    # Run record MUST still be saved
    assert any(k.startswith("bronze/_runs/") for k in s3.objects)


def test_one_corrupt_csv_is_quarantined_without_blocking_other_csv_in_same_system():
    s3 = FakeBronzeS3()
    # One good file and one unreadable empty file (no header -> EmptyDataError) in the SAME system
    s3.seed("landing/drops/2024-10-01/historian/assembly_summary.csv", "id,flow\n1,2.5\n")
    s3.seed("landing/drops/2024-10-01/historian/test_signals.csv", "")
    s3.seed(
        "landing/drops/2024-10-01/historian/manifest.json",
        {
            "drop_date": "2024-10-01",
            "system": "historian",
            "files": {"assembly_summary.csv": 1, "test_signals.csv": 0},
        },
    )

    summary = build_all_bronze(s3, bucket="test-bucket", max_workers=2)

    assert summary["written"] == 1
    assert summary["failed"] == 1
    assert "bronze/historian/assembly_summary/drop_date=2024-10-01/part.parquet" in s3.objects
    assert "bronze/quarantine/2024-10-01/historian/test_signals.csv.quarantine.json" in s3.objects
