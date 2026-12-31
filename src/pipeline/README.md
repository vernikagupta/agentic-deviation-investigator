# ETL Pipeline (`src/pipeline`)

This package implements the Medallion ETL pipeline for GMP manufacturing data:

```text
Local Drops ──► Landing (raw S3) ──► Bronze (typed-as-text Parquet) ──► Silver (clean, deduplicated) ──► Gold (cross-system business rules)
```

For full architectural rationale, see [`docs/LANDING_DESIGN.md`](../../docs/LANDING_DESIGN.md), [`docs/BRONZE_DESIGN.md`](../../docs/BRONZE_DESIGN.md), and [`docs/SILVER_DESIGN.md`](../../docs/SILVER_DESIGN.md), and [`docs/GOLD_DESIGN.md`](../../docs/GOLD_DESIGN.md).

---

## 1. Landing Layer — `upload_landing.py` & `resolve_conflict.py`

### What It Does
**Promise:** *Every file a source system delivers is stored in S3 exactly as received, and nothing in Landing is ever overwritten or deleted.*

1. Connects to S3 using the least-privilege `adi-pipeline` IAM profile (`make_s3_client()`).
2. Bulk-lists existing S3 metadata once (`list_existing_metadata()`) via `list_objects_v2` to avoid thousands of slow `head_object` calls.
3. Runs a freshness check (`check_silent_systems()`) against `EXPECTED_DAILY_SYSTEMS` (`autoclave`, `environment`, `historian`, `line`, `mes`).
4. Uploads each `(drop_date, system)` folder in parallel (`ThreadPoolExecutor`, 10 workers), uploading CSVs first and `manifest.json` **last**.
5. Writes a permanent JSON run receipt to `landing/_runs/<UTC>.json` (`write_run_record()`).

### Edge Cases Covered & How

| Edge Case | Why It Causes an Issue | How We Handle It |
|---|---|---|
| **Identical re-send / pipeline re-run** | Re-uploading wastes bandwidth or triggers duplicate downstream processing. | `check_existing_file()` compares `size` and `ETag`/MD5 (`compute_md5()`). Exact match → **skip upload** (idempotent). |
| **Same filename, different content** | Overwriting silently destroys the original audit evidence; even with S3 Versioning, Bronze would silently read the unverified new file. | **Never overwrite.** `write_conflict()` saves the new file to `landing/conflicts/<date>/<system>/<stem>__<UTC>__<md5[:8]><ext>` + `.conflict.json` sidecar (`status="pending"`), and **holds `manifest.json`** so Bronze waits. `find_existing_conflict()` prevents duplicate conflict copies on re-runs. |
| **Conflict resolution (human decision)** | Approved corrections must reach Bronze without overwriting original v1 evidence; rejected files must remain as audit proof. | `resolve_conflict.py` (`resolve_conflict()`): **approved** → promotes to `landing/drops/<date>/v<N>/<system>/` with a `v<N>/manifest.json` (`next_version_number()`); **denied** → stays in `landing/conflicts/` with `status="denied"`, reviewer, timestamp, and reason. |
| **Missing `manifest.json` or missing listed file** | Processing a half-delivered system makes missing batches look like "zero production" downstream. | `upload_system_drop()` verifies `manifest.json` and every listed file exist locally before uploading; if anything is missing, skips that system (`skipped_missing_manifest` / `skipped_missing_files`). |
| **Network drop mid-run (partial system)** | If 3 of 5 CSVs upload before a crash, Bronze must not read a partial day. | CSVs always upload **before** `manifest.json`. Without `manifest.json` in S3, Bronze ignores that system. Re-running skips the 3 uploaded files (idempotent) and finishes the rest. |
| **Silent system outage** | Looping only over folders that exist misses a multi-day outage (zero folders = zero warnings). | `check_silent_systems()` checks every date folder against `EXPECTED_DAILY_SYSTEMS` (ignoring sparse event systems `qc`, `qms`, `cmms`, `erp`), logs `WARNING`, and records in `landing/_runs/`. |
| **Late drop / out-of-order days** | Storing Dec 25's late drop under Dec 28 corrupts date partitions. | `drop_date` always stays the **data's date** (`2026-12-25`). On daily runs (`is_backfill=False`), `delay_days > 1` logs `LATE DROP` and still uploads. |
| **Extra (unmanifested), 0-byte, or duplicate-content files** | Dropping files at ingestion loses audit evidence; deduplicating hides source bugs. | **Keep everything in Landing + log `WARNING`**: unmanifested files and 0-byte files are uploaded; `seen_md5` catches identical content under different filenames within a `(date, system)` and keeps both. |
| **One bad system vs. fatal AWS error** | One corrupt `manifest.json` shouldn't halt 8 healthy systems; `AccessDenied` shouldn't spam 4,800 errors. | Per-system exceptions are caught and recorded in `problem_systems` while other systems continue. `FATAL_S3_ERROR_CODES` (`NoSuchBucket`, `AccessDenied`, `InvalidAccessKeyId`, `ExpiredToken`) fail fast and raise immediately. |

