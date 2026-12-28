# WHAT: Upload raw daily drop folders to S3 Landing using the adi-pipeline profile.
# WHY: Keeps an untouched copy of every raw delivery in S3 so Bronze/Silver can always be re-run.
#
# FLOW (Landing Layer Checklist — per source system):
# 1. Least-privilege connection: Connect to S3 using a limited IAM role/profile (like adi-pipeline),
#    never your admin user.
# 2. Freshness & late-drop checks:
#    - check_silent_systems(): warn if any expected daily system (autoclave, environment, historian,
#      line, mes) sent NO drop for a date (skips sparse event-driven systems: qc, qms, cmms, erp).
#    - On daily runs (is_backfill=False), warn if a drop arrives >1 day after its drop_date.
# 3. Per-system manifest & completeness check: Confirm each system folder's manifest.json exists and
#    every listed file is present locally BEFORE uploading for that system.
# 4. Never reject anything at Landing (keep everything for audit):
#    - Extra files NOT listed in manifest.json -> still upload to Landing + log WARNING (Bronze ignores them).
#    - 0-byte empty files -> still upload to Landing + log WARNING.
#    - Duplicate content (same MD5, different filename in same system/day) -> keep both + log WARNING.
# 5. Idempotency + conflict routing (D-014): Before uploading a file, check S3:
#    - Not in S3 -> upload to landing/drops/<date>/<system>/<file>.
#    - Same size AND same hash (MD5/ETag) -> skip (idempotent!).
#    - Different size OR different hash -> NEVER overwrite original! Check find_existing_conflict()
#      first so repeated runs do NOT create duplicate conflict copies; otherwise save to
#      landing/conflicts/<date>/<system>/<stem>__<UTC>__<md5[:8]>.<ext> + .conflict.json sidecar
#      (status="pending"), log WARNING, and hold that system's manifest.json until reviewed.
# 6. Immutable path + manifest last: Upload each system's CSVs first and its manifest.json LAST
#    (so downstream Bronze only sees it once every CSV for that system is safely in S3).
# 7. Failure isolation vs. fail-fast:
#    - One system crashing (bad JSON, missing file, etc.) -> log error, record in problem_systems,
#      and keep ALL other systems running.
#    - Fatal infra/auth errors (NoSuchBucket, AccessDenied, ExpiredToken, InvalidAccessKeyId) ->
#      log CRITICAL and stop the whole run immediately.
# 8. Structured logging & permanent run receipt:
#    - Python logging writes to stdout (CloudWatch in AWS) + logs/landing.log locally.
#    - write_run_record() saves a permanent JSON audit receipt to landing/_runs/<UTC>.json.

from concurrent.futures import ThreadPoolExecutor  # WHY: upload multiple (day, system) drops in parallel (much faster)
from datetime import datetime, timezone  # WHY: records exact UTC timestamp in conflict.json
import hashlib  # WHY: computes an MD5 fingerprint of each file so content changes are caught even if size matches
import json  # WHY: reads manifest.json and writes .conflict.json sidecar files
import logging  # WHY: replaces print() so logs work locally AND flow straight into CloudWatch in AWS
from pathlib import Path  # WHY: handles Windows/Linux file paths cleanly without string slashes

import boto3  # WHY: AWS's official Python library so Python can talk to S3
from botocore.exceptions import ClientError  # WHY: AWS returns API errors (like "file not found") as ClientError

# Config kept at the top so nothing is buried inside functions
# WHY: Easy to change bucket/profile/folder in one place later (e.g. dev vs prod)
BUCKET_NAME = "agentic-deviation-investigator-dev-2026"
AWS_PROFILE = "adi-pipeline"  # WHY: limited role badge — never run ETL with the default admin user
S3_PREFIX = "landing/drops"  # WHY: keeps original immutable raw deliveries
CONFLICTS_PREFIX = "landing/conflicts"  # WHY: review queue when a file arrives with different content
RUNS_PREFIX = "landing/_runs"  # WHY: permanent JSON receipt of every pipeline run (GMP audit trail)
LOCAL_DROPS_DIR = Path("data/raw/drops")
LOG_FILE = Path("logs/landing.log")


