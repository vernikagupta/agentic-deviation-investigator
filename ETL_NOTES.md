# ETL Notes

Living notes on ETL concepts, architecture, and lessons learned while building the pipeline for
this project. Keep adding new sections as each layer is built.

## Contents
1. [What is ETL?](#1-what-is-etl)
2. [The 4 Layers (Medallion Pattern)](#2-the-4-layers-medallion-pattern)
3. [Key Concept: Idempotency](#3-key-concept-idempotency)
4. [Landing Layer Design](#4-landing-layer-design)
5. [Landing Design Decisions, Trade-offs & Production](#5-landing-design-decisions-trade-offs--production)
6. [Bronze Layer Design & Trade-offs](#6-bronze-layer-design--trade-offs)
7. [Security: Running the Pipeline with Least Privilege](#7-security-running-the-pipeline-with-least-privilege)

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
- **Per-system manifest (`<drop_date>/<system>/manifest.json`):** Each source system sends its own
  packing slip — listing only **its** files and expected row counts (e.g., `historian/manifest.json`
  lists `assembly_summary.csv` and `test_signals.csv`; `mes/manifest.json` lists `batches.csv`).
  - **Why per-system instead of one shared file?** Real source systems are independent and never
    coordinate. If `historian` is late or missing its manifest, `mes`, `autoclave`, and the other
    systems still move cleanly through Landing → Bronze instead of being blocked.
  - **If missing:** Hold only that `(drop_date, system)` at Landing, log it, and keep processing all
    other systems and days.

### Landing Layer Checklist (for any future ETL project)
1. **Least-privilege connection:** Connect to S3 using a limited IAM role/profile (like `adi-pipeline`), never your admin user.
2. **Manifest check:** Confirm the day's `manifest.json` (packing slip) exists. If missing → log it and skip that day (don't crash the rest).
3. **Completeness check:** Confirm every file listed in `manifest.json` exists locally *before* uploading anything (no half-uploaded days).
4. **Idempotency + conflict routing (never overwrite Landing!):** Check each file against S3:
   - Not in S3 → upload to `landing/drops/<date>/<system>/<file>`.
   - Same size **and** same hash (`MD5`/`ETag`) → skip (idempotent).
   - Different size **or** different hash → **conflict: never overwrite**, store under `landing/conflicts/<date>/<system>/<file>` + `.conflict.json` sidecar (`when_received`, `original_file`, sizes, `original_etag`, `new_md5`, `reason`), log `WARNING`, and hold that system's `manifest.json` (D-014, full design in `docs/LANDING_DESIGN.md`).
5. **Immutable path + manifest last:** Upload each system's CSVs first and its **`manifest.json` last** (so downstream Bronze only sees it once every CSV is safely in S3).
6. **Structured logging & error handling:** Use Python `logging` (stdout → CloudWatch in AWS + `logs/landing.log` locally) — and never swallow real AWS errors (only treat `404`/`NoSuchKey` as "not uploaded yet").
- **Library:** `boto3` (AWS SDK for Python) talks to S3.

## 5. Landing Design Decisions, Trade-offs & Production

### Key design decisions & trade-offs
1. **Separate `landing/` copy (vs. straight CSV → Parquet):**
   - *Why:* Untouched raw proof for GMP audits; if Bronze has a bug, re-run from Landing without asking 9 systems to re-send data.
   - *Trade-off:* Tiny extra storage cost and one extra hop.
2. **Daily batch drops (vs. real-time streaming):**
   - *Why:* GMP source systems export once per day (no direct DB access). Way simpler and cheaper than Kafka/Kinesis.
   - *Trade-off:* Up to 24 h latency (fine for trends and 2–6 week investigations).
3. **`manifest.json` uploaded last (vs. no manifest):**
   - *Why:* Commit signal proving all CSVs for the day are safely in S3 before Bronze runs.
   - *Trade-off:* Requires source systems to send a manifest; missing manifest holds that day back.
4. **Size + MD5/`ETag` idempotency (vs. blind overwrite or size-only):**
   - *Why:* Safe to re-run and catches same-size content edits.
   - *Trade-off / lesson:* Sequential `head_object` calls across 8,846 files take ~2+ hours over the internet. For bulk backfills, use parallel uploads (`aws s3 sync`, `ThreadPoolExecutor`, or one `list_objects_v2` call). Multipart uploads put `-` in S3 `ETag`, so plain MD5 applies to single-part uploads only.

### Laptop (today) vs. real production (AWS)

| Part | Laptop (today) | Real production (AWS) |
|---|---|---|
| **Who sends files** | Python script reads `data/raw/drops/` | Source systems push via SFTP / Transfer Family / API / scheduled agent into S3 Landing |
| **Auth** | `adi-pipeline` CLI profile (`default` assumes role) | IAM role attached directly to the service (ECS / Lambda / Transfer Family) |
| **Trigger** | Manual run (`upload_landing.py` / `aws s3 sync`) | Scheduled (EventBridge/Airflow) or event-driven (S3 trigger on `manifest.json`) |
| **Tamper protection** | S3 versioning + no `s3:DeleteObject` | Same + S3 Object Lock (WORM) in strict GMP plants *(skip in dev)* |
| **Failures** | Printed to terminal (`SKIP ...`) | CloudWatch Logs + email/Slack alarm + Dead Letter Queue (DLQ) |
| **Cost control** | Noncurrent versions expire after 30 days | Lifecycle moves old CSVs (e.g. >90 days) to S3 Glacier for cheap long-term retention |

### Planned Phase 6 upgrades (not built yet — thin slice first)
- CloudWatch Logs + alarm on missing manifests / failed days
- EventBridge or S3 event trigger on `manifest.json` to start Bronze automatically
- S3 Glacier lifecycle rule for old Landing drops

### Interview summary (2 sentences)
> "My Landing layer stores immutable daily drops in S3 under date-prefixed paths, using a least-privilege IAM role and uploading `manifest.json` last as the completeness signal. Uploads are idempotent using size plus MD5/`ETag` checks—and for bulk backfills, I switch from sequential `head_object` calls to parallel sync."

## 6. Bronze Layer Design & Trade-offs

### Bronze Layer Checklist (for any future ETL project)
1. **Least-privilege connection:** Connect to S3 using `adi-pipeline` (never default admin).
2. **Manifest gate:** Only process a day if `manifest.json` exists in S3 Landing. Missing → log and skip that day.
3. **Row count check:** After reading each CSV, compare `len(df)` against the expected count in `manifest.json`. Mismatch → log and skip that file.
4. **Read raw as text:** Use `dtype=str, keep_default_na=False` so Bronze keeps **exact raw values** (no lost leading zeros, no silent `NaN` conversion). Cleaning belongs in Silver.
5. **Add audit/lineage columns:** Tag every row with `drop_date`, `source_file`, and `ingested_at` (UTC timestamp).
6. **Save as partitioned Parquet (idempotent path):** Write to `bronze/<system>/<table>/drop_date=<YYYY-MM-DD>/part.parquet` and skip partitions already built unless `overwrite=True`.

### Key design decisions & trade-offs
1. **Parquet (vs. keeping CSV in Bronze):**
   - *Why:* Columnar format — much smaller, way faster to query, and preserves column names cleanly.
   - *Trade-off:* Not human-readable in Notepad like CSV (you read it with pandas/DuckDB/pyarrow).
2. **`dtype=str, keep_default_na=False` (vs. letting pandas infer types):**
   - *Why:* Prevents silent data edits (`"00123"` → `123`, `"NA"`/`""` → `NaN`) and prevents schema crashes when a surprise `"-"` appears months later.
   - *Trade-off:* Silver must explicitly cast every column to its real type (number, datetime, etc.).
3. **Partitioning by `drop_date=YYYY-MM-DD/` (vs. one giant Parquet file):**
   - *Why:* Allows DuckDB/pandas to read just 1 day or 1 month without scanning 2 years, and makes rerunning a single day safe and isolated.
   - *Trade-off:* Many small files on disk (totally fine at 2-year / 731-day scale).
4. **Scaling lesson — `list_objects_v2` + `ThreadPoolExecutor` (vs. sequential `head_object`):**
   - *Why:* Listing existing keys once per prefix takes ~10 API calls instead of 8,846 `head_object` calls, and 10 worker threads run ~10x faster.
   - *Trade-off:* Slightly more code, careful not to set too many threads and hit S3 rate limits or memory limits.

## 7. Security: Running the Pipeline with Least Privilege
- **Never run ETL with the `default` admin user.**
- Locally, we configured an AWS CLI profile **`adi-pipeline`** in `~/.aws/config`:
  - `source_profile = default` (proves who you are)
  - `role_arn = arn:aws:iam::991756513501:role/adi-pipeline-role` (the temporary badge you put on)
- Permissions allowed: `s3:ListBucket` (bucket), `s3:GetObject` & `s3:PutObject` (files inside).
  **No delete (`s3:DeleteObject`).**
- In production (e.g., ECS/Lambda), there is no local CLI profile file — AWS attaches the IAM role
  directly to the running service.