---

## 2. Bronze Layer — `build_bronze.py`

### What It Does
**Promise:** *Convert every complete, structurally valid Landing CSV once into partitioned Parquet, keeping all values as raw text and adding audit lineage.*

1. Lists Landing manifests and existing Bronze partitions in S3 (skips already-built partitions).
2. Reads each CSV with `dtype=str` and `keep_default_na=False` so raw values are untouched (`"-"` stays `"-"`, `"007"` stays `"007"`).
3. Validates manifest metadata (`drop_date`, `system`) and compares `len(df)` against expected row count in `manifest.json`.
4. Adds lineage columns (`drop_date`, `version`, `source_file`, `ingested_at`) and writes Parquet in parallel (`ThreadPoolExecutor`, 10 workers):
   - `v1`: `bronze/<system>/<table>/drop_date=<date>/part.parquet`
   - `v2+`: `bronze/<system>/<table>/drop_date=<date>/version=<N>/part.parquet`
5. Writes a permanent run receipt to `bronze/_runs/<UTC>.json`.

### Edge Cases Covered & How

| Edge Case | Why It Causes an Issue | How We Handle It |
|---|---|---|
| **Silent type coercion / NaN conversion** | Pandas turns `"007"` into `7` and `"-"` or `"NA"` into `NaN`, losing raw source representation. | Always read with `dtype=str` and `keep_default_na=False`. Type parsing belongs in Silver. |
| **Truncated export / row-count mismatch** | A half-written CSV from a crashed source export creates wrong aggregates downstream. | Compare `len(df)` to `manifest["files"][filename]`. Mismatch → quarantine CSV + `.quarantine.json` sidecar under `bronze/quarantine/<date>/<system>/`. |
| **Corrupt / unparseable CSV or bad manifest** | One broken file must not crash the entire daily run. | Each file is wrapped in `try/except`; bad files/manifests are quarantined with the exact error reason while all other files continue. |
| **Approved v2+ corrections** | Overwriting `v1` breaks auditability; global `overwrite=True` risks wiping 2 years of data. | No global overwrite flag. Corrections land as `v2+` and write to `drop_date=<date>/version=<N>/part.parquet`, leaving `v1` intact. |
| **Re-runs & crash recovery** | Re-running should not duplicate rows or re-process finished days. | Fixed partition key per `(system, table, drop_date, version)`. Existing partitions are skipped; crashed runs resume cleanly on restart. |
| **Fatal AWS / auth errors** | `AccessDenied` or `NoSuchBucket` would otherwise quarantine thousands of files. | `FATAL_S3_ERROR_CODES` stops the run immediately and logs `CRITICAL`. |

---

## 3. Silver Layer — `silver_assembly_summary.py`

