# WHAT: End-to-end unit tests for src/pipeline/build_silver.py using an in-memory FakeSilverS3.
# WHY: Verifies incremental _processed_files tracking, idempotent re-runs, D-016 v2 override,
#      D-017 _history table, atomic _current.json switching, and gate failures blocking the switch.

import hashlib
import io
import json
from datetime import datetime, timedelta, timezone

import pandas as pd
from botocore.exceptions import ClientError

from src.pipeline.build_silver import (
    LOCK_STALE_AFTER,
    check_rolling_quarantine_rate,
    release_lock,
    read_silver_table,
    run_silver_table,
)
from src.pipeline.silver_mes_batches import (
    build_mes_history,
    clean_mes_batches,
    dedupe_mes_batches,
)


class FakeSilverS3:
    def __init__(self):
        self.objects = {}  # key -> {"body": bytes, "etag": str}

    def seed_parquet(self, key, df):
        buf = io.BytesIO()
        df.to_parquet(buf, index=False, engine="pyarrow")
        body = buf.getvalue()
        etag = hashlib.md5(body).hexdigest()
        self.objects[key] = {"body": body, "etag": f'"{etag}"'}

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key]["body"])}

    def put_object(self, Bucket, Key, Body, ContentType=None, IfNoneMatch=None):
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed", "Message": "Already exists"}}, "PutObject")
        etag = hashlib.md5(Body).hexdigest()
        self.objects[Key] = {"body": Body, "etag": f'"{etag}"'}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        s3 = self

        class FakePaginator:
            def paginate(self, Bucket, Prefix):
                contents = [
                    {"Key": k, "ETag": v["etag"]}
                    for k, v in s3.objects.items()
                    if k.startswith(Prefix)
                ]
                return [{"Contents": contents}]

        return FakePaginator()


def _mes_row(batch_id, status, updated_at, drop_date, version="1", good=""):
    return {
        "batch_id": batch_id,
        "line": "LINE-A",
        "product": "PRD-1",
        "recipe": "RCP-1",
        "shift_crew": "A-1",
        "batch_start": "2025-11-01T06:00:00Z",
        "batch_end": "" if status == "IN_PROGRESS" else "2025-11-02T06:00:00Z",
        "status": status,
        "tubs_processed": "" if status == "IN_PROGRESS" else "100",
        "total_good": good,
        "rejects": "" if status == "IN_PROGRESS" else "1",
        "comment": "",
        "record_updated_at": updated_at,
        "drop_date": drop_date,
        "version": version,
        "source_file": f"landing/drops/{drop_date}/mes/batches.csv",
        "ingested_at": updated_at,
    }


def test_incremental_run_skip_v2_and_history_table():
    s3 = FakeSilverS3()

    # Day 1: IN_PROGRESS
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([_mes_row("B1", "IN_PROGRESS", "2025-11-01T06:00:00Z", "2025-11-01")]),
    )
    # Day 2: COMPLETED
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-02/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-02T06:00:00Z", "2025-11-02", good="16000")]),
    )

    r1 = run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], clean_mes_batches, dedupe_mes_batches, history_fn=build_mes_history,
    )
    assert r1["status"] == "ok"
    assert r1["switched"] is True

    current = read_silver_table(s3, "test-bucket", "mes_batches")
    assert len(current) == 1
    assert current.loc[0, "status"] == "COMPLETED"
    assert current.loc[0, "total_good"] == 16000

    history = read_silver_table(s3, "test-bucket", "mes_batches_history")
    assert len(history) == 2

    # Second run with no changes -> skipped cleanly!
    r2 = run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], clean_mes_batches, dedupe_mes_batches, history_fn=build_mes_history,
    )
    assert r2["status"] == "skipped_no_new_files"
    assert r2["switched"] is False

    # Approved v2 correction for Day 2 changes total_good to 16500
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-02/version=2/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-02T06:00:00Z", "2025-11-02", version="2", good="16500")]),
    )
    r3 = run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], clean_mes_batches, dedupe_mes_batches, history_fn=build_mes_history,
    )
    assert r3["status"] == "ok"
    assert r3["switched"] is True

    current_after_v2 = read_silver_table(s3, "test-bucket", "mes_batches")
    assert current_after_v2.loc[0, "total_good"] == 16500
    assert current_after_v2.loc[0, "version"] == "2"