# WHAT: Set up Python logging to write to BOTH terminal (stdout) and logs/landing.log.
# WHY: In AWS (ECS/Lambda), stdout is captured automatically by CloudWatch Logs — no code change needed.
def setup_logging(log_file=LOG_FILE):
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("landing_uploader")
    logger.setLevel(logging.INFO)

    # Avoid adding duplicate handlers if setup_logging() is called more than once
    if logger.handlers:
        return logger

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    # 1. Terminal handler (stdout -> CloudWatch in production)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)

    # 2. Local file handler (easy to inspect past runs on your laptop)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


logger = setup_logging()


# WHAT: Compute a file's MD5 fingerprint (checksum) by reading it in small chunks.
# WHY: Reading in chunks keeps memory usage low even for large CSV files.
#      Even a 1-character change gives a completely different MD5 string.
def compute_md5(local_path):
    hasher = hashlib.md5()
    with open(local_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)  # Read 1 MB at a time
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


# WHAT: Fetch size + ETag metadata for ALL existing keys under an S3 prefix in bulk.
# WHY: ~10 paginated list_objects_v2 calls beat 8,846+ slow sequential head_object calls.
def list_existing_metadata(s3_client, bucket, prefix):
    metadata = {}  # maps s3_key -> {"size": int, "etag": str}
    # WHY: S3 returns at most 1,000 files per call; paginator flips through every page automatically
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        # WHY: page.get("Contents", []) safely handles an empty bucket/prefix (no KeyError)
        for obj in page.get("Contents", []):
            metadata[obj["Key"]] = {
                "size": obj["Size"],
                # WHY: S3 wraps ETag in double quotes like '"abc123"', so strip them for MD5 comparison
                "etag": obj["ETag"].strip('"'),
            }
    return metadata


# WHAT: Compare a local file against S3 and classify it as "missing", "match", or "conflict".
# WHY: Distinguishes first-time uploads, safe idempotent retries, and dangerous content changes.
def check_existing_file(s3_client, bucket, s3_key, local_size, local_md5, existing_metadata=None):
    # Fast path: look up in the bulk-listed dict from list_existing_metadata() (no extra network call!)
    if existing_metadata is not None:
        info = existing_metadata.get(s3_key)
        if info is None:
            return {"status": "missing"}
        remote_size = info["size"]
        remote_etag = info["etag"]
    else:
        try:
            # WHY: head_object asks S3 for ONLY metadata (size + ETag), NOT the whole file contents
            response = s3_client.head_object(Bucket=bucket, Key=s3_key)
            remote_size = response["ContentLength"]  # WHY: byte size of the file currently sitting in S3
            # WHY: S3 wraps ETag in double quotes like '"abc123"', so strip quotes before comparing
            remote_etag = response["ETag"].strip('"')
        except ClientError as err:
            code = err.response["Error"]["Code"]
            # WHY: 404 / NoSuchKey simply means "not uploaded yet" (normal!)
            if code in ("404", "NoSuchKey"):
                return {"status": "missing"}
            # WHY: any OTHER error (AccessDenied, network failure) is a real bug — stop loudly
            raise

    if remote_size != local_size:
        return {
            "status": "conflict",
            "reason": "size_mismatch",
            "original_size": remote_size,
            "original_etag": remote_etag,
        }

    # WHY: For single-part uploads, S3's ETag IS the file's MD5 hash.
    #      Multipart uploads (very large files) contain a '-' in the ETag and cannot match plain MD5.
    if "-" in remote_etag:
        return {"status": "match"}

    if remote_etag != local_md5:
        return {
            "status": "conflict",
            "reason": "hash_mismatch",
            "original_size": remote_size,
            "original_etag": remote_etag,
        }

    return {"status": "match"}


# WHAT: Check if this exact conflicting content (same stem + same md5[:8]) is already in landing/conflicts/.
# WHY: Makes conflict routing idempotent — running Landing 5 times before review won't create 5 copies
#      of the exact same conflict file, while a genuinely different 3rd version (new MD5) still saves!
def find_existing_conflict(s3_client, bucket, drop_date, system, filename, local_md5):
    file_path = Path(filename)
    md5_short = local_md5[:8]  # first 8 hex chars of MD5 (matches D-014 conflict filename suffix)
    # Match "<stem>__*__<md5[:8]><ext>" so the timestamp in the middle is ignored
    prefix = f"{CONFLICTS_PREFIX}/{drop_date}/{system}/{file_path.stem}__"
    suffix = f"__{md5_short}{file_path.suffix}"

    resp = s3_client.list_objects_v2(Bucket=bucket, Prefix=prefix)
    for obj in resp.get("Contents", []):
        if obj["Key"].endswith(suffix):
            return obj["Key"]  # already recorded — caller will skip writing a duplicate copy
    return None


