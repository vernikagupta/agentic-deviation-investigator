# WHAT: Reusable S3 Silver layer runner (docs/SILVER_DESIGN.md §8).
# WHY: Orchestrates incremental reads from Bronze, cleaning, quarantine, upsert, all 4 gate checks,
#      atomic _current.json switching, _processed_files tracking, D-017 _history tables, and _runs/ receipts.
#
# FLOW (Silver S3 Runner Checklist — per table):
# 1. Connect to S3 using the limited adi-pipeline profile + set up Python logging (logs/silver.log + stdout).
# 2. Load silver/_processed_files/part.parquet to see which Bronze files (by key + etag) are already done.
# 3. List Bronze Parquet files for the table, pick the latest version per drop_date (D-016), and keep only
#    new or changed files (different etag). Nothing new -> log & skip.
# 4. Read those Bronze Parquet files, clean rows with the table's cleaner, and collect quarantined rows.
# 5. Upsert clean rows onto the current live Silver table (read via _current.json) using its business key.
#    For changing tables (mes_batches), also update silver/<table>_history (D-017).
# 6. Write candidate output to silver/<table>/run=<run_id>/part.parquet (NOT live yet!).
# 7. Run all 4 gate checks:
#      - Unique business keys (zero duplicates)
#      - Row reconciliation: rows_read == rows_kept + rows_merged_dupes + rows_quarantined
#      - Quarantine rate <= 5% per file (configurable)
#      - Table didn't shrink (new_rows >= old_rows)
#    Any gate failure -> do NOT flip _current.json or update _processed_files!
# 8. Flip silver/<table>/_current.json to {"path": "run=<run_id>"}.
# 9. Update silver/_processed_files/part.parquet (only AFTER switch succeeds!).
# 10. Write permanent JSON receipt to silver/_runs/<run_id>.json.

import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor  # WHY: download/clean Bronze files in parallel (much faster)
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pandas as pd
from botocore.exceptions import ClientError

from src.pipeline.silver_assembly_summary import (
    clean_assembly_summary,
    dedupe_assemblies,
    load_cart_alias_map,
)
from src.pipeline.silver_autoclave_cycles import (
    clean_autoclave_cycles,
    dedupe_autoclave_cycles,
)
from src.pipeline.silver_cart_alarms import (
    clean_cart_alarms,
    dedupe_cart_alarms,
)
from src.pipeline.silver_cmms_work_orders import (
    build_cmms_history,
    clean_cmms_work_orders,
    dedupe_cmms_work_orders,
)
from src.pipeline.silver_filling_checks import (
    clean_filling_checks,
    dedupe_filling_checks,
)
from src.pipeline.silver_qms_deviations import (
    build_qms_history,
    clean_qms_deviations,
    dedupe_qms_deviations,
)
from src.pipeline.silver_room_conditions import (
    clean_room_conditions,
    dedupe_room_conditions,
)
from src.pipeline.silver_stoppering_checks import (
    clean_stoppering_checks,
    dedupe_stoppering_checks,
)
from src.pipeline.silver_tyvek_alarms import (
    clean_tyvek_alarms,
    dedupe_tyvek_alarms,
)
from src.pipeline.silver_erp_movements import (
    check_unmatched_reversals,
    clean_erp_movements,
    dedupe_erp_movements,
)
from src.pipeline.silver_mes_batches import (
    build_mes_history,
    clean_mes_batches,
    dedupe_mes_batches,
    find_line_overlaps,
)
from src.pipeline.silver_post_use_tests import (
    clean_post_use_tests,
    dedupe_post_use_tests,
)
from src.pipeline.silver_qc_incoming import (
    check_unique_inspection_id,
    clean_qc_incoming,
    dedupe_qc_incoming,
)
from src.pipeline.silver_test_signals import (
    clean_test_signals,
    dedupe_test_signals,
    load_signal_tag_map,
)

