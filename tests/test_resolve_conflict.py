# WHAT: Unit tests for src/pipeline/resolve_conflict.py (approve -> v2, deny -> stays in conflicts).
# WHY: Proves D-014 + D-016 audit trail works safely without touching real AWS S3.

import io
import json

import pytest

from src.pipeline.resolve_conflict import resolve_conflict


class FakeConflictS3:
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

    def copy_object(self, Bucket, CopySource, Key):
        self.objects[Key] = self.objects[CopySource["Key"]]

    def list_objects_v2(self, Bucket, Prefix, MaxKeys=1000):
        matches = [k for k in self.objects if k.startswith(Prefix)]
        return {"KeyCount": len(matches[:MaxKeys])}


def _seed_pending_conflict(s3):
    orig_key = "landing/drops/2024-10-01/mes/batches.csv"
    conflict_key = "landing/conflicts/2024-10-01/mes/batches__20261228T090000Z__deadbeef.csv"
    sidecar_key = f"{conflict_key}.conflict.json"

    s3.seed(orig_key, "batch_id,status\nB001,OPEN\n")
    s3.seed(conflict_key, "batch_id,status\nB001,CLOSED\n")
    s3.seed(
        sidecar_key,
        {
            "status": "pending",
            "when_received": "2026-12-28T09:00:00+00:00",
            "drop_date": "2024-10-01",
            "system": "mes",
            "original_file": orig_key,
            "conflict_file": conflict_key,
            "original_size": 28,
            "new_size": 30,
            "original_etag": "11111111",
            "new_md5": "deadbeef",
            "reason": "size_mismatch",
        },
    )
    return orig_key, conflict_key, sidecar_key


def test_approve_conflict_promotes_to_v2_and_keeps_original():
    s3 = FakeConflictS3()
    orig_key, conflict_key, sidecar_key = _seed_pending_conflict(s3)

    updated = resolve_conflict(
        s3,
        "test-bucket",
        sidecar_key,
        decision="approved",
        reviewer="vernika",
        reason_note="Confirmed corrected export with MES team",
        row_count=1,
    )

    assert updated["status"] == "approved"
    assert updated["promoted_version"] == 2
    assert updated["promoted_to"] == "landing/drops/2024-10-01/v2/mes/batches.csv"
    assert updated["reviewed_by"] == "vernika"
    assert "reviewed_at" in updated

    # Original v1 stays untouched
    assert s3.objects[orig_key].decode("utf-8") == "batch_id,status\nB001,OPEN\n"
    # New v2 file + v2 manifest exist
    assert s3.objects[updated["promoted_to"]].decode("utf-8") == "batch_id,status\nB001,CLOSED\n"
    v2_manifest = json.loads(s3.objects[updated["promoted_manifest"]].decode("utf-8"))
    assert v2_manifest == {
        "drop_date": "2024-10-01",
        "system": "mes",
        "version": 2,
        "files": {"batches.csv": 1},
    }

    # Double-resolving MUST fail
    with pytest.raises(ValueError, match="already 'approved'"):
        resolve_conflict(s3, "test-bucket", sidecar_key, "denied", "vernika", "oops")


def test_deny_conflict_keeps_file_in_conflicts_with_denied_status():
    s3 = FakeConflictS3()
    orig_key, conflict_key, sidecar_key = _seed_pending_conflict(s3)

    updated = resolve_conflict(
        s3,
        "test-bucket",
        sidecar_key,
        decision="denied",
        reviewer="vernika",
        reason_note="Wrong export sent by mistake",
    )

    assert updated["status"] == "denied"
    assert updated["reviewed_by"] == "vernika"
    assert updated["reason_note"] == "Wrong export sent by mistake"
    # File stays in conflicts/ as evidence; nothing created in v2/
    assert conflict_key in s3.objects
    assert "landing/drops/2024-10-01/v2/mes/batches.csv" not in s3.objects
    # Original stays untouched
    assert s3.objects[orig_key].decode("utf-8") == "batch_id,status\nB001,OPEN\n"