### Silver in Simple Bullet Points
- **Goal:** Turn messy raw **Bronze** text tables into **one clean, trusted table per source table** across all 2 years.
- **No cross-system joins:** Each table is cleaned on its own (joins like assembly → batch happen later in **Gold**).
- **Latest version wins:** Reads only new or changed Bronze files (tracked by `etag` in `silver/_processed_files`), including approved `v2+` corrections.
- **Standardize everything:** Fix column renames, convert `"-"` to missing, strip units (`"85 s"` → `85`), convert timestamps to **UTC**, cast numbers properly, and map cart aliases (`A1`, `FITC_A1`, `Cart A1` → `FITC-A1`).
- **One row per real thing:** Deduplicate / upsert by **cleaned business key** (e.g., `batch_id` or `equipment_id + cycle_start_utc`). If a record updates twice, the latest source update time (`record_updated_at`) wins — not delivery date.
- **Keep history for changing records (D-017):** Tables like `mes_batches`, `cmms_work_orders`, and `qms_deviations` also keep a `_history` table so **"as of"** investigations never see future updates.
- **Never silently drop bad rows:** Junk or unparseable rows go to `silver/_quarantine/` with the exact reason.
- **Safe switch + receipt:** Write to a new `run=<id>/` folder → check gates (unique keys, reconciliation, ≤5% quarantine, didn't shrink) → flip `_current.json` → record the run in `silver/_runs/`. If anything fails, users stay on the last good table!

### How `_current.json` Works (Atomic Switch)
Each Silver table has a tiny 1-line pointer file `silver/<table>/_current.json` that stores which `run=<UTC>` folder is currently live:
```text
silver/mes_batches/
  _current.json                  → {"path": "run=20261230T145500Z"}
  run=20261229T145500Z/part.parquet   # old complete copy (kept for rollback)
  run=20261230T145500Z/part.parquet   # new copy (switched only after all gate checks pass)
```
- **Why?** A new run writes and validates inside a **new** `run=<UTC>` folder while readers keep using the old one. Only when **all** gate checks pass do we update `_current.json` — so a crash halfway never exposes a partial or broken table.
- **How users read it:** A helper function reads `_current.json`, gets the folder name, and opens `part.parquet` from inside it. Readers never have to check `_current.json` manually.
- **Industry equivalent:** This is the lightweight, plain-S3 version of what **Delta Lake** (`_delta_log/`), **Apache Iceberg** (`metadata.json`), and **Snowflake / AWS Glue** do behind the scenes.

### The 4 Gate Checks Before Flipping `_current.json`
1. **Unique business keys:** Every key appears at most once (zero duplicates after upsert).
2. **Row count reconciliation:** `rows read == rows kept + rows merged as dupes + rows quarantined` (zero silent loss).
3. **Quarantine rate ≤ 5% per file:** Normal junk is ~1%; > 5% signals a file/schema problem → hold the file and alert.
4. **Table didn't shrink:** `new row count >= old row count` (upsert never deletes keys; a smaller table means a filter bug).

If **any** gate fails, `_current.json` and `silver/_processed_files` are **not** updated — users stay on the last good table. Only after all 4 pass do we flip `_current.json`, record processed files, and write `silver/_runs/<UTC>.json`.

### What It Does
**Promise:** *Turn raw Bronze text into one clean, typed, deduplicated table per source table across all days, with zero silent row drops.*

Currently implemented for `historian_assembly_summary` (`docs/SILVER_DESIGN.md` §12.1):
1. Detects header schema (`V1_COLUMNS` pre-Oct 2025 vs. `V2_COLUMNS` post-Oct 2025) and maps to one canonical schema.
2. Parses `cycle_start_utc` / `cycle_end_utc` to UTC, strips units (e.g., `"85 s"` → `85.0`), converts `"-"` / `""` to missing, and casts numeric columns.
3. Maps 4 raw cart spellings (`A1`, `FITC_A1`, `FITC-A1`, `Cart A1`) to canonical `equipment_id` via `data/reference/equipment_master.csv`.
4. Quarantines junk/invalid rows with explicit reasons and deduplicates on `(equipment_id, cycle_start_utc)`.
5. Verifies full row-count reconciliation (`rows_read == rows_kept + rows_merged_dupes + rows_quarantined`).

### Edge Cases Covered & How

| Edge Case | Why It Causes an Issue | How We Handle It |
|---|---|---|
| **Schema evolution (v1 vs. v2 historian upgrade)** | Post-Oct 2025 files renamed columns and split `FIT_Cycle_Window` into separate UTC columns. | Matches against `V1_COLUMNS` or `V2_COLUMNS` and normalizes to one canonical schema. **Unknown columns raise `ValueError`** (hold file, never guess). |
| **Inconsistent equipment naming** | Same cart written 4 ways (`A1`, `FITC_A1`, `FITC-A1`, `Cart A1`) creates fake duplicates on group-by. | Canonicalize via `equipment_master.csv` **before** building the deduplication key. Unknown equipment → quarantined as `"unknown equipment"`. |
| **Junk / empty assembly rows** | Historian logs 0-attempt, 12-minute empty rows that skew assembly counts. | Rows with `attempts == 0` and all results empty are quarantined as `"empty assembly row"`. |
| **Unparseable timestamps** | Bad date strings break time-window joins in Gold. | Quarantined with reason `"cannot parse timestamp"`. |
| **Missing Pre-IT flow with `attempts >= 1`** | Looks like a failed/zero reading if unmarked. | Row is kept and explicitly flagged with `preit_flow_not_recorded`. |
| **Duplicates & late/v2 corrections** | Resends or `v2` corrections create duplicate assemblies. | Upsert/deduplicate on `(equipment_id, cycle_start_utc)` using winner rule: highest `version` → latest `drop_date`. |
| **Silent row loss** | A filter bug could quietly drop valid data. | Reconciliation assertion checks `rows_read == rows_kept + rows_merged_dupes + rows_quarantined`. |

---

## 4. S3 Folder Layout Summary

```text
landing/
  drops/<YYYY-MM-DD>/<system>/<file>.csv        # v1 immutable raw files + manifest.json (uploaded last)
  drops/<YYYY-MM-DD>/v<N>/<system>/...          # approved v2+ corrections
  conflicts/<YYYY-MM-DD>/<system>/              # <stem>__<UTC>__<md5[:8]><ext> + .conflict.json
  _runs/<UTC>.json                              # permanent Landing run receipts

bronze/
  <system>/<table>/drop_date=<YYYY-MM-DD>/part.parquet
  <system>/<table>/drop_date=<YYYY-MM-DD>/version=<N>/part.parquet
  quarantine/<YYYY-MM-DD>/<system>/             # mismatched/corrupt files + .quarantine.json
  _runs/<UTC>.json                              # permanent Bronze run receipts
```

---

## 5. Running & Testing

```bash
# Run all pipeline unit tests
pytest tests/test_upload_landing.py tests/test_resolve_conflict.py tests/test_build_bronze.py tests/test_silver_assembly_summary.py

# Run Landing upload (uses AWS_PROFILE="adi-pipeline")
python -m src.pipeline.upload_landing

# Run Bronze build
python -m src.pipeline.build_bronze

# Run Silver build
python -m src.pipeline.build_silver

# Run Gold build (after Silver; full rebuild of the 4 Gold tables)
python -m src.pipeline.build_gold
```

---

## 6. Real Issues Caught & Fixed (During Live AWS Runs)

| Layer | Issue Caught Live | Root Cause | Fix |
|---|---|---|---|
| **Landing** | `MissingDependencyException: botocore[crt]` | `default` profile uses modern browser login (`aws login`), which requires the `crt` extra for `boto3` | Changed `requirements.txt` to `boto3[crt]>=1.34` |
| **Landing / Bronze** | Sequential `head_object` took 2+ hours across 8,846 files | 2 separate network calls per file from laptop to `us-east-1` | Bulk-list keys once with `list_objects_v2` paginator + `ThreadPoolExecutor(max_workers=10)` |
| **Silver** | Normal daily files falsely held at `20.0%`–`100.0%` quarantined | On tiny 1–5 row daily files, 1 normal junk row explodes the `%` rate | Added `MIN_ROWS_FOR_RATE_GATE = 50` (per-file and Gate 4 `%` checks only fire on ≥ 50 rows; junk rows are still quarantined normally) |
| **Silver** | All post-Oct 2025 `test_signals` files held at `5.3%` quarantined | v2 step tag suffix was coded as `"STEP_IDX"` instead of the real `"STEP"` (`PLT1.LB.FITC1.STEP`) | Fixed `"STEP_IDX"` → `"STEP"` in `silver_test_signals.py`. Because held files were never marked done in `_processed_files`, re-running Silver picked up only those 365 files and finished with `2,125,464` rows, `0` quarantined |
| **Silver** | Reading ~2,100 Bronze Parquet files sequentially took ~10 min | Single-threaded S3 `get_object` loop | Parallelized Bronze reads inside `build_silver.py` with `ThreadPoolExecutor(max_workers=10)` (~1.5 min total) |
| **Silver** | Unknown/renamed columns in one file would stop the whole table run | `clean_fn(raw_df)` raised `ValueError` uncaught inside `_process_one_file()` | Caught `ValueError` per file in `build_silver.py`: logs `ERROR: HOLD FILE`, adds to `held_files` in `silver/_runs/`, skips `_processed_files` so it retries after fix, and keeps processing all valid files |
| **Silver** | Small daily files (`<50` rows) never triggered the 5% quarantine `%` gate | Per-file `%` only works on large files (`test_signals`) | Split rules into **row** (normal junk/test) vs. **file** (`FILE_LEVEL_RULE_IDS` parse/tag errors → hold file immediately), hold any multi-row file where **all rows** fail, and added an alert-only **14-day rolling quarantine rate** (`check_rolling_quarantine_rate()`) saved to `silver/_runs/` |
| **Silver** | `available_from` used `record_updated_at` (write time) instead of arrival time | Fine for MES (same-day), but leaks late records like QMS (1–5 days late) into past `"as of"` queries | Changed `available_from` to arrival time (`ingested_at` → `drop_date` UTC → `record_updated_at` fallback) in `silver_mes_batches.py` before adding CMMS/QMS |
| **Silver** | Gate 2 reconciliation had a `pass` placeholder | Comparing total table growth couldn't distinguish inserts from updates | Split into **Gate 2a** (`rows_read == incoming_clean + quarantined`) and **Gate 2b** (`combined == new_df + merged_dupes`) in `run_gate_checks()` |
| **Silver** | No lock against simultaneous runs + `_history` switched before main table | Two concurrent runs could collide; crashing between switches left `_history` and main out of sync | Added atomic S3 lock (`IfNoneMatch="*"` on `silver/_locks/<table>.lock.json`) and switched main `_current.json` **before** `_history` `_current.json` |
