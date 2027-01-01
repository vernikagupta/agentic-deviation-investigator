# WHAT: S3 runner for the Gold layer (docs/GOLD_DESIGN.md).
# WHY: Reads the live Silver tables, builds the 4 Gold tables (gold_tables.py), checks them, and publishes
#      them with the same safe pattern as Silver: write to a new run folder, check, then switch _current.json.
#
# FLOW:
# 1. Take the Gold lock (only one Gold run at a time; a second run is skipped and logged).
# 2. Read every Silver table Gold needs via its _current.json pointer (including the _history tables).
#    A missing Silver table -> stop the run (Gold would be silently incomplete).
# 3. Build the 4 Gold tables. Gold is a FULL REBUILD each run: small tables, and always the same result for
#    the same Silver, so re-runs are safe (idempotent by construction).
# 4. Gate checks per table: not empty, unique key, and (for gold_assemblies) one row per Silver assembly.
#    Any failure -> do NOT switch; users keep the last good Gold.
# 5. Write gold/<table>/run=<run_id>/part.parquet, then switch gold/<table>/_current.json.
# 6. Write a run record to gold/_runs/<run_id>.json.

import io
import json
import logging
from datetime import datetime, timezone

import pandas as pd
from botocore.exceptions import ClientError

from src.pipeline.build_silver import BUCKET_NAME, make_s3_client, read_silver_table
from src.pipeline.gold_tables import build_all_gold, load_spec_limits

GOLD_PREFIX = "gold"
GOLD_RUNS_PREFIX = "gold/_runs"
GOLD_LOCK_KEY = "gold/_locks/gold.lock.json"

SILVER_TABLES_NEEDED = [
    "historian_assembly_summary",
    "historian_post_use_tests",
    "historian_cart_alarms",
    "mes_batches",
    "erp_material_movements",
    "qc_incoming_inspection",
    "autoclave_cycles",
    "cmms_work_orders",
    "cmms_work_orders_history",
    "qms_deviations",
    "qms_deviations_history",
    "line_tyvek_removal_alarms",
    "line_filling_checks",
    "line_stoppering_checks",
    "environment_room_conditions",
]

# The business key of each Gold table (must be unique)
GOLD_KEYS = {
    "gold_assemblies": ["assembly_id"],
    "gold_batches": ["batch_id"],
    "gold_station_daily": ["date", "station_type", "station_id", "metric"],
    "gold_events": ["event_id"],
}

logger = logging.getLogger("build_gold")


# WHAT: Check one Gold table before it is published. Returns a list of failure messages (empty = OK).
# WHY: Same idea as the Silver gates: never switch users to a table that is empty or has duplicate keys.
def run_gold_gate_checks(table_name, df, silver):
    failures = []
    if df.empty:
        failures.append(f"{table_name}: table is empty")
        return failures

    key_cols = GOLD_KEYS[table_name]
    duplicates = int(df.duplicated(subset=key_cols).sum())
    if duplicates > 0:
        failures.append(f"{table_name}: {duplicates} duplicate keys on {key_cols}")

    # One assembly in Silver = one row in Gold (no fan-out from joins)
    if table_name == "gold_assemblies":
        expected = len(silver["historian_assembly_summary"])
        if len(df) != expected:
            failures.append(f"gold_assemblies: {len(df)} rows, expected {expected} (one per Silver assembly)")

    if table_name == "gold_batches":
        expected = len(silver["mes_batches"])
        if len(df) != expected:
            failures.append(f"gold_batches: {len(df)} rows, expected {expected} (one per Silver batch)")

    return failures


# WHAT: Take the Gold lock with "create only if missing". Returns True if we got it.
def acquire_gold_lock(s3_client, bucket, run_id):
    body = json.dumps({"run_id": run_id, "started_at": datetime.now(timezone.utc).isoformat()}).encode("utf-8")
    try:
        s3_client.put_object(Bucket=bucket, Key=GOLD_LOCK_KEY, Body=body, IfNoneMatch="*")
        return True
    except ClientError as err:
        if err.response["Error"]["Code"] in ("PreconditionFailed", "412"):
            return False
        raise


def release_gold_lock(s3_client, bucket):
    try:
        s3_client.delete_object(Bucket=bucket, Key=GOLD_LOCK_KEY)
    except ClientError as err:
        # Note: adi-pipeline role has no s3:DeleteObject; log clearly so an operator knows if delete is blocked
        logger.warning("Could not delete lock %s (%s)", GOLD_LOCK_KEY, err.response["Error"]["Code"])


# WHAT: Read the live Gold table via its pointer (for agents, notebooks and tests).
def read_gold_table(s3_client, bucket, table_name):
    pointer_key = f"{GOLD_PREFIX}/{table_name}/_current.json"
    try:
        pointer_obj = s3_client.get_object(Bucket=bucket, Key=pointer_key)
    except ClientError as err:
        if err.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return pd.DataFrame()
        raise
    pointer = json.loads(pointer_obj["Body"].read().decode("utf-8"))
    data_obj = s3_client.get_object(Bucket=bucket, Key=f"{GOLD_PREFIX}/{table_name}/{pointer['path']}/part.parquet")
    return pd.read_parquet(io.BytesIO(data_obj["Body"].read()))


# WHAT: Build and publish all Gold tables from the live Silver tables.
def run_gold(s3_client, bucket=BUCKET_NAME):
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    # Step 1: lock
    if not acquire_gold_lock(s3_client, bucket, run_id):
        logger.warning("SKIP gold: another Gold run is already in progress (lock exists)")
        return {"run_id": run_id, "status": "skipped_locked"}

    try:
        # Step 2: read Silver
        silver = {}
        for table_name in SILVER_TABLES_NEEDED:
            df = read_silver_table(s3_client, bucket, table_name)
            if df.empty:
                raise RuntimeError(f"Silver table {table_name} is missing or empty; Gold would be incomplete")
            silver[table_name] = df
            logger.info("read silver %s: %d rows", table_name, len(df))

        # Step 3: build
        gold = build_all_gold(silver, load_spec_limits())

        # Step 4: gates for ALL tables before switching ANY of them
        failures = []
        for table_name, df in gold.items():
            failures.extend(run_gold_gate_checks(table_name, df, silver))

        summary = {
            "run_id": run_id,
            "tables": {name: len(df) for name, df in gold.items()},
            "gate_failures": failures,
            "switched": False,
        }

        if failures:
            for failure in failures:
                logger.error("GOLD GATE FAILED: %s", failure)
        else:
            # Step 5: write every table, then switch every pointer
            run_folder = f"run={run_id}"
            for table_name, df in gold.items():
                buf = io.BytesIO()
                df.to_parquet(buf, index=False, engine="pyarrow")
                s3_client.put_object(
                    Bucket=bucket,
                    Key=f"{GOLD_PREFIX}/{table_name}/{run_folder}/part.parquet",
                    Body=buf.getvalue(),
                )
            for table_name in gold:
                s3_client.put_object(
                    Bucket=bucket,
                    Key=f"{GOLD_PREFIX}/{table_name}/_current.json",
                    Body=json.dumps({"path": run_folder}).encode("utf-8"),
                    ContentType="application/json",
                )
            summary["switched"] = True
            logger.info("GOLD published %s", summary["tables"])

        # Step 6: run record
        s3_client.put_object(
            Bucket=bucket,
            Key=f"{GOLD_RUNS_PREFIX}/{run_id}.json",
            Body=json.dumps(summary, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        return summary
    finally:
        release_gold_lock(s3_client, bucket)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    run_gold(make_s3_client())