# WHAT: Save a conflicting file + its .conflict.json audit note to landing/conflicts/<date>/<system>/.
# WHY: Preserves the original in landing/drops/ untouched while giving engineers a clear review queue.
def write_conflict(
    s3_client,
    bucket,
    drop_date,
    system,
    filename,
    local_path,
    local_size,
    local_md5,
    original_key,
    check_result,
):
    # Idempotency check: if this exact conflict (same filename + MD5) is already recorded, skip re-writing it
    existing_conflict_key = find_existing_conflict(s3_client, bucket, drop_date, system, filename, local_md5)
    if existing_conflict_key is not None:
        logger.info(
            "CONFLICT ALREADY RECORDED %s/%s/%s (md5=%s) -> %s — skipping duplicate copy",
            drop_date,
            system,
            filename,
            local_md5[:8],
            existing_conflict_key,
        )
        return existing_conflict_key

    # Build a unique filename per D-014 so a 3rd conflicting version can never overwrite the 2nd
    received_at = datetime.now(timezone.utc)
    received_stamp = received_at.strftime("%Y%m%dT%H%M%SZ")
    md5_short = local_md5[:8]
    file_path = Path(filename)
    conflict_filename = f"{file_path.stem}__{received_stamp}__{md5_short}{file_path.suffix}"
    conflict_key = f"{CONFLICTS_PREFIX}/{drop_date}/{system}/{conflict_filename}"
    sidecar_key = f"{conflict_key}.conflict.json"

    # 1. Upload the new conflicting file into landing/conflicts/
    s3_client.upload_file(str(local_path), bucket, conflict_key)

    # 2. Write the sidecar JSON note explaining exactly what differed and when it arrived
    conflict_record = {
        "status": "pending",  # WHY: starts "pending" until an engineer marks it "approved" or "denied"
        "when_received": received_at.isoformat(),
        "drop_date": drop_date,
        "system": system,
        "original_file": original_key,
        "conflict_file": conflict_key,
        "original_size": check_result["original_size"],
        "new_size": local_size,
        "original_etag": check_result["original_etag"],
        "new_md5": local_md5,
        "reason": check_result["reason"],
    }
    s3_client.put_object(
        Bucket=bucket,
        Key=sidecar_key,
        Body=json.dumps(conflict_record, indent=2).encode("utf-8"),
        ContentType="application/json",
    )

    logger.warning(
        "CONFLICT %s/%s/%s (%s): original=%s (size=%s, etag=%s) vs new=(size=%s, md5=%s) -> %s",
        drop_date,
        system,
        filename,
        check_result["reason"],
        original_key,
        check_result["original_size"],
        check_result["original_etag"],
        local_size,
        local_md5,
        conflict_key,
    )


