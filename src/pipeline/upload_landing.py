# WHAT: Upload raw daily drop folders to S3 Landing using the adi-pipeline profile.
# WHY: Keeps an untouched copy of every raw delivery in S3 so Bronze/Silver can always be re-run.
#
# FLOW (Landing Layer Checklist):
# 1. Least-privilege connection: Connect to S3 using a limited IAM role/profile (like adi-pipeline),
#    never your admin user.
# 2. Manifest check: Confirm the day's manifest.json (packing slip) exists. If missing -> log it and
#    skip that day (don't crash the rest).
# 3. Completeness check: Confirm every file listed in manifest.json exists locally BEFORE uploading
#    anything (no half-uploaded days).
# 4. Idempotency + content check: Before uploading a file, check if it's already in S3 with the same
#    size AND same hash (MD5/ETag). Same -> skip. Different -> upload.
# 5. Immutable path + manifest last: Upload to a predictable prefix with the date
#    (landing/drops/<date>/<system>/<file>), and upload manifest.json LAST (so downstream Bronze only
#    sees it once every CSV is safely in S3).
# 6. Summary & error handling: Log how many files uploaded/skipped and any problem days — and never
#    swallow real AWS errors (only treat 404/NoSuchKey as "not uploaded yet").

import hashlib  # WHY: computes an MD5 fingerprint of each file so content changes are caught even if size matches
import json  # WHY: manifest.json is JSON text, so we need this to turn it into a Python dict
from pathlib import (
    Path,  # WHY: handles Windows/Linux file paths cleanly without string slashes
)

import boto3  # WHY: AWS's official Python library so Python can talk to S3
from botocore.exceptions import (
    ClientError,  # WHY: AWS returns API errors (like "file not found") as ClientError
)

# Config kept at the top so nothing is buried inside functions
# WHY: Easy to change bucket/profile/folder in one place later (e.g. dev vs prod)
BUCKET_NAME = "agentic-deviation-investigator-dev-2026"
AWS_PROFILE = "adi-pipeline"  # WHY: limited role badge — never run ETL with the default admin user
S3_PREFIX = "landing/drops"  # WHY: keeps raw Landing files separated from bronze/, silver/, gold/
LOCAL_DROPS_DIR = Path("data/raw/drops")


# WHAT: Compute a file's MD5 fingerprint (checksum) by reading it in small chunks.
# WHY: Reading in chunks keeps memory usage low even for large CSV files.
#      Even a 1-character change gives a completely different MD5 string.
def compute_md5(local_path):
    # MD5 is used only as a non-security fingerprint for S3 ETag comparison.
    hasher = hashlib.md5(usedforsecurity=False)
    with open(local_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)  # Read 1 MB at a time
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


# WHAT: Check whether a file is already in S3 with the same size AND same content hash (ETag).
# WHY: Makes the upload idempotent AND catches silent content edits where byte size stayed the same.
def already_uploaded(s3_client, bucket, s3_key, local_size, local_md5):
    try:
        # WHY: head_object asks S3 for ONLY metadata (size + ETag), NOT the whole file contents (fast & cheap)
        response = s3_client.head_object(Bucket=bucket, Key=s3_key)
        remote_size = response["ContentLength"]  # WHY: byte size of the file currently sitting in S3
        # WHY: S3 wraps ETag in double quotes like '"abc123"', so strip quotes before comparing
        remote_etag = response["ETag"].strip('"')

        if remote_size != local_size:
            return False

        # WHY: For single-part uploads, S3's ETag IS the file's MD5 hash.
        #      Multipart uploads (very large files) contain a '-' in the ETag and cannot match plain MD5.
        if "-" in remote_etag:
            return True

        return remote_etag == local_md5
    except ClientError as err:
        code = err.response["Error"]["Code"]
        # WHY: 404 / NoSuchKey simply means "not uploaded yet" (normal!), so return False to upload it
        if code in ("404", "NoSuchKey"):
            return False
        # WHY: any OTHER error (like AccessDenied or network failure) is a real bug — don't hide it, stop loudly
        raise