BUCKET_NAME = "agentic-deviation-investigator-dev-2026"
AWS_PROFILE = "adi-pipeline"
BRONZE_PREFIX = "bronze"
SILVER_PREFIX = "silver"
PROCESSED_FILES_KEY = "silver/_processed_files/part.parquet"
QUARANTINE_PREFIX = "silver/_quarantine"
RUNS_PREFIX = "silver/_runs"
LOCKS_PREFIX = "silver/_locks"  # WHY: prevents two Silver runs for the same table colliding at once
# WHY 2 h: a Silver or Gold run takes minutes, so a lock older than 2 h belongs to a run that died
LOCK_STALE_AFTER = timedelta(hours=2)
LOG_FILE = Path("logs/silver.log")
MAX_QUARANTINE_RATE = 0.05  # 5% threshold (SILVER_DESIGN.md §9 #11)
MIN_ROWS_FOR_RATE_GATE = 50  # WHY: skip % rate check on tiny windows (<50 rows) where 1 row explodes %
ROLLING_WINDOW_DAYS = 14  # WHY: smooths out tiny daily files (4-5 rows/day) over a 14-day trend

# Rule categorization: "file" issues mean a systematic format/parse bug -> hold the file.
# Anything else (empty assembly row, test batch, pending ID) is a normal "row" issue -> quarantine row only.
FILE_LEVEL_RULE_IDS = {
    "AC-NO-ID",
    "AC-PARSE-TS",
    "AC-PARSE-NUM",
    "AC-LOAD-TEXT",
    "ASM-PARSE-NUM",
    "ASM-PARSE-TS",
    "CAL-EQ-UNKNOWN",
    "CAL-PARSE-TS",
    "CAL-NO-CODE",
    "WO-NO-ID",
    "WO-PARSE-DATE",
    "WO-LOC-UNKNOWN",
    "ERP-NO-ID",
    "ERP-MOVE-TYPE",
    "ERP-PARSE-NUM",
    "ERP-QTY",
    "ERP-PARSE-DATE",
    "ERP-LOT-VENDOR",
    "MES-PARSE-NUM",
    "MES-PARSE-TS",
    "PUT-EQ-UNKNOWN",
    "PUT-PARSE-NUM",
    "PUT-PARSE-TS",
    "QCI-NO-LOT",
    "QCI-LOT-VENDOR",
    "QCI-PARSE-DATE",
    "QCI-PARSE-NUM",
    "SIG-TAG-UNKNOWN",
    "SIG-PARSE-TS",
    "SIG-PARSE-VAL",
    "QMS-NO-ID",
    "QMS-PARSE-TS",
    "QMS-CLOSED-BEFORE-OPEN",
    "QMS-LINE",
    "QMS-EQ-UNKNOWN",
    "TRR-PARSE-TS",
    "TRR-LINE",
    "TRR-LINE-ROBOT",
    "TRR-NO-CODE",
    "TRR-PARSE-NUM",
    "FIL-PARSE-TS",
    "FIL-LINE",
    "FIL-NEEDLE",
    "FIL-PARSE-NUM",
    "STP-PARSE-TS",
    "STP-LINE",
    "STP-PARSE-NUM",
    "ENV-PARSE-TS",
    "ENV-LINE",
    "ENV-UNIT",
    "ENV-PARSE-NUM",
}


# WHAT: Set up Python logging to write to BOTH stdout (CloudWatch in AWS) and logs/silver.log.
def setup_logging(log_file=LOG_FILE):
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("build_silver")
    log.setLevel(logging.INFO)
    if log.handlers:
        return log

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    log.addHandler(console)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    log.addHandler(file_handler)
    return log


logger = setup_logging()


# WHAT: Create an S3 client using our least-privilege adi-pipeline profile.
def make_s3_client(profile_name=AWS_PROFILE):
    return boto3.Session(profile_name=profile_name).client("s3")


# WHAT: Read the currently live Silver table via its _current.json pointer.
# WHY: Readers/Gold/agents never have to open _current.json manually.
def read_silver_table(s3_client, bucket, table_name):
    pointer_key = f"{SILVER_PREFIX}/{table_name}/_current.json"
    try:
        pointer_obj = s3_client.get_object(Bucket=bucket, Key=pointer_key)
    except ClientError as err:
        if err.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return pd.DataFrame()
        raise

    pointer = json.loads(pointer_obj["Body"].read().decode("utf-8"))
    data_key = f"{SILVER_PREFIX}/{table_name}/{pointer['path']}/part.parquet"
    data_obj = s3_client.get_object(Bucket=bucket, Key=data_key)
    return pd.read_parquet(io.BytesIO(data_obj["Body"].read()))