# WHAT: Validate one source system's folder for a day and upload its CSVs plus manifest.json to S3 Landing.
# WHY: Each source system delivers independently — if historian breaks or conflicts, other systems proceed.
def upload_system_drop(
    drop_date,
    system,
    s3_client,
    bucket=BUCKET_NAME,
    drops_dir=LOCAL_DROPS_DIR,
    existing_metadata=None,
    is_backfill=False,
    received_date=None,
):
    system_folder = drops_dir / drop_date / system  # WHY: builds data/raw/drops/2024-10-01/historian safely
    manifest_path = system_folder / "manifest.json"

    # Late-drop check: compare drop_date against when we actually received it (skipped during bulk backfills)
    delay_days = None
    if not is_backfill:
        today_utc = received_date or datetime.now(timezone.utc).date()
        drop_dt = datetime.strptime(drop_date, "%Y-%m-%d").date()
        delay_days = (today_utc - drop_dt).days
        if delay_days > 1:
            logger.warning("LATE DROP %s/%s (%d days late)", drop_date, system, delay_days)

    # Step 2: Check this system's manifest.json exists before touching any data file
    if not manifest_path.exists():
        logger.warning("SKIP %s/%s: missing manifest.json", drop_date, system)
        return {"status": "skipped_missing_manifest", "uploaded": 0, "skipped": 0, "conflicts": 0}

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    expected_files = list(manifest["files"].keys())

    # Step 3: Check every file listed in this system's manifest.json exists locally
    missing_files = []
    for filename in expected_files:
        local_path = system_folder / filename
        if not local_path.exists():
            missing_files.append(filename)

    if missing_files:
        logger.warning("SKIP %s/%s: missing files listed in manifest: %s", drop_date, system, missing_files)
        return {"status": "skipped_missing_files", "uploaded": 0, "skipped": 0, "conflicts": 0}

    # Find any extra files sitting in the folder that manifest.json did NOT list.
    # WHY: Landing never rejects or ignores files — even a wrong manifest shouldn't make us lose data.
    expected_set = set(expected_files) | {"manifest.json"}
    extra_files = sorted(
        p.name for p in system_folder.iterdir() if p.is_file() and p.name not in expected_set
    )
    for extra in extra_files:
        logger.warning("UNMANIFESTED FILE %s/%s/%s — keeping in Landing for audit", drop_date, system, extra)

    all_data_files = expected_files + extra_files
    uploaded_count = 0
    skipped_count = 0
    conflict_count = 0

    # Track MD5 -> filename within this (drop_date, system) to catch duplicate content under different names
    seen_md5 = {}
    if existing_metadata is not None:
        sys_prefix = f"{S3_PREFIX}/{drop_date}/{system}/"
        for key, info in existing_metadata.items():
            if key.startswith(sys_prefix) and "-" not in info["etag"]:
                fname = key[len(sys_prefix):]
                if fname != "manifest.json":
                    seen_md5.setdefault(info["etag"], fname)

    # Step 4-5: Upload all data files (manifested + extra unmanifested) first
    for filename in all_data_files:
        local_path = system_folder / filename
        local_size = local_path.stat().st_size
        # Keep 0-byte files in Landing as evidence, but warn so Bronze/engineers notice
        if local_size == 0:
            logger.warning("EMPTY FILE %s/%s/%s (0 bytes) — keeping in Landing for audit", drop_date, system, filename)
        local_md5 = compute_md5(local_path)

        # Duplicate content check: same MD5 under a DIFFERENT filename in the same system/day
        if local_md5 in seen_md5 and seen_md5[local_md5] != filename:
            logger.warning(
                "DUPLICATE CONTENT %s/%s/%s matches %s (md5=%s) — keeping both in Landing",
                drop_date,
                system,
                filename,
                seen_md5[local_md5],
                local_md5,
            )
        else:
            seen_md5.setdefault(local_md5, filename)

        s3_key = f"{S3_PREFIX}/{drop_date}/{system}/{filename}"

        result = check_existing_file(
            s3_client,
            bucket,
            s3_key,
            local_size,
            local_md5,
            existing_metadata=existing_metadata,
        )

        if result["status"] == "match":
            skipped_count += 1
        elif result["status"] == "conflict":
            write_conflict(
                s3_client,
                bucket,
                drop_date,
                system,
                filename,
                local_path,
                local_size,
                local_md5,
                s3_key,
                result,
            )
            conflict_count += 1
        else:
            s3_client.upload_file(str(local_path), bucket, s3_key)
            uploaded_count += 1

    # Step 5: Upload manifest.json LAST — and skip it if any CSV conflicted (so Bronze waits for review)
    if conflict_count > 0:
        logger.warning("HOLD %s/%s: manifest.json NOT uploaded due to %d conflict(s)", drop_date, system, conflict_count)
        return {
            "status": "conflict",
            "uploaded": uploaded_count,
            "skipped": skipped_count,
            "conflicts": conflict_count,
        }

    manifest_key = f"{S3_PREFIX}/{drop_date}/{system}/manifest.json"
    manifest_size = manifest_path.stat().st_size
    manifest_md5 = compute_md5(manifest_path)
    manifest_check = check_existing_file(
        s3_client,
        bucket,
        manifest_key,
        manifest_size,
        manifest_md5,
        existing_metadata=existing_metadata,
    )

    if manifest_check["status"] == "match":
        skipped_count += 1
    elif manifest_check["status"] == "conflict":
        write_conflict(
            s3_client,
            bucket,
            drop_date,
            system,
            "manifest.json",
            manifest_path,
            manifest_size,
            manifest_md5,
            manifest_key,
            manifest_check,
        )
        conflict_count += 1
    else:
        s3_client.upload_file(str(manifest_path), bucket, manifest_key)
        uploaded_count += 1

    return {
        "status": "ok" if conflict_count == 0 else "conflict",
        "uploaded": uploaded_count,
        "skipped": skipped_count,
        "conflicts": conflict_count,
        "delay_days": delay_days,
    }