# WHAT: Validate one drop folder and upload its CSVs plus manifest.json to S3 Landing.
# WHY: Hold incomplete days at Landing instead of silently loading broken data downstream.
def upload_drop(drop_date, s3_client, bucket=BUCKET_NAME, drops_dir=LOCAL_DROPS_DIR):
    drop_folder = drops_dir / drop_date  # WHY: builds data/raw/drops/2024-10-01 safely
    manifest_path = drop_folder / "manifest.json"

    # Step 1: Check manifest.json exists before touching any data file
    # WHY: Without the packing slip, we cannot prove today's delivery is complete
    if not manifest_path.exists():
        print(f"SKIP {drop_date}: missing manifest.json")
        return {"status": "skipped_missing_manifest", "uploaded": 0, "skipped": 0}

    # Read the list of files expected in this day's delivery
    # WHY: "with open(...)" automatically closes the file even if reading fails
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    expected_files = list(manifest["files"].keys())  # WHY: exact relative paths promised by the manifest

    # Step 2: Check every file listed in manifest.json exists locally
    # WHY: Fail early BEFORE uploading anything, so we never upload half a day's delivery
    missing_files = []
    for rel_path in expected_files:
        local_path = drop_folder / rel_path
        if not local_path.exists():
            missing_files.append(rel_path)

    if missing_files:
        print(f"SKIP {drop_date}: missing files listed in manifest: {missing_files}")
        return {"status": "skipped_missing_files", "uploaded": 0, "skipped": 0}

    # Step 3: Upload all expected CSVs first, then manifest.json LAST
    # WHY: Putting manifest.json last means downstream Bronze only sees it once EVERY CSV is safely in S3
    files_to_upload = expected_files + ["manifest.json"]
    uploaded_count = 0
    skipped_count = 0

    for rel_path in files_to_upload:
        local_path = drop_folder / rel_path
        local_size = local_path.stat().st_size  # WHY: reads local file size in bytes to compare with S3
        local_md5 = compute_md5(local_path)  # WHY: fingerprint of exact file contents (catches same-size edits)
        # WHY: mirrors the local folder structure inside S3 so paths stay predictable and never collide across days
        s3_key = f"{S3_PREFIX}/{drop_date}/{rel_path}"

        if already_uploaded(s3_client, bucket, s3_key, local_size, local_md5):
            print(f"  SKIP (already in S3): {s3_key}")
            skipped_count += 1
            continue  # WHY: jump straight to the next file without re-uploading

        # WHY: upload_file streams the file from disk to S3 (str() because boto3 expects a string path)
        s3_client.upload_file(str(local_path), bucket, s3_key)
        print(f"  UPLOADED: {s3_key}")
        uploaded_count += 1

    print(f"DONE {drop_date}: {uploaded_count} uploaded, {skipped_count} skipped")
    # WHY: returning a summary dict makes this function easy to test and log from other scripts later
    return {"status": "ok", "uploaded": uploaded_count, "skipped": skipped_count}


# WHAT: Loop through every daily drop folder in sorted date order and upload each one.
# WHY: Loads the full 2-year history to S3 Landing while tracking any incomplete days.
def upload_all_drops(s3_client, bucket=BUCKET_NAME, drops_dir=LOCAL_DROPS_DIR):
    # WHY: sorted() processes days in chronological order so logs are easy to read
    drop_folders = sorted([p for p in drops_dir.iterdir() if p.is_dir()])

    total_uploaded = 0
    total_skipped = 0
    problem_days = []

    for folder in drop_folders:
        result = upload_drop(folder.name, s3_client, bucket=bucket, drops_dir=drops_dir)
        total_uploaded += result["uploaded"]
        total_skipped += result["skipped"]

        if result["status"] != "ok":
            problem_days.append((folder.name, result["status"]))

    print("\n=== ALL DROPS SUMMARY ===")
    print(f"Days checked:   {len(drop_folders)}")
    print(f"Files uploaded: {total_uploaded}")
    print(f"Files skipped:  {total_skipped}")
    print(f"Problem days:   {len(problem_days)}")
    for day, reason in problem_days:
        print(f"  - {day}: {reason}")

    return {
        "days": len(drop_folders),
        "uploaded": total_uploaded,
        "skipped": total_skipped,
        "problem_days": problem_days,
    }


# WHAT: Create an S3 client using our least-privilege AWS CLI profile.
# WHY: A "client" is the phone line Python uses to talk to one AWS service (S3).
#      We build it through a Session so boto3 uses the adi-pipeline badge instead of default admin.
def make_s3_client(profile_name=AWS_PROFILE):
    # WHY: Session holds WHO you are (reads ~/.aws/config -> default proves identity -> assumes adi-pipeline-role)
    session = boto3.Session(profile_name=profile_name)
    # WHY: .client("s3") opens a connection specifically to the S3 service using that Session's temporary badge
    return session.client("s3")


# WHY: Ensures this block ONLY runs when you execute this file directly (python -m src.pipeline.upload_landing),
#      and NOT if another script or test imports upload_drop() from here later.
if __name__ == "__main__":
    client = make_s3_client()
    upload_all_drops(client)