# WHAT: Write a DataFrame as Parquet bytes to S3.
def _write_parquet(s3_client, bucket, key, df):
    buf = io.BytesIO()
    df.to_parquet(buf, index=False, engine="pyarrow")
    buf.seek(0)
    s3_client.put_object(Bucket=bucket, Key=key, Body=buf.getvalue())


# WHAT: Load silver/_processed_files/part.parquet (or return empty table on first run).
def load_processed_files(s3_client, bucket):
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=PROCESSED_FILES_KEY)
        return pd.read_parquet(io.BytesIO(obj["Body"].read()))
    except ClientError as err:
        if err.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return pd.DataFrame(
                columns=[
                    "bronze_key",
                    "source_table",
                    "drop_date",
                    "version",
                    "etag",
                    "rows_read",
                    "rows_quarantined",
                    "run_id",
                    "processed_at",
                ]
            )
        raise


# WHAT: List Bronze Parquet files under a table prefix, returning {key: {"drop_date", "version", "etag"}}.
# WHY: Only picks the HIGHEST version per drop_date (D-016) so v2 replaces v1 cleanly.
def select_latest_bronze_files(s3_client, bucket, bronze_table_prefix):
    by_date = {}  # drop_date -> (version, key, etag)
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=bronze_table_prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith("part.parquet"):
                continue
            parts = key.split("/")
            drop_date = None
            version = 1
            for part in parts:
                if part.startswith("drop_date="):
                    drop_date = part.split("=", 1)[1]
                elif part.startswith("version="):
                    version = int(part.split("=", 1)[1])
            if drop_date is None:
                continue

            etag = obj["ETag"].strip('"')
            prev = by_date.get(drop_date)
            if prev is None or version >= prev[0]:
                by_date[drop_date] = (version, key, etag)

    return {
        key: {"drop_date": drop_date, "version": version, "etag": etag}
        for drop_date, (version, key, etag) in sorted(by_date.items())
    }


# WHAT: Check the 14-day rolling quarantine rate across _processed_files + this run (alert only!).
# WHY: Daily files can be tiny (4-5 rows), so a 14-day window catches real quality creep without false alarms.
#      Alert-only because already-published good days should not be rolled back.
def check_rolling_quarantine_rate(processed_df, new_history_rows, table_name, window_days=ROLLING_WINDOW_DAYS, max_q_rate=MAX_QUARANTINE_RATE):
    combined_parts = []
    if not processed_df.empty:
        existing = processed_df[processed_df["source_table"] == table_name]
        if not existing.empty:
            combined_parts.append(existing[["drop_date", "rows_read", "rows_quarantined"]])
    if new_history_rows:
        combined_parts.append(pd.DataFrame(new_history_rows)[["drop_date", "rows_read", "rows_quarantined"]])
    if not combined_parts:
        return None

    hist = pd.concat(combined_parts, ignore_index=True)
    hist["_dt"] = pd.to_datetime(hist["drop_date"], errors="coerce")
    hist = hist.dropna(subset=["_dt"])
    if hist.empty:
        return None

    latest_dt = hist["_dt"].max()
    cutoff = latest_dt - pd.Timedelta(days=window_days - 1)
    recent = hist[hist["_dt"] >= cutoff]

    window_read = int(recent["rows_read"].sum())
    window_q = int(recent["rows_quarantined"].sum())
    if window_read < MIN_ROWS_FOR_RATE_GATE:
        return None

    rate = window_q / window_read
    if rate > max_q_rate:
        msg = f"14d rolling quarantine rate {100.0 * rate:.1f}% ({window_q}/{window_read}) exceeds {100.0 * max_q_rate:.1f}%"
        logger.warning("ALERT %s: %s", table_name, msg)
        return msg
    return None