# WHAT: Upload all source systems for one day, isolating failures/conflicts to the bad system only.
# WHY: One broken system must not block the other 8 systems for that day.
def upload_drop(drop_date, s3_client, bucket=BUCKET_NAME, drops_dir=LOCAL_DROPS_DIR, existing_metadata=None):
    drop_folder = drops_dir / drop_date
    system_folders = sorted([p for p in drop_folder.iterdir() if p.is_dir()])

    total_uploaded = 0
    total_skipped = 0
    total_conflicts = 0
    problem_systems = []

    for sys_folder in system_folders:
        result = upload_system_drop(
            drop_date,
            sys_folder.name,
            s3_client,
            bucket=bucket,
            drops_dir=drops_dir,
            existing_metadata=existing_metadata,
        )
        total_uploaded += result["uploaded"]
        total_skipped += result["skipped"]
        total_conflicts += result["conflicts"]

        if result["status"] != "ok":
            problem_systems.append((sys_folder.name, result["status"]))

    return {
        "status": "ok" if not problem_systems else "partial_failure",
        "uploaded": total_uploaded,
        "skipped": total_skipped,
        "conflicts": total_conflicts,
        "problem_systems": problem_systems,
    }


# Systems expected to deliver every active day (sparse systems like qc/qms/cmms/erp only send on events)
EXPECTED_DAILY_SYSTEMS = ["autoclave", "environment", "historian", "line", "mes"]

# Infra/auth errors that affect ALL systems — fail fast instead of spamming 4,800 identical errors
FATAL_S3_ERROR_CODES = ("NoSuchBucket", "AccessDenied", "InvalidAccessKeyId", "ExpiredToken")


# WHAT: Find expected daily systems that sent NO folder on a given drop date.
# WHY: Looping only over folders that exist misses silent outages (like a 3-day historian outage).
def check_silent_systems(drops_dir, expected_systems=EXPECTED_DAILY_SYSTEMS):
    silent = []
    # Check each date folder in chronological order for missing expected daily systems
    for drop_folder in sorted([p for p in drops_dir.iterdir() if p.is_dir()]):
        present_systems = {p.name for p in drop_folder.iterdir() if p.is_dir()}
        for system in expected_systems:
            if system not in present_systems:
                logger.warning("SILENT SYSTEM %s/%s — no drop received", drop_folder.name, system)
                silent.append((drop_folder.name, system))
    return silent


