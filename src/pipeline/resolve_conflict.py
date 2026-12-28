# WHAT: Approve or deny a Landing conflict (D-014 + D-016).
# WHY: Keeps the system detecting/holding while a person decides, and records every decision for GMP audit.
#
# FLOW (Conflict Resolution Checklist):
# 1. Read the <conflict_file>.conflict.json sidecar from S3 and verify status is still "pending"
#    (prevents double-approving or accidentally overwriting a past decision).
# 2. If APPROVED:
#    - Find the next unused version folder for that (drop_date, system): v2, v3, ...
#    - Copy the conflicting file to landing/drops/<date>/v<N>/<system>/<filename> (original v1 untouched!).
#    - Write a new manifest.json inside landing/drops/<date>/v<N>/<system>/ listing ONLY the corrected
#      file (uploaded LAST so Bronze knows the correction is complete).
#    - Update the sidecar JSON to status="approved" with reviewed_by, reviewed_at, reason_note, promoted_to.
# 3. If DENIED:
#    - Keep the file sitting in landing/conflicts/ as permanent audit evidence (never deleted!).
#    - Update the sidecar JSON to status="denied" with reviewed_by, reviewed_at, reason_note.

from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from src.pipeline.upload_landing import (
    S3_PREFIX,
    make_s3_client,
)

logger = logging.getLogger("resolve_conflict")


# WHAT: Load a conflict sidecar JSON from S3.
def _read_json(s3_client, bucket, key):
    obj = s3_client.get_object(Bucket=bucket, Key=key)
    return json.loads(obj["Body"].read().decode("utf-8"))


# WHAT: Save updated JSON back to S3.
def _write_json(s3_client, bucket, key, data):
    s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(data, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


# WHAT: Find the next unused version number (v2, v3, ...) for a (drop_date, system).
# WHY: Never overwrite a previously approved v2 correction if a v3 correction arrives later.
def next_version_number(s3_client, bucket, drop_date, system):
    version = 2
    while True:
        prefix = f"{S3_PREFIX}/{drop_date}/v{version}/{system}/"
        resp = s3_client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
        if resp.get("KeyCount", 0) == 0:
            return version
        version += 1


# WHAT: Approve or deny a pending conflict, updating its sidecar JSON with the audit record.
# WHY: Approved -> promoted to landing/drops/<date>/v<N>/<system>/ (D-016).
#      Denied   -> stays in landing/conflicts/ as evidence with status="denied".
def resolve_conflict(
    s3_client,
    bucket,
    sidecar_key,
    decision,
    reviewer,
    reason_note,
    row_count=None,
):
    if decision not in ("approved", "denied"):
        raise ValueError(f"decision must be 'approved' or 'denied', got {decision!r}")

    sidecar = _read_json(s3_client, bucket, sidecar_key)

    # Guardrail: never silently change a decision that was already made
    if sidecar.get("status") != "pending":
        raise ValueError(
            f"Conflict {sidecar_key} is already {sidecar.get('status')!r}, not 'pending'"
        )

    reviewed_at = datetime.now(timezone.utc).isoformat()
    sidecar["status"] = decision
    sidecar["reviewed_by"] = reviewer
    sidecar["reviewed_at"] = reviewed_at
    sidecar["reason_note"] = reason_note

    if decision == "denied":
        # File stays inside landing/conflicts/ as permanent evidence
        _write_json(s3_client, bucket, sidecar_key, sidecar)
        logger.info("DENIED conflict %s by %s (%s)", sidecar_key, reviewer, reason_note)
        return sidecar

    # decision == "approved" -> promote to next version folder (v2, v3, ...)
    drop_date = sidecar["drop_date"]
    system = sidecar["system"]
    original_filename = Path(sidecar["original_file"]).name
    conflict_key = sidecar["conflict_file"]

    version = next_version_number(s3_client, bucket, drop_date, system)
    version_folder = f"{S3_PREFIX}/{drop_date}/v{version}/{system}"
    promoted_key = f"{version_folder}/{original_filename}"
    manifest_key = f"{version_folder}/manifest.json"

    # 1. Copy conflicting file into landing/drops/<date>/v<N>/<system>/<filename>
    s3_client.copy_object(
        Bucket=bucket,
        CopySource={"Bucket": bucket, "Key": conflict_key},
        Key=promoted_key,
    )

    # 2. Write v<N>/manifest.json LAST listing only the corrected file
    manifest = {
        "drop_date": drop_date,
        "system": system,
        "version": version,
        "files": {original_filename: row_count},
    }
    _write_json(s3_client, bucket, manifest_key, manifest)

    # 3. Record promotion details in the conflict sidecar
    sidecar["promoted_version"] = version
    sidecar["promoted_to"] = promoted_key
    sidecar["promoted_manifest"] = manifest_key
    _write_json(s3_client, bucket, sidecar_key, sidecar)

    logger.info(
        "APPROVED conflict %s by %s -> %s (version=%d)",
        sidecar_key,
        reviewer,
        promoted_key,
        version,
    )
    return sidecar
