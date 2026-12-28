# WHAT: Build the Bronze layer in S3 by converting verified Landing CSVs into partitioned Parquet files.
# WHY: Preserves exact raw values (no cleaning yet) in a fast, compact format with audit lineage columns
#      so Silver can always be re-run cleanly and every row traces back to its exact daily drop.
#
# FLOW (Bronze Layer Checklist — per source system, version-aware per D-016):
# 1. Least-privilege connection: Connect to S3 using the limited adi-pipeline profile (never admin).
# 2. Per-system manifest gate: For each (drop_date, system, version), check its manifest.json exists
#    in S3 Landing:
#      - v1: landing/drops/<date>/<system>/manifest.json
#      - v2+: landing/drops/<date>/v<N>/<system>/manifest.json
#    Missing -> log & skip ONLY that system (other systems still process!).
# 3. Manifest metadata & row count checks:
#    - Verify manifest.json's drop_date and system match the folder (mismatch -> quarantine manifest & hold).
#    - Compare len(df) against expected rows in manifest (mismatch -> quarantine CSV + .quarantine.json).
#    - Wrap each CSV in try/except so one corrupt file is quarantined while other CSVs in the same system load.
# 4. Read raw as text: Load every column with dtype=str and keep_default_na=False so Bronze keeps
#    EXACT raw values (e.g. "-" stays "-", leading zeros are kept). Type conversion belongs in Silver.
# 5. Add audit/lineage columns: Tag every row with drop_date, version, source_file, and ingested_at (UTC).
# 6. Save as Parquet (idempotent, append-only path):
#      - v1:  bronze/<system>/<table>/drop_date=<date>/part.parquet (backward-compatible)
#      - v2+: bronze/<system>/<table>/drop_date=<date>/version=<N>/part.parquet (never overwrites v1!)
#    Always skip partitions already built (no global overwrite flag — corrections come as v2+!).
# 7. Structured logging & failure isolation: Python logging writes to stdout (CloudWatch in AWS) +
#    logs/bronze.log locally. Bad files/systems are isolated and logged; fatal S3 errors stop fast.
# 8. Permanent run receipt: Save a JSON summary to bronze/_runs/<UTC>.json after every run.

import io  # WHY: lets us read CSV bytes and write Parquet bytes in memory without creating temp files on disk
import json  # WHY: parses manifest.json from S3 and writes JSON run records
import logging  # WHY: replaces print() so logs work locally AND flow straight into CloudWatch in AWS
from concurrent.futures import ThreadPoolExecutor  # WHY: build days in parallel
from datetime import datetime, timezone  # WHY: UTC ingestion time for audit trail
from pathlib import Path  # WHY: handles Windows/Linux paths cleanly

import boto3  # WHY: AWS SDK so Python can read from S3 Landing and write to S3 Bronze
import pandas as pd  # WHY: reads CSVs into tables and writes Parquet cleanly
from botocore.exceptions import ClientError  # WHY: tell "not found" from AWS errors

# Config kept at the top so dev/prod values are easy to swap later
BUCKET_NAME = "agentic-deviation-investigator-dev-2026"
AWS_PROFILE = "adi-pipeline"  # WHY: limited role badge — never run ETL with the default admin user
LANDING_PREFIX = "landing/drops"
BRONZE_PREFIX = "bronze"
BRONZE_QUARANTINE_PREFIX = "bronze/quarantine"  # WHY: isolates bad/mismatched files for engineer review
BRONZE_RUNS_PREFIX = "bronze/_runs"  # WHY: permanent JSON receipt of every Bronze run (GMP audit trail)
LOG_FILE = Path("logs/bronze.log")

# Infra/auth errors that affect ALL systems — fail fast instead of spamming thousands of errors
FATAL_S3_ERROR_CODES = ("NoSuchBucket", "AccessDenied", "InvalidAccessKeyId", "ExpiredToken")


# WHAT: Set up Python logging to write to BOTH terminal (stdout) and logs/bronze.log.
# WHY: In AWS (ECS/Lambda), stdout is captured automatically by CloudWatch Logs — no code change needed.
def setup_logging(log_file=LOG_FILE):
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("build_bronze")
    log.setLevel(logging.INFO)
    if log.handlers:
        return log

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    log.addHandler(console_handler)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    log.addHandler(file_handler)

    return log


logger = setup_logging()


# WHAT: Create an S3 client using our least-privilege AWS CLI profile.
# WHY: Session proves who we are via default, then assumes adi-pipeline-role for limited S3 access.
def make_s3_client(profile_name=AWS_PROFILE):
    session = boto3.Session(profile_name=profile_name)
    return session.client("s3")