# WHAT: Upload every (drop_date, system) folder in parallel using a 10-worker ThreadPoolExecutor.
# WHY: Bulk listing + 10 parallel threads uploads thousands of small files in minutes instead of hours,
#      while each worker still uploads its system's CSVs first and manifest.json LAST.
def upload_all_drops(s3_client, bucket=BUCKET_NAME, drops_dir=LOCAL_DROPS_DIR, max_workers=10):
    logger.info("Listing existing S3 keys in Landing...")
    existing_metadata = list_existing_metadata(s3_client, bucket, f"{S3_PREFIX}/")

    pairs = []
    for drop_folder in sorted([p for p in drops_dir.iterdir() if p.is_dir()]):
        for sys_folder in sorted([p for p in drop_folder.iterdir() if p.is_dir()]):
            pairs.append((drop_folder.name, sys_folder.name))

    logger.info("Found %d (day, system) folders locally (%d existing S3 files)", len(pairs), len(existing_metadata))

    # Freshness check: catch expected daily systems that sent nothing at all
    silent_systems = check_silent_systems(drops_dir)

    total_uploaded = 0
    total_skipped = 0
    total_conflicts = 0
    problem_systems = []
    done_pairs = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = []
        for drop_date, system in pairs:
            future = executor.submit(
                upload_system_drop,
                drop_date,
                system,
                s3_client,
                bucket=bucket,
                drops_dir=drops_dir,
                existing_metadata=existing_metadata,
                is_backfill=True,
            )
            futures.append(((drop_date, system), future))

        for (drop_date, system), future in futures:
            done_pairs += 1
            try:
                result = future.result()
            except ClientError as err:
                code = err.response["Error"]["Code"]
                if code in FATAL_S3_ERROR_CODES:
                    # Bucket missing / permission denied affects ALL systems -> stop loudly right away
                    logger.critical("FATAL S3 error (%s) on %s/%s — stopping whole run", code, drop_date, system)
                    raise
                logger.exception("FAILED %s/%s: %s", drop_date, system, err)
                problem_systems.append((drop_date, system, f"error: {code}: {err}"))
                continue
            except Exception as err:
                # Isolate failures: one crashing system must NEVER stop the other systems or skip the run record
                logger.exception("FAILED %s/%s: %s", drop_date, system, err)
                problem_systems.append((drop_date, system, f"error: {type(err).__name__}: {err}"))
                continue

            total_uploaded += result["uploaded"]
            total_skipped += result["skipped"]
            total_conflicts += result["conflicts"]

            if result["status"] != "ok":
                problem_systems.append((drop_date, system, result["status"]))

            if done_pairs % 500 == 0 or done_pairs == len(pairs):
                logger.info(
                    "Progress: %d/%d system-drops (uploaded=%d, skipped=%d, conflicts=%d)",
                    done_pairs,
                    len(pairs),
                    total_uploaded,
                    total_skipped,
                    total_conflicts,
                )

    logger.info("=== ALL DROPS SUMMARY ===")
    logger.info("System-drops checked: %d", len(pairs))
    logger.info("Files uploaded:       %d", total_uploaded)
    logger.info("Files skipped:        %d", total_skipped)
    logger.info("Conflicts routed:     %d", total_conflicts)
    logger.info("Silent daily systems: %d", len(silent_systems))
    logger.info("Problem systems:      %d", len(problem_systems))
    for day, system, reason in problem_systems:
        logger.warning("  - %s/%s: %s", day, system, reason)

    summary = {
        "system_drops": len(pairs),
        "uploaded": total_uploaded,
        "skipped": total_skipped,
        "conflicts": total_conflicts,
        "silent_systems": silent_systems,
        "problem_systems": problem_systems,
    }
    write_run_record(s3_client, bucket, summary)
    return summary


# WHAT: Write a permanent JSON receipt of one pipeline run to landing/_runs/<run_time>.json.
# WHY: Terminal output disappears and local logs stay on one laptop — this gives GMP audits and
#      dashboards a permanent, queryable record in S3 of what ran, succeeded, or was held.
def write_run_record(s3_client, bucket, summary):
    # UTC timestamp in the filename ensures every run gets its own unique receipt (never overwrites)
    run_time = datetime.now(timezone.utc)
    run_stamp = run_time.strftime("%Y%m%dT%H%M%SZ")
    run_key = f"{RUNS_PREFIX}/{run_stamp}.json"

    record = {
        "run_time_utc": run_time.isoformat(),
        "system_drops_checked": summary["system_drops"],
        "files_uploaded": summary["uploaded"],
        "files_skipped": summary["skipped"],
        "conflicts": summary["conflicts"],
        # Convert tuples into named dicts so the JSON is self-explanatory for dashboards/auditors
        "silent_systems": [
            {"drop_date": day, "system": system}
            for day, system in summary.get("silent_systems", [])
        ],
        "problem_systems": [
            {"drop_date": day, "system": system, "reason": reason}
            for day, system, reason in summary["problem_systems"]
        ],
    }

    s3_client.put_object(
        Bucket=bucket,
        Key=run_key,
        Body=json.dumps(record, indent=2).encode("utf-8"),
        ContentType="application/json",  # WHY: lets browsers/tools render it directly as JSON
    )
    logger.info("Run record saved: %s", run_key)
    return run_key


# WHAT: Create an S3 client using our least-privilege AWS CLI profile.
# WHY: Session proves who we are via default, then assumes adi-pipeline-role for limited S3 access.
def make_s3_client(profile_name=AWS_PROFILE):
    # Session = who you are (reads ~/.aws/config -> default -> assumes adi-pipeline-role)
    session = boto3.Session(profile_name=profile_name)
    # .client("s3") = open a connection specifically to S3 (AWS has 200+ services)
    return session.client("s3")


# WHY: Ensures this block ONLY runs when you execute this file directly (python -m src.pipeline.upload_landing),
#      and NOT if another script or test imports functions from here later.
if __name__ == "__main__":
    client = make_s3_client()
    upload_all_drops(client)
