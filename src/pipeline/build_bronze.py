# WHAT: Build the Bronze layer in S3 by converting verified Landing CSVs into partitioned Parquet files.
# WHY: Preserves exact raw values (no cleaning yet) in a fast, compact format with audit lineage columns
#      so Silver can always be re-run cleanly and every row traces back to its exact daily drop.
#
# FLOW (Bronze Layer Checklist — per source system):
# 1. Least-privilege connection: Connect to S3 using the limited adi-pipeline profile (never admin).
# 2. Per-system manifest gate: For each (drop_date, system), check <drop_date>/<system>/manifest.json
#    exists in S3 Landing. Missing -> log & skip ONLY that system (other systems still process!).
# 3. Row count check: Read each CSV listed in that system's manifest and compare len(df) against the
#    expected count. Mismatch -> log & skip that file (never silently load a broken file).
# 4. Read raw as text: Load every column with dtype=str and keep_default_na=False so Bronze keeps
#    EXACT raw values (e.g. "-" stays "-", leading zeros are kept). Type conversion belongs in Silver.
# 5. Add audit/lineage columns: Tag every row with drop_date, source_file, and ingested_at (UTC).
# 6. Save as Parquet (idempotent path): Write to bronze/<system>/<table>/drop_date=<date>/part.parquet
#    and skip files already built unless overwrite=True.

import io  # WHY: lets us read CSV bytes and write Parquet bytes in memory without creating temp files on disk
import json  # WHY: parses manifest.json from S3 into a Python dict
from concurrent.futures import ThreadPoolExecutor  # WHY: build days in parallel
from datetime import datetime, timezone  # WHY: UTC ingestion time for audit trail

import boto3  # WHY: AWS SDK so Python can read from S3 Landing and write to S3 Bronze
import pandas as pd  # WHY: reads CSVs into tables and writes Parquet cleanly
from botocore.exceptions import ClientError  # WHY: tell "not found" from AWS errors

# Config kept at the top so dev/prod values are easy to swap later
BUCKET_NAME = "agentic-deviation-investigator-dev-2026"
AWS_PROFILE = "adi-pipeline"  # WHY: limited role badge — never run ETL with the default admin user
LANDING_PREFIX = "landing/drops"
BRONZE_PREFIX = "bronze"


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


# WHAT: Turn a Landing CSV path like "historian/assembly_summary.csv" into a partitioned Bronze key.
# WHY: drop_date=YYYY-MM-DD/ partitioning lets DuckDB/pandas read just 1 day or month instead of 2 years.
def make_bronze_key(rel_path, drop_date):
    table_path = rel_path.removesuffix(".csv")  # "historian/assembly_summary"
    return f"{BRONZE_PREFIX}/{table_path}/drop_date={drop_date}/part.parquet"


# WHAT: List all existing object keys under an S3 prefix in bulk using pagination.
# WHY: One paginated listing takes ~10 API calls instead of 8,846 separate head_object calls (way faster!).
def list_existing_keys(s3_client, bucket, prefix):
    keys = set()
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            keys.add(obj["Key"])
    return keys