# WHAT: Check if an S3 key already exists (metadata only, no download).
# WHY: Used for both the manifest gate and skipping Bronze Parquet files that are already built.
def s3_key_exists(s3_client, bucket, s3_key):
    try:
        s3_client.head_object(Bucket=bucket, Key=s3_key)
        return True
    except ClientError as err:
        code = err.response["Error"]["Code"]
        if code in ("404", "NoSuchKey"):
            return False
        # WHY: any other error (AccessDenied, network failure) is real — fail loudly
        raise


# WHAT: Build the Landing prefix for a (drop_date, system, version).
# WHY: v1 lives at landing/drops/<date>/<system>; approved corrections live at .../v<N>/<system> (D-016).
def make_landing_folder(drop_date, system, version=1):
    if version == 1:
        return f"{LANDING_PREFIX}/{drop_date}/{system}"
    return f"{LANDING_PREFIX}/{drop_date}/v{version}/{system}"


# WHAT: Turn a Landing CSV path like "historian/assembly_summary.csv" into a partitioned Bronze key.
# WHY: v1 keeps the existing path; v2+ gets version=<N>/ so approved corrections NEVER overwrite v1 (D-016).
def make_bronze_key(rel_path, drop_date, version=1):
    table_path = rel_path.removesuffix(".csv")  # "historian/assembly_summary"
    if version == 1:
        return f"{BRONZE_PREFIX}/{table_path}/drop_date={drop_date}/part.parquet"
    return f"{BRONZE_PREFIX}/{table_path}/drop_date={drop_date}/version={version}/part.parquet"


# WHAT: Parse a Landing manifest key into (drop_date, system, version), or None if not a system manifest.
# WHY: Supports both v1 (5 parts) and approved corrections v2/v3/... (6 parts) while ignoring old day-level manifests.
def parse_manifest_key(key):
    parts = key.split("/")
    # v1: landing/drops/2024-10-01/historian/manifest.json (5 parts)
    if len(parts) == 5 and parts[4] == "manifest.json":
        return (parts[2], parts[3], 1)
    # v2+: landing/drops/2024-10-01/v2/historian/manifest.json (6 parts)
    if len(parts) == 6 and parts[5] == "manifest.json" and parts[3].startswith("v") and parts[3][1:].isdigit():
        version = int(parts[3][1:])
        if version >= 2:
            return (parts[2], parts[4], version)
    return None


# WHAT: List all existing object keys under an S3 prefix in bulk using pagination.
# WHY: One paginated listing takes ~10 API calls instead of 8,846 separate head_object calls (way faster!).
def list_existing_keys(s3_client, bucket, prefix):
    keys = set()
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            keys.add(obj["Key"])
    return keys