# WHAT: Run all gate checks before switching _current.json (SILVER_DESIGN.md §9 & §11).
# WHY: If any gate fails, users keep reading the last good table and _processed_files is NOT updated.
def run_gate_checks(
    new_df,
    key_cols,
    old_row_count,
    combined_row_count,
    rows_read,
    incoming_clean_count,
    merged_dupes,
    rows_quarantined,
    max_q_rate=MAX_QUARANTINE_RATE,
):
    failures = []

    # Gate 1: Unique business keys
    if not new_df.empty:
        dup_count = int(new_df.duplicated(subset=key_cols).sum())
        if dup_count > 0:
            failures.append(f"duplicate_keys:{dup_count}")

    # Gate 2a: Cleaning reconciliation (no rows silently lost inside clean_fn)
    if rows_read != incoming_clean_count + rows_quarantined:
        failures.append(f"clean_reconciliation_mismatch:{rows_read}!={incoming_clean_count}+{rows_quarantined}")

    # Gate 2b: Dedupe/upsert reconciliation (no rows silently lost inside dedupe_fn)
    if combined_row_count != len(new_df) + merged_dupes:
        failures.append(f"dedupe_reconciliation_mismatch:{combined_row_count}!={len(new_df)}+{merged_dupes}")

    # Gate 3: Table didn't shrink
    if len(new_df) < old_row_count:
        failures.append(f"table_shrank:{old_row_count}->{len(new_df)}")

    # Gate 4: Overall quarantine rate check (skip % gate on tiny incremental batches < 50 rows)
    if rows_read >= MIN_ROWS_FOR_RATE_GATE and (rows_quarantined / rows_read) > max_q_rate:
        failures.append(f"quarantine_rate_exceeded:{rows_quarantined}/{rows_read}")

    return failures


# WHAT: How old an existing lock is (now - its started_at). None if it cannot be read.
# WHY: A run that is killed halfway (laptop closed, process stopped) never reaches its finally block, so its
#      lock stays forever and every later run would skip. Knowing the age lets a later run take over a lock
#      that is clearly stale. If the age cannot be read, we treat the lock as valid (safe side: skip).
def read_lock_age(s3_client, bucket, lock_key):
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=lock_key)
        lock_info = json.loads(obj["Body"].read().decode("utf-8"))
        started_at = datetime.fromisoformat(lock_info["started_at"])
    except (ClientError, ValueError, KeyError, TypeError):
        return None
    return datetime.now(timezone.utc) - started_at


# WHAT: Create a lock file with IfNoneMatch="*" (create only if missing). Returns True if we got it.
def _create_lock_file(s3_client, bucket, lock_key, run_id):
    body = json.dumps({"run_id": run_id, "started_at": datetime.now(timezone.utc).isoformat()}).encode("utf-8")
    try:
        s3_client.put_object(
            Bucket=bucket,
            Key=lock_key,
            Body=body,
            ContentType="application/json",
            IfNoneMatch="*",  # S3 rejects with PreconditionFailed if another run already holds the lock
        )
        return True
    except ClientError as err:
        code = err.response["Error"]["Code"]
        if code in ("PreconditionFailed", "412"):
            return False
        raise


# WHAT: Take a lock; if it is held but older than LOCK_STALE_AFTER, take it over. Returns True if we got it.
# WHY: Prevents two runs at once (lost update), without letting one killed run block every later run forever.
#      Take-over = delete the stale lock, then create-only-if-missing again, so if two runs try at the same
#      moment only one wins. Logged as ERROR because a stale lock means an earlier run died.
def take_lock(s3_client, bucket, lock_key, run_id):
    if _create_lock_file(s3_client, bucket, lock_key, run_id):
        return True

    age = read_lock_age(s3_client, bucket, lock_key)
    if age is None or age <= LOCK_STALE_AFTER:
        return False

    logger.error("STALE LOCK taken over: %s (age %s, limit %s); an earlier run died", lock_key, age, LOCK_STALE_AFTER)
    s3_client.delete_object(Bucket=bucket, Key=lock_key)
    return _create_lock_file(s3_client, bucket, lock_key, run_id)