def test_gate_failure_does_not_switch_current_pointer():
    s3 = FakeSilverS3()
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-01T06:00:00Z", "2025-11-01", good="100")]),
    )

    # Bad dedupe function that leaves duplicates -> Gate 1 MUST fail and block _current.json switch!
    def broken_dedupe(df):
        return pd.concat([df, df], ignore_index=True), 0

    result = run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], clean_mes_batches, broken_dedupe,
    )
    assert result["status"] == "gate_failed"
    assert result["switched"] is False
    assert "duplicate_keys:1" in result["gate_failures"]
    assert "silver/mes_batches/_current.json" not in s3.objects
    assert "silver/_processed_files/part.parquet" not in s3.objects


def test_unknown_schema_holds_only_bad_file_and_processes_good_file(caplog):
    s3 = FakeSilverS3()

    # Good file on Day 1
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-01T06:00:00Z", "2025-11-01", good="100")]),
    )
    # Bad schema file on Day 2 (missing required columns)
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-02/part.parquet",
        pd.DataFrame([{"wrong_col_a": "1", "wrong_col_b": "2"}]),
    )

    with caplog.at_level("ERROR", logger="build_silver"):
        result = run_silver_table(
            s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
            ["batch_id"], clean_mes_batches, dedupe_mes_batches,
        )

    assert result["status"] == "ok"
    assert result["switched"] is True
    assert result["held_files"] == ["bronze/mes/batches/drop_date=2025-11-02/part.parquet"]
    assert "unknown schema" in caplog.text

    # Good Day 1 row MUST still be live in Silver
    current = read_silver_table(s3, "test-bucket", "mes_batches")
    assert len(current) == 1
    assert current.loc[0, "batch_id"] == "B1"


def test_file_level_issue_and_all_rows_quarantined_hold_file(caplog):
    s3 = FakeSilverS3()

    # Good Day 1 file
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-01T06:00:00Z", "2025-11-01", good="100")]),
    )
    # Day 2: unparseable numeric column (file-level issue MES-PARSE-NUM) -> HOLD file!
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-02/part.parquet",
        pd.DataFrame([_mes_row("B2", "COMPLETED", "2025-11-02T06:00:00Z", "2025-11-02", good="NOT_A_NUM")]),
    )
    # Day 3: 2 test batches (2/2 rows quarantined on multi-row file) -> HOLD file!
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-03/part.parquet",
        pd.DataFrame([
            _mes_row("B000000", "TEST", "2025-11-03T06:00:00Z", "2025-11-03"),
            _mes_row("B000001", "TEST", "2025-11-03T07:00:00Z", "2025-11-03"),
        ]),
    )

    with caplog.at_level("WARNING", logger="build_silver"):
        result = run_silver_table(
            s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
            ["batch_id"], clean_mes_batches, dedupe_mes_batches,
        )

    assert result["status"] == "ok"
    assert sorted(result["held_files"]) == [
        "bronze/mes/batches/drop_date=2025-11-02/part.parquet",
        "bronze/mes/batches/drop_date=2025-11-03/part.parquet",
    ]
    assert "file_level_issue" in caplog.text
    assert "all_rows_quarantined" in caplog.text
    assert len(read_silver_table(s3, "test-bucket", "mes_batches")) == 1


def test_rolling_14d_quarantine_rate_alerts_without_blocking(caplog):
    processed = pd.DataFrame([
        # Old day outside 14-day window (all clean)
        {"source_table": "mes_batches", "drop_date": "2025-10-01", "rows_read": 100, "rows_quarantined": 0},
        # Recent 14-day window: 10 / 100 = 10% (> 5%)
        {"source_table": "mes_batches", "drop_date": "2025-11-10", "rows_read": 50, "rows_quarantined": 5},
    ])
    new_rows = [
        {"source_table": "mes_batches", "drop_date": "2025-11-15", "rows_read": 50, "rows_quarantined": 5},
    ]

    with caplog.at_level("WARNING", logger="build_silver"):
        alert = check_rolling_quarantine_rate(processed, new_rows, "mes_batches")

    assert alert is not None
    assert "10.0%" in alert
    assert "ALERT mes_batches" in caplog.text