# WHAT: Copy a mismatched/invalid file + a .quarantine.json audit note into bronze/quarantine/<date>/<system>/.
# WHY: Never silently drop bad data — engineers need the file, date, system, and exact reason to fix it.
def quarantine_bronze_file(
    s3_client,
    bucket,
    drop_date,
    system,
    version,
    filename,
    source_key,
    raw_bytes,
    reason,
    details,
):
    quarantine_key = f"{BRONZE_QUARANTINE_PREFIX}/{drop_date}/{system}/{filename}"
    sidecar_key = f"{quarantine_key}.quarantine.json"

    s3_client.put_object(Bucket=bucket, Key=quarantine_key, Body=raw_bytes)

    record = {
        "quarantined_at": datetime.now(timezone.utc).isoformat(),
        "drop_date": drop_date,
        "system": system,
        "version": version,
        "source_file": source_key,
        "quarantine_file": quarantine_key,
        "reason": reason,
        "details": details,
    }
    s3_client.put_object(
        Bucket=bucket,
        Key=sidecar_key,
        Body=json.dumps(record, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    logger.warning(
        "QUARANTINED %s/v%d/%s/%s (%s): %s -> %s",
        drop_date,
        version,
        system,
        filename,
        reason,
        details,
        quarantine_key,
    )
    return quarantine_key


# WHAT: Convert one source system's verified Landing CSVs for one (day, version) into Bronze Parquet files.
# WHY: Per-system gating means a late or broken drop never blocks other systems, and version=2+ keeps
#      approved corrections strictly append-only alongside v1 (D-016).
def build_bronze_for_system(
    drop_date,
    system,
    s3_client,
    bucket=BUCKET_NAME,
    version=1,
    existing_landing_keys=None,
    existing_bronze_keys=None,
):
    landing_folder = make_landing_folder(drop_date, system, version=version)
    manifest_key = f"{landing_folder}/manifest.json"

    # Step 2: Manifest gate — do not touch this (day, system, version) unless its manifest exists in Landing
    if existing_landing_keys is not None:
        has_manifest = manifest_key in existing_landing_keys
    else:
        has_manifest = s3_key_exists(s3_client, bucket, manifest_key)

    if not has_manifest:
        logger.warning("SKIP %s/v%d/%s: missing manifest.json in S3 Landing", drop_date, version, system)
        return {
            "drop_date": drop_date,
            "system": system,
            "version": version,
            "status": "skipped_missing_manifest",
            "written": 0,
            "skipped": 0,
            "failed": 0,
        }

    manifest_obj = s3_client.get_object(Bucket=bucket, Key=manifest_key)
    manifest_bytes = manifest_obj["Body"].read()
    manifest = json.loads(manifest_bytes.decode("utf-8"))

    # Verify manifest.json matches the folder's drop_date and system (catch misplaced/wrong manifests)
    manifest_date = manifest.get("drop_date")
    manifest_system = manifest.get("system")
    if (manifest_date is not None and manifest_date != drop_date) or (
        manifest_system is not None and manifest_system != system
    ):
        quarantine_bronze_file(
            s3_client,
            bucket,
            drop_date,
            system,
            version,
            "manifest.json",
            manifest_key,
            manifest_bytes,
            reason="manifest_metadata_mismatch",
            details={
                "folder_drop_date": drop_date,
                "manifest_drop_date": manifest_date,
                "folder_system": system,
                "manifest_system": manifest_system,
            },
        )
        return {
            "drop_date": drop_date,
            "system": system,
            "version": version,
            "status": "quarantined_manifest_mismatch",
            "written": 0,
            "skipped": 0,
            "failed": 1,
        }

    expected_files = manifest["files"]  # dict: {"batches.csv": 3, ...}

    written_count = 0
    skipped_count = 0
    failed_count = 0

    for filename, expected_rows in expected_files.items():
        rel_path = f"{system}/{filename}"
        bronze_key = make_bronze_key(rel_path, drop_date, version=version)

        # Idempotency check: skip if this Parquet partition already exists (never overwrite — corrections use v2+)
        if existing_bronze_keys is not None:
            already_exists = bronze_key in existing_bronze_keys
        else:
            already_exists = s3_key_exists(s3_client, bucket, bronze_key)

        if already_exists:
            skipped_count += 1
            continue

        landing_key = f"{landing_folder}/{filename}"
        csv_bytes = b""

        try:
            # Download CSV bytes into memory
            csv_obj = s3_client.get_object(Bucket=bucket, Key=landing_key)
            csv_bytes = csv_obj["Body"].read()

            # Step 4: Read EVERYTHING as raw text — no silent type guessing or NA conversion
            df = pd.read_csv(io.BytesIO(csv_bytes), dtype=str, keep_default_na=False)

            # Step 3: Row count check against this system's manifest.json — quarantine on mismatch
            actual_rows = len(df)
            if expected_rows is not None and actual_rows != expected_rows:
                quarantine_bronze_file(
                    s3_client,
                    bucket,
                    drop_date,
                    system,
                    version,
                    filename,
                    landing_key,
                    csv_bytes,
                    reason="row_count_mismatch",
                    details={"expected_rows": expected_rows, "actual_rows": actual_rows},
                )
                failed_count += 1
                continue

            # Step 5: Add audit/lineage columns (UTC timestamp + version for GMP traceability)
            ingested_at = datetime.now(timezone.utc).isoformat()
            df["drop_date"] = drop_date
            df["version"] = str(version)
            df["source_file"] = landing_key
            df["ingested_at"] = ingested_at

            # Step 6: Write DataFrame to Parquet bytes in memory, then upload to S3 Bronze
            parquet_buffer = io.BytesIO()
            df.to_parquet(parquet_buffer, index=False, engine="pyarrow")
            parquet_buffer.seek(0)  # WHY: rewind buffer cursor to the start before uploading

            s3_client.put_object(
                Bucket=bucket,
                Key=bronze_key,
                Body=parquet_buffer.getvalue(),
            )
            written_count += 1
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code in FATAL_S3_ERROR_CODES:
                raise
            quarantine_bronze_file(
                s3_client,
                bucket,
                drop_date,
                system,
                version,
                filename,
                landing_key,
                csv_bytes,
                reason=f"s3_error_{code}",
                details={"error": str(err)},
            )
            failed_count += 1
        except Exception as err:
            # Per-file isolation: one corrupt/unreadable CSV must NOT block the other CSVs in this system
            quarantine_bronze_file(
                s3_client,
                bucket,
                drop_date,
                system,
                version,
                filename,
                landing_key,
                csv_bytes,
                reason=f"parse_error_{type(err).__name__}",
                details={"error": str(err)},
            )
            failed_count += 1

    return {
        "drop_date": drop_date,
        "system": system,
        "version": version,
        "status": "ok" if failed_count == 0 else "partial_failure",
        "written": written_count,
        "skipped": skipped_count,
        "failed": failed_count,
    }


# WHAT: Write a permanent JSON receipt of one Bronze run to bronze/_runs/<UTC>.json.
# WHY: Terminal output disappears — this gives GMP audits and dashboards a queryable record in S3.
def write_bronze_run_record(s3_client, bucket, summary):
    run_time = datetime.now(timezone.utc)
    run_stamp = run_time.strftime("%Y%m%dT%H%M%SZ")
    run_key = f"{BRONZE_RUNS_PREFIX}/{run_stamp}.json"

    record = {
        "run_time_utc": run_time.isoformat(),
        "system_drops_processed": summary["system_drops"],
        "files_written": summary["written"],
        "files_skipped": summary["skipped"],
        "files_failed": summary["failed"],
        "problem_entries": [
            {"drop_date": day, "system": system, "version": version, "status": status, "failed": failed}
            for day, system, version, status, failed in summary["problem_entries"]
        ],
    }

    s3_client.put_object(
        Bucket=bucket,
        Key=run_key,
        Body=json.dumps(record, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    logger.info("Bronze run record saved: %s", run_key)
    return run_key


# WHAT: Build Bronze Parquet files for ALL (drop_date, system, version) manifests in S3 Landing.
# WHY: Bulk listing + ThreadPoolExecutor avoids thousands of slow sequential head_object calls,
#      and per-system manifests isolate failures while automatically picking up v2/v3/... corrections!
def build_all_bronze(s3_client, bucket=BUCKET_NAME, max_workers=10):
    logger.info("Listing existing S3 keys in Landing and Bronze...")
    landing_keys = list_existing_keys(s3_client, bucket, f"{LANDING_PREFIX}/")
    bronze_keys = list_existing_keys(s3_client, bucket, f"{BRONZE_PREFIX}/")

    # Extract every unique (drop_date, system, version) manifest in S3 Landing
    entries = []
    for key in landing_keys:
        parsed = parse_manifest_key(key)
        if parsed is not None:
            entries.append(parsed)
    entries = sorted(entries)

    logger.info(
        "Found %d (day, system, version) manifests in Landing (%d existing Bronze files)",
        len(entries),
        len(bronze_keys),
    )

    total_written = 0
    total_skipped = 0
    total_failed = 0
    problem_entries = []
    done_entries = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = []
        for drop_date, system, version in entries:
            future = executor.submit(
                build_bronze_for_system,
                drop_date,
                system,
                s3_client,
                bucket=bucket,
                version=version,
                existing_landing_keys=landing_keys,
                existing_bronze_keys=bronze_keys,
            )
            futures.append(((drop_date, system, version), future))

        for (drop_date, system, version), future in futures:
            done_entries += 1
            try:
                result = future.result()
            except ClientError as err:
                code = err.response["Error"]["Code"]
                if code in FATAL_S3_ERROR_CODES:
                    logger.critical("FATAL S3 error (%s) on %s/v%d/%s — stopping whole run", code, drop_date, version, system)
                    raise
                logger.exception("FAILED %s/v%d/%s: %s", drop_date, version, system, err)
                problem_entries.append((drop_date, system, version, f"error: {code}", 1))
                total_failed += 1
                continue
            except Exception as err:
                logger.exception("FAILED %s/v%d/%s: %s", drop_date, version, system, err)
                problem_entries.append((drop_date, system, version, f"error: {type(err).__name__}", 1))
                total_failed += 1
                continue

            total_written += result["written"]
            total_skipped += result["skipped"]
            total_failed += result["failed"]

            if result["status"] != "ok":
                problem_entries.append((drop_date, system, version, result["status"], result["failed"]))

            if done_entries % 250 == 0 or done_entries == len(entries):
                logger.info(
                    "Progress: %d/%d system-drops (written=%d, skipped=%d, failed=%d)",
                    done_entries,
                    len(entries),
                    total_written,
                    total_skipped,
                    total_failed,
                )

    logger.info("=== BRONZE SUMMARY ===")
    logger.info("System-drops processed: %d", len(entries))
    logger.info("Files written:          %d", total_written)
    logger.info("Files skipped:          %d", total_skipped)
    logger.info("Files failed:           %d", total_failed)
    for day, system, version, status, failed in problem_entries:
        logger.warning("  - %s/v%d/%s: %s (failed=%d)", day, version, system, status, failed)

    summary = {
        "system_drops": len(entries),
        "written": total_written,
        "skipped": total_skipped,
        "failed": total_failed,
        "problem_entries": problem_entries,
    }
    write_bronze_run_record(s3_client, bucket, summary)
    return summary


if __name__ == "__main__":
    client = make_s3_client()
    build_all_bronze(client)
