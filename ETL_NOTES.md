# ETL Notes

Living notes on ETL concepts, architecture, and lessons learned while building the pipeline for
this project. Keep adding new sections as each layer is built.

## Contents
1. [What is ETL?](#1-what-is-etl)
2. [The 4 Layers (Medallion Pattern)](#2-the-4-layers-medallion-pattern)
3. [Key Concept: Idempotency](#3-key-concept-idempotency)
4. [Landing Layer Design](#4-landing-layer-design)
5. [Security: Running the Pipeline with Least Privilege](#5-security-running-the-pipeline-with-least-privilege)

---

## 1. What is ETL?
- **Extract → Transform → Load:** take raw data from source systems, clean/reshape it, and save it
  in a usable form for analytics, anomaly detection, and agents.
- **Why split it into layers instead of one big script?**
  If you find a cleaning bug later, you can fix the cleaning step and re-run from the untouched raw
  data — without asking source systems to re-send 2 years of files.

## 2. The 4 Layers (Medallion Pattern)

| Layer | S3 Prefix | What's inside | Rule |
|---|---|---|---|
| **1. Landing** | `landing/` | Exact raw CSV + `manifest.json` files as delivered | Never edit. Just copy in safely. |
| **2. Bronze** | `bronze/` | Same raw data saved as **Parquet** + metadata (`drop_date`, `ingested_at`) | Still messy — no cleaning yet. |
| **3. Silver** | `silver/` | Cleaned, deduped, UTC timestamps, mapped cart IDs, bad rows quarantined | Rules from `DATA_FINDINGS.md`. |
| **4. Gold** | `gold/` | Final analytics table (1 row per assembly, matched to batch & lot) | Ready for anomaly detection & agents. |

## 3. Key Concept: Idempotency
- **Definition:** Running the same pipeline job twice produces the **exact same result** as running
  it once — no duplicate files, no duplicate rows, no crashes.
- **Why it matters:** Jobs fail halfway and get re-run all the time (network glitches, retries,
  backfills). An idempotent job is safe to re-run.
- **How we do it in Landing:** Mirror the local folder path as the S3 key (includes `drop_date` and
  file name), and skip files only when **both** byte size **and** content hash (`MD5` vs S3 `ETag`)
  match — catches same-size content edits too. *(Note: multipart uploads put `-` in S3's `ETag`, so
  plain MD5 comparison applies to single-part uploads.)*

## 4. Landing Layer Design
- **S3 bucket:** `agentic-deviation-investigator-dev-2026` (region `us-east-1`)
- **Path mapping:**
  ```text
  local:  data/raw/drops/YYYY-MM-DD/<system>/<file>.csv
  S3:     s3://agentic-deviation-investigator-dev-2026/landing/drops/YYYY-MM-DD/<system>/<file>.csv
  ```
- **Daily manifest (`manifest.json`):** The packing slip for a day's delivery — lists every file
  sent and its expected row count (e.g., `2024-10-01` has 8 CSVs).
  - **Why:** Verifies the delivery arrived complete instead of guessing.
  - **If missing:** Hold that day at Landing (do not move it to Bronze/Silver), log it, and keep
    processing all other days.

### Landing Layer Checklist (for any future ETL project)
1. **Least-privilege connection:** Connect to S3 using a limited IAM role/profile (like `adi-pipeline`), never your admin user.
2. **Manifest check:** Confirm the day's `manifest.json` (packing slip) exists. If missing → log it and skip that day (don't crash the rest).
3. **Completeness check:** Confirm every file listed in `manifest.json` exists locally *before* uploading anything (no half-uploaded days).
4. **Idempotency + content check:** Before uploading a file, check if it's already in S3 with the **same size AND same hash (MD5/`ETag`)**. Same → skip. Different → upload.
5. **Immutable path + manifest last:** Upload to a predictable prefix with the date (`landing/drops/<date>/<system>/<file>`), and upload **`manifest.json` last** (so downstream Bronze only sees it once every CSV is safely in S3).
6. **Summary & error handling:** Log how many files uploaded/skipped and any problem days — and never swallow real AWS errors (only treat `404`/`NoSuchKey` as "not uploaded yet").
- **Library:** `boto3` (AWS SDK for Python) talks to S3.

## 5. Security: Running the Pipeline with Least Privilege
- **Never run ETL with the `default` admin user.**
- Locally, we configured an AWS CLI profile **`adi-pipeline`** in `~/.aws/config`:
  - `source_profile = default` (proves who you are)
  - `role_arn = arn:aws:iam::991756513501:role/adi-pipeline-role` (the temporary badge you put on)
- Permissions allowed: `s3:ListBucket` (bucket), `s3:GetObject` & `s3:PutObject` (files inside).
  **No delete (`s3:DeleteObject`).**
- In production (e.g., ECS/Lambda), there is no local CLI profile file — AWS attaches the IAM role
  directly to the running service.