def test_reconciliation_gate_catches_silently_dropped_row():
    s3 = FakeSilverS3()
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([
            _mes_row("B1", "COMPLETED", "2025-11-01T06:00:00Z", "2025-11-01", good="100"),
            _mes_row("B2", "COMPLETED", "2025-11-01T07:00:00Z", "2025-11-01", good="200"),
        ]),
    )

    # Buggy cleaner that silently drops 1 row without quarantining it
    def leaky_clean(df):
        c_df, q_df = clean_mes_batches(df)
        return c_df.iloc[:1], q_df

    result = run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], leaky_clean, dedupe_mes_batches,
    )
    assert result["status"] == "gate_failed"
    assert result["switched"] is False
    assert any(f.startswith("clean_reconciliation_mismatch:") for f in result["gate_failures"])


def test_lock_skips_concurrent_run_and_releases_after(caplog):
    s3 = FakeSilverS3()
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-01T06:00:00Z", "2025-11-01", good="100")]),
    )

    # Simulate an already-running Silver job holding the lock
    lock_key = "silver/_locks/mes_batches.lock.json"
    s3.put_object("test-bucket", lock_key, b'{"run_id": "other-run"}')

    with caplog.at_level("WARNING", logger="build_silver"):
        blocked = run_silver_table(
            s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
            ["batch_id"], clean_mes_batches, dedupe_mes_batches,
        )
    assert blocked["status"] == "skipped_locked"
    assert blocked["switched"] is False
    assert "another Silver run is already in progress" in caplog.text

    # Once the lock is gone, the next run proceeds AND releases its own lock afterward
    s3.delete_object("test-bucket", lock_key)
    ok = run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], clean_mes_batches, dedupe_mes_batches,
    )
    assert ok["status"] == "ok"
    assert lock_key not in s3.objects


def _lock_body(age):
    started = datetime.now(timezone.utc) - age
    return json.dumps({"run_id": "old-run", "started_at": started.isoformat()}).encode("utf-8")


def _seed_one_batch(s3):
    s3.seed_parquet(
        "bronze/mes/batches/drop_date=2025-11-01/part.parquet",
        pd.DataFrame([_mes_row("B1", "COMPLETED", "2025-11-01T06:00:00Z", "2025-11-01", good="100")]),
    )


def _run_mes(s3):
    return run_silver_table(
        s3, "test-bucket", "mes_batches", "bronze/mes/batches/",
        ["batch_id"], clean_mes_batches, dedupe_mes_batches,
    )


def test_fresh_lock_is_respected():
    s3 = FakeSilverS3()
    _seed_one_batch(s3)
    lock_key = "silver/_locks/mes_batches.lock.json"
    s3.put_object("test-bucket", lock_key, _lock_body(timedelta(minutes=10)))
    assert _run_mes(s3)["status"] == "skipped_locked"
    assert lock_key in s3.objects


def test_stale_lock_is_taken_over_and_logged_as_error(caplog):
    s3 = FakeSilverS3()
    _seed_one_batch(s3)
    lock_key = "silver/_locks/mes_batches.lock.json"
    s3.put_object("test-bucket", lock_key, _lock_body(LOCK_STALE_AFTER + timedelta(minutes=1)))
    with caplog.at_level("ERROR", logger="build_silver"):
        result = _run_mes(s3)
    assert result["status"] == "ok"
    assert "STALE LOCK taken over" in caplog.text
    assert lock_key not in s3.objects   # our own lock was released at the end


def test_unreadable_lock_is_treated_as_valid():
    # No started_at -> age unknown -> safe side: do not take it over
    s3 = FakeSilverS3()
    _seed_one_batch(s3)
    s3.put_object("test-bucket", "silver/_locks/mes_batches.lock.json", b"not json")
    assert _run_mes(s3)["status"] == "skipped_locked"


def test_failed_lock_release_is_logged_as_error(caplog):
    class NoDeleteS3(FakeSilverS3):
        def delete_object(self, Bucket, Key):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteObject")

    s3 = NoDeleteS3()
    with caplog.at_level("ERROR", logger="build_silver"):
        release_lock(s3, "test-bucket", "silver/_locks/mes_batches.lock.json")
    assert "LOCK NOT RELEASED" in caplog.text
    assert "AccessDenied" in caplog.text