# WHAT: Convert one source system's verified Landing CSVs for one day into Bronze Parquet files.
# WHY: Per-system gating means a late or broken historian drop never blocks mes, autoclave, etc.
def build_bronze_for_system(
    drop_date,
    system,
    s3_client,
    bucket=BUCKET_NAME,
    overwrite=False,
    existing_landing_keys=None,
    existing_bronze_keys=None,
):
    manifest_key = f"{LANDING_PREFIX}/{drop_date}/{system}/manifest.json"

    # Step 2: Manifest gate — do not touch this system's day unless its manifest.json exists in S3 Landing
    if existing_landing_keys is not None:
        has_manifest = manifest_key in existing_landing_keys
    else:
        has_manifest = s3_key_exists(s3_client, bucket, manifest_key)

    if not has_manifest:
        print(f"SKIP {drop_date}/{system}: missing manifest.json in S3 Landing")
        return {
            "drop_date": drop_date,
            "system": system,
            "status": "skipped_missing_manifest",
            "written": 0,
            "skipped": 0,
            "failed": 0,
        }

    manifest_obj = s3_client.get_object(Bucket=bucket, Key=manifest_key)
    manifest = json.loads(manifest_obj["Body"].read().decode("utf-8"))
    expected_files = manifest["files"]  # dict: {"batches.csv": 3, ...}

    written_count = 0
    skipped_count = 0
    failed_count = 0

    for filename, expected_rows in expected_files.items():
        rel_path = f"{system}/{filename}"
        bronze_key = make_bronze_key(rel_path, drop_date)

        # Idempotency check: skip if this Parquet partition already exists
        if existing_bronze_keys is not None:
            already_exists = bronze_key in existing_bronze_keys
        else:
            already_exists = s3_key_exists(s3_client, bucket, bronze_key)

        if not overwrite and already_exists:
            skipped_count += 1
            continue

        landing_key = f"{LANDING_PREFIX}/{drop_date}/{rel_path}"

        # Download CSV bytes into memory
        csv_obj = s3_client.get_object(Bucket=bucket, Key=landing_key)
        csv_bytes = csv_obj["Body"].read()

        # Step 4: Read EVERYTHING as raw text — no silent type guessing or NA conversion
        df = pd.read_csv(io.BytesIO(csv_bytes), dtype=str, keep_default_na=False)

        # Step 3: Row count check against this system's manifest.json
        actual_rows = len(df)
        if actual_rows != expected_rows:
            print(
                f"  FAIL {landing_key}: expected {expected_rows} rows, got {actual_rows} — skipped"
            )
            failed_count += 1
            continue

        # Step 5: Add audit/lineage columns (UTC timestamp for GMP traceability)
        ingested_at = datetime.now(timezone.utc).isoformat()
        df["drop_date"] = drop_date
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

    return {
        "drop_date": drop_date,
        "system": system,
        "status": "ok" if failed_count == 0 else "partial_failure",
        "written": written_count,
        "skipped": skipped_count,
        "failed": failed_count,
    }


# WHAT: Build Bronze Parquet files for ALL (drop_date, system) pairs that have a manifest in S3 Landing.
# WHY: Bulk listing + ThreadPoolExecutor avoids thousands of slow sequential head_object calls,
#      and per-system manifests isolate failures to one system instead of blocking the whole day.
def build_all_bronze(s3_client, bucket=BUCKET_NAME, overwrite=False, max_workers=10):
    print("Listing existing S3 keys in Landing and Bronze...")
    landing_keys = list_existing_keys(s3_client, bucket, f"{LANDING_PREFIX}/")
    bronze_keys = list_existing_keys(s3_client, bucket, f"{BRONZE_PREFIX}/")

    # Extract every unique (drop_date, system) pair that has its own manifest.json in S3 Landing
    pairs = []
    for key in landing_keys:
        parts = key.split("/")
        # key looks like "landing/drops/2024-10-01/historian/manifest.json" (5 parts)
        if len(parts) == 5 and parts[4] == "manifest.json":
            drop_date = parts[2]
            system = parts[3]
            pairs.append((drop_date, system))
    pairs = sorted(pairs)

    print(
        f"Found {len(pairs)} (day, system) manifests in Landing "
        f"({len(bronze_keys)} existing Bronze files)"
    )

    total_written = 0
    total_skipped = 0
    total_failed = 0
    problem_pairs = []
    done_pairs = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = []
        for drop_date, system in pairs:
            future = executor.submit(
                build_bronze_for_system,
                drop_date,
                system,
                s3_client,
                bucket=bucket,
                overwrite=overwrite,
                existing_landing_keys=landing_keys,
                existing_bronze_keys=bronze_keys,
            )
            futures.append(((drop_date, system), future))

        for (drop_date, system), future in futures:
            result = future.result()
            total_written += result["written"]
            total_skipped += result["skipped"]
            total_failed += result["failed"]
            done_pairs += 1

            if result["status"] != "ok":
                problem_pairs.append((drop_date, system, result["status"], result["failed"]))

            if done_pairs % 250 == 0 or done_pairs == len(pairs):
                print(
                    f"Progress: {done_pairs}/{len(pairs)} system-drops "
                    f"(written={total_written}, skipped={total_skipped}, failed={total_failed})"
                )

    print("\n=== BRONZE SUMMARY ===")
    print(f"System-drops processed: {len(pairs)}")
    print(f"Files written:          {total_written}")
    print(f"Files skipped:          {total_skipped}")
    print(f"Files failed:           {total_failed}")
    for day, system, status, failed in problem_pairs:
        print(f"  - {day}/{system}: {status} (failed={failed})")

    return {
        "system_drops": len(pairs),
        "written": total_written,
        "skipped": total_skipped,
        "failed": total_failed,
        "problem_pairs": problem_pairs,
    }


if __name__ == "__main__":
    client = make_s3_client()
    build_all_bronze(client)