# WHAT: Release a lock file after a run finishes (always called in a finally block).
# WHY: If the delete fails, the lock stays and blocks every run until it goes stale. ERROR so an alarm fires.
def free_lock(s3_client, bucket, lock_key):
    try:
        s3_client.delete_object(Bucket=bucket, Key=lock_key)
    except ClientError as err:
        logger.error(
            "LOCK NOT RELEASED: %s (%s). Later runs will skip until it is deleted or goes stale after %s",
            lock_key,
            err.response["Error"]["Code"],
            LOCK_STALE_AFTER,
        )


# WHAT: Take the Silver lock for one table. Returns the lock key, or None if another live run holds it.
# WHY: Prevents two simultaneous Silver runs for the same table from corrupting _current.json or _processed_files.
def acquire_lock(s3_client, bucket, table_name, run_id):
    lock_key = f"{LOCKS_PREFIX}/{table_name}.lock.json"
    if take_lock(s3_client, bucket, lock_key, run_id):
        return lock_key
    return None


# WHAT: Release the Silver lock file after a run finishes (always called in a finally block).
def release_lock(s3_client, bucket, lock_key):
    free_lock(s3_client, bucket, lock_key)


# WHAT: Run Silver end-to-end for one table (locked, incremental, gated, atomic _current.json switch).
def run_silver_table(
    s3_client,
    bucket,
    table_name,
    bronze_table_prefix,
    key_cols,
    clean_fn,
    dedupe_fn,
    history_fn=None,
    extra_check_fn=None,
    max_quarantine_rate=MAX_QUARANTINE_RATE,
):
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    # Step 1: Acquire per-table lock (skip cleanly if another run is already in progress)
    lock_key = acquire_lock(s3_client, bucket, table_name, run_id)
    if lock_key is None:
        logger.warning("SKIP %s: another Silver run is already in progress (lock exists)", table_name)
        return {"table": table_name, "run_id": run_id, "status": "skipped_locked", "switched": False}

    try:
        return _run_silver_table_locked(
            s3_client,
            bucket,
            table_name,
            bronze_table_prefix,
            key_cols,
            clean_fn,
            dedupe_fn,
            run_id,
            history_fn=history_fn,
            extra_check_fn=extra_check_fn,
            max_quarantine_rate=max_quarantine_rate,
        )
    finally:
        release_lock(s3_client, bucket, lock_key)


def _run_silver_table_locked(
    s3_client,
    bucket,
    table_name,
    bronze_table_prefix,
    key_cols,
    clean_fn,
    dedupe_fn,
    run_id,
    history_fn=None,
    extra_check_fn=None,
    max_quarantine_rate=MAX_QUARANTINE_RATE,
):
    logger.info("=== SILVER RUN %s | table=%s ===", run_id, table_name)

    processed_df = load_processed_files(s3_client, bucket)
    already_done = {}
    for _, row in processed_df.iterrows():
        already_done[row["bronze_key"]] = row["etag"]

    latest_files = select_latest_bronze_files(s3_client, bucket, bronze_table_prefix)

    # Step 3: Filter to NEW or CHANGED (different etag) Bronze files only
    to_process = []
    for key, info in latest_files.items():
        if already_done.get(key) != info["etag"]:
            to_process.append((key, info))

    if not to_process:
        logger.info("SKIP %s: no new or changed Bronze files", table_name)
        return {"table": table_name, "run_id": run_id, "status": "skipped_no_new_files", "switched": False}

    # Step 4: Read and clean each new/changed Bronze file in parallel
    def _process_one_file(item):
        bronze_key, info = item
        obj = s3_client.get_object(Bucket=bucket, Key=bronze_key)
        raw_df = pd.read_parquet(io.BytesIO(obj["Body"].read()))
        file_rows = len(raw_df)
        try:
            c_df, q_df = clean_fn(raw_df)
            return bronze_key, info, file_rows, c_df, q_df, None
        except ValueError as err:
            # Unknown schema (missing/renamed columns): hold ONLY this file (never guess, never crash other files)
            return bronze_key, info, file_rows, None, None, str(err)

    clean_parts = []
    quarantine_parts = []
    new_history_rows = []
    total_read = 0
    total_quarantined = 0
    held_files = []

    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(_process_one_file, to_process))

    for bronze_key, info, file_rows, c_df, q_df, schema_error in results:
        if schema_error is not None:
            logger.error("HOLD FILE %s: unknown schema (%s)", bronze_key, schema_error)
            held_files.append(bronze_key)
            continue

        file_q = len(q_df)

        # Categorize quarantine reasons: "file" (parse/format bug) vs. "row" (expected junk/test record)
        has_file_level_issue = False
        if not q_df.empty and "rule_id" in q_df.columns:
            hit_rules = set(q_df["rule_id"].astype(str)) & FILE_LEVEL_RULE_IDS
            if hit_rules:
                has_file_level_issue = True

        # Hold file if:
        # 1. Systematic file-level rule hit (e.g. cannot parse column / unknown tag prefix), OR
        # 2. ALL rows quarantined on a multi-row file (file_rows > 1 and file_q == file_rows), OR
        # 3. Large file (>=50 rows) exceeds 5% quarantine rate.
        all_rows_failed = file_rows > 1 and file_q == file_rows
        rate_exceeded = file_rows >= MIN_ROWS_FOR_RATE_GATE and (file_q / file_rows) > max_quarantine_rate
        if has_file_level_issue or all_rows_failed or rate_exceeded:
            if has_file_level_issue:
                hold_reason = "file_level_issue"
            elif all_rows_failed:
                hold_reason = "all_rows_quarantined"
            else:
                hold_reason = "rate_exceeded"
            logger.warning(
                "HOLD FILE %s (%s): %d/%d rows quarantined (%.1f%%)",
                bronze_key,
                hold_reason,
                file_q,
                file_rows,
                100.0 * file_q / file_rows,
            )
            held_files.append(bronze_key)
            continue

        total_read += file_rows
        total_quarantined += file_q
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_df = q_df.copy()
            q_df["bronze_key"] = bronze_key
            q_df["silver_run_id"] = run_id
            quarantine_parts.append(q_df)

        new_history_rows.append(
            {
                "bronze_key": bronze_key,
                "source_table": table_name,
                "drop_date": info["drop_date"],
                "version": int(info["version"]),
                "etag": info["etag"],
                "rows_read": file_rows,
                "rows_quarantined": file_q,
                "run_id": run_id,
                "processed_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    # Step 5: Upsert onto existing live Silver table
    old_df = read_silver_table(s3_client, bucket, table_name)
    old_row_count = len(old_df)

    incoming_clean = pd.concat(clean_parts, ignore_index=True) if clean_parts else pd.DataFrame()
    combined = pd.concat([old_df, incoming_clean], ignore_index=True) if not old_df.empty else incoming_clean
    new_df, merged_dupes = dedupe_fn(combined)

    # Optional extra check (e.g. MES overlapping batches)
    gate_failures = run_gate_checks(
        new_df=new_df,
        key_cols=key_cols,
        old_row_count=old_row_count,
        combined_row_count=len(combined),
        rows_read=total_read,
        incoming_clean_count=len(incoming_clean),
        merged_dupes=merged_dupes,
        rows_quarantined=total_quarantined,
        max_q_rate=max_quarantine_rate,
    )
    if extra_check_fn is not None:
        gate_failures.extend(extra_check_fn(new_df))

    # Step 6: Write candidate Silver table + quarantine to run=<run_id>/
    run_folder = f"run={run_id}"
    candidate_key = f"{SILVER_PREFIX}/{table_name}/{run_folder}/part.parquet"
    _write_parquet(s3_client, bucket, candidate_key, new_df)

    if quarantine_parts:
        all_q = pd.concat(quarantine_parts, ignore_index=True)
        q_key = f"{QUARANTINE_PREFIX}/{table_name}/{run_folder}/part.parquet"
        _write_parquet(s3_client, bucket, q_key, all_q)

    # Step 7: Gate decision — NEVER switch _current.json or update _processed_files on failure
    if gate_failures:
        logger.error("GATE FAILED for %s: %s — NOT switching _current.json", table_name, gate_failures)
        summary = {
            "table": table_name,
            "run_id": run_id,
            "status": "gate_failed",
            "switched": False,
            "gate_failures": gate_failures,
            "held_files": held_files,
            "rows_read": total_read,
            "rows_written": len(new_df),
            "rows_merged_dupes": merged_dupes,
            "rows_quarantined": total_quarantined,
        }
        _write_run_record(s3_client, bucket, table_name, run_id, summary)
        return summary

    # Optional D-017 _history candidate Parquet (written BEFORE switching any pointer)
    if history_fn is not None:
        old_history = read_silver_table(s3_client, bucket, f"{table_name}_history")
        combined_history = pd.concat([old_history, incoming_clean], ignore_index=True) if not old_history.empty else incoming_clean
        new_history = history_fn(combined_history)
        history_key = f"{SILVER_PREFIX}/{table_name}_history/{run_folder}/part.parquet"
        _write_parquet(s3_client, bucket, history_key, new_history)

    # Step 8: Atomic switch — MAIN table FIRST, then _history pointer second
    s3_client.put_object(
        Bucket=bucket,
        Key=f"{SILVER_PREFIX}/{table_name}/_current.json",
        Body=json.dumps({"path": run_folder}, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    if history_fn is not None:
        s3_client.put_object(
            Bucket=bucket,
            Key=f"{SILVER_PREFIX}/{table_name}_history/_current.json",
            Body=json.dumps({"path": run_folder}, indent=2).encode("utf-8"),
            ContentType="application/json",
        )

    # Step 9: Update _processed_files ONLY AFTER switch succeeded (SILVER_DESIGN.md §4.3)
    if new_history_rows:
        updated_processed = pd.concat(
            [processed_df, pd.DataFrame(new_history_rows)],
            ignore_index=True,
        ).drop_duplicates(subset=["bronze_key"], keep="last")
        _write_parquet(s3_client, bucket, PROCESSED_FILES_KEY, updated_processed)

    # Alert-only 14-day rolling quarantine rate check (does not block already-published good data)
    rolling_alert = check_rolling_quarantine_rate(
        processed_df,
        new_history_rows,
        table_name,
        max_q_rate=max_quarantine_rate,
    )

    # Step 10: Write permanent run receipt
    summary = {
        "table": table_name,
        "run_id": run_id,
        "status": "ok",
        "switched": True,
        "gate_failures": [],
        "held_files": held_files,
        "rolling_alert": rolling_alert,
        "files_processed": len(to_process) - len(held_files),
        "rows_read": total_read,
        "rows_written": len(new_df),
        "rows_merged_dupes": merged_dupes,
        "rows_quarantined": total_quarantined,
    }
    _write_run_record(s3_client, bucket, table_name, run_id, summary)
    logger.info("SWITCHED %s -> %s (%d rows, %d quarantined)", table_name, run_folder, len(new_df), total_quarantined)
    return summary


def _write_run_record(s3_client, bucket, table_name, run_id, summary):
    run_key = f"{RUNS_PREFIX}/{table_name}_{run_id}.json"
    s3_client.put_object(
        Bucket=bucket,
        Key=run_key,
        Body=json.dumps(summary, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    return run_key


def _check_mes_overlaps(df):
    overlaps = find_line_overlaps(df)
    if overlaps:
        return [f"overlapping_batches:{overlaps}"]
    return []


# WHAT: Run the full thin-slice Silver layer (all 3 FIT cart tables).
def build_all_silver(s3_client, bucket=BUCKET_NAME):
    cart_map = load_cart_alias_map()
    tag_map = load_signal_tag_map()

    results = []
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="historian_assembly_summary",
            bronze_table_prefix=f"{BRONZE_PREFIX}/historian/assembly_summary/",
            key_cols=["equipment_id", "cycle_start_utc"],
            clean_fn=lambda df: clean_assembly_summary(df, cart_map),
            dedupe_fn=dedupe_assemblies,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="mes_batches",
            bronze_table_prefix=f"{BRONZE_PREFIX}/mes/batches/",
            key_cols=["batch_id"],
            clean_fn=clean_mes_batches,
            dedupe_fn=dedupe_mes_batches,
            history_fn=build_mes_history,
            extra_check_fn=_check_mes_overlaps,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="historian_test_signals",
            bronze_table_prefix=f"{BRONZE_PREFIX}/historian/test_signals/",
            key_cols=["equipment_id", "signal", "timestamp_utc"],
            clean_fn=lambda df: clean_test_signals(df, tag_map),
            dedupe_fn=dedupe_test_signals,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="historian_post_use_tests",
            bronze_table_prefix=f"{BRONZE_PREFIX}/historian/post_use_tests/",
            key_cols=["equipment_id", "test_end_utc"],
            clean_fn=lambda df: clean_post_use_tests(df, cart_map),
            dedupe_fn=dedupe_post_use_tests,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="qc_incoming_inspection",
            bronze_table_prefix=f"{BRONZE_PREFIX}/qc/incoming_inspection/",
            key_cols=["vendor_lot"],
            clean_fn=clean_qc_incoming,
            dedupe_fn=dedupe_qc_incoming,
            extra_check_fn=check_unique_inspection_id,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="erp_material_movements",
            bronze_table_prefix=f"{BRONZE_PREFIX}/erp/material_movements/",
            key_cols=["document_no"],
            clean_fn=clean_erp_movements,
            dedupe_fn=dedupe_erp_movements,
            extra_check_fn=check_unmatched_reversals,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="autoclave_cycles",
            bronze_table_prefix=f"{BRONZE_PREFIX}/autoclave/cycles/",
            key_cols=["cycle_id"],
            clean_fn=clean_autoclave_cycles,
            dedupe_fn=dedupe_autoclave_cycles,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="historian_cart_alarms",
            bronze_table_prefix=f"{BRONZE_PREFIX}/historian/cart_alarms/",
            key_cols=["equipment_id", "alarm_time_utc", "alarm_code"],
            clean_fn=lambda df: clean_cart_alarms(df, cart_map),
            dedupe_fn=dedupe_cart_alarms,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="cmms_work_orders",
            bronze_table_prefix=f"{BRONZE_PREFIX}/cmms/work_orders/",
            key_cols=["wonum"],
            clean_fn=clean_cmms_work_orders,
            dedupe_fn=dedupe_cmms_work_orders,
            history_fn=build_cmms_history,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="qms_deviations",
            bronze_table_prefix=f"{BRONZE_PREFIX}/qms/deviations/",
            key_cols=["deviation_id"],
            clean_fn=lambda df: clean_qms_deviations(df, cart_map),
            dedupe_fn=dedupe_qms_deviations,
            history_fn=build_qms_history,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="line_tyvek_removal_alarms",
            bronze_table_prefix=f"{BRONZE_PREFIX}/line/tyvek_removal_alarms/",
            key_cols=["robot_id", "alarm_time_utc", "tub_id", "alarm_code"],
            clean_fn=clean_tyvek_alarms,
            dedupe_fn=dedupe_tyvek_alarms,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="line_filling_checks",
            bronze_table_prefix=f"{BRONZE_PREFIX}/line/filling_checks/",
            key_cols=["filler_id", "check_time_utc", "needle"],
            clean_fn=clean_filling_checks,
            dedupe_fn=dedupe_filling_checks,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="line_stoppering_checks",
            bronze_table_prefix=f"{BRONZE_PREFIX}/line/stoppering_checks/",
            key_cols=["vacuum_pump", "station", "check_time_utc"],
            clean_fn=clean_stoppering_checks,
            dedupe_fn=dedupe_stoppering_checks,
        )
    )
    results.append(
        run_silver_table(
            s3_client=s3_client,
            bucket=bucket,
            table_name="environment_room_conditions",
            bronze_table_prefix=f"{BRONZE_PREFIX}/environment/room_conditions/",
            key_cols=["line", "timestamp_utc"],
            clean_fn=clean_room_conditions,
            dedupe_fn=dedupe_room_conditions,
        )
    )
    return results


if __name__ == "__main__":
    client = make_s3_client()
    build_all_silver(client)
