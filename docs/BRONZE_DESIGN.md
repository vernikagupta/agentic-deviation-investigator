# Bronze Layer Design

Written from our design review on 28 Dec 2026, in the same way as `docs/LANDING_DESIGN.md`. Read it top to
bottom: each part follows from the one before. Code today: `src/pipeline/build_bronze.py`.

## 1. Why bronze exists

Landing holds about 9,000 CSV files exactly as delivered. Silver will be rebuilt many times, every time a
cleaning rule is fixed or changed. Without bronze, every rebuild would re-read and re-parse all those CSVs.
Bronze turns them, once, into one fast table per system, in Parquet, with lineage on every row.

Bronze also separates two kinds of problems:
- **File problems** (unreadable file, wrong row count, missing columns) are caught and quarantined in bronze.
- **Data problems** (cart aliases, units, time zones, duplicates) are handled in silver.

So when something goes wrong, it is clear which kind of problem it is and where to look.

**Why Parquet and not CSV.** Measured on the filling checks table (630,000 rows, 2 years): CSV 35.1 MB,
Parquet 1.5 MB (about 23× smaller); reading the whole table 0.36 s vs 0.04 s; reading 2 columns 0.01 s.
Parquet stores data by column (only needed columns are read), compresses similar values well, needs no text
parsing on each read, and stores column names and types in the file. Trade-offs: it cannot be opened in a text
editor (landing keeps the CSVs for that), and one small file per table per day means many small files, which
larger systems combine later (compaction).

**Alternatives considered.** Skipping bronze (landing → silver) is common in small projects or when landing
files are already query-friendly. A "virtual" bronze (a query engine reading landing CSVs directly) is another
option. Here bronze is kept, but **thin**: convert, check, add lineage, nothing else.

## 2. What bronze promises

**Bronze holds every complete, readable file from landing as a table, with every value exactly as the source
sent it and every row traceable to its file. Anything that could not be loaded is recorded with a reason,
never silently dropped.**

"Complete and readable" means structurally valid: readable, the expected columns, and the row count from the
manifest. The values can still be messy (`"-"` for missing, a cart written 4 ways, duplicates, IST times).
That is on purpose: interpreting values is silver's job.

## 3. What bronze does today, step by step

1. List the file names in landing and in bronze (cheap: names only, no file is opened).
2. Pick the days that have a `manifest.json` in landing (uploaded last, so the day is complete).
3. For each file in the manifest, work out its bronze path:
   `bronze/<system>/<table>/drop_date=<YYYY-MM-DD>/part.parquet`. If it already exists, skip it.
4. Read the CSV from landing with every column as text (`dtype=str`) and no missing-value conversion
   (`keep_default_na=False`), so `"-"` stays `"-"` and `"007"` stays `"007"`.
5. Compare the row count with the manifest. Mismatch → skip the file.
6. Add lineage columns: `drop_date`, `source_file` (exact landing path), `ingested_at` (UTC).
7. Write Parquet to S3. Ten days run in parallel; a summary is printed at the end.

Bronze does **not** rename columns, fix cart names, convert time zones, remove duplicates or join tables.

## 4. What can go wrong

**From the input (landing)**
1. A file is corrupted or cannot be parsed.
2. Columns are missing or unexpected.
3. Two valid schemas for the same table: the historian upgrade on 1 Oct 2025 renamed columns.
4. Parsing traps: commas inside quoted text, line breaks inside work order notes, another encoding.
   These can make the row count look wrong when the file is fine.
5. A late or backfilled day arrives after bronze already ran.
6. An approved conflict correction arrives for a day bronze already built.

**From the run itself**
7. One bad file stops the whole run.
8. A crash halfway through a day: some tables written, others not.
9. A re-run creates duplicates (if a layer appends instead of writing one file per day).
10. Two runs work on the same day at the same time.

**From people and permissions**
11. Someone runs it with `overwrite=True` by mistake and rewrites 2 years of bronze.
12. The pipeline role loses read or write permission.

**Our own code**
13. Missing values silently converted to NaN by pandas, or types changed (`"007"` → `7`).
14. A file written to the wrong bronze path.

## 5. Three kinds of errors, three actions

Retrying only helps for some errors:

| Error type | Examples | Retry helps? | Action |
|---|---|---|---|
| **Temporary** | Network drop, S3 busy for a moment | Yes | Retry 2–3 times with a short wait; if it still fails, quarantine and alert |
| **Problem in the file** | Corrupted, cannot be parsed, row count ≠ manifest, columns wrong | No: the file is just as broken next time | Quarantine **immediately**, log with reason, continue with the next file |
| **Problem in the whole system** | AccessDenied, bucket missing | No, and every file would fail the same way | **Stop the whole run** and alert loudly (one clear alert, not 9,000 quarantined files) |

## 6. How each case is handled

| # | Case | How it is handled |
|---|---|---|
| 1–2 | Corrupted file, wrong columns | Quarantine with reason; the other files of the day still load (section 7) |
| 3 | Two schemas | Bronze accepts both known header sets as valid. Mapping them to one schema is silver's job |
| 4 | Parsing traps | Read with a proper CSV parser (handles quotes and line breaks). If the count still differs, quarantine with the actual and expected counts so a person can see it |
| 5 | Late day | Picked up automatically: its bronze files do not exist yet, so the next run builds them |
| 6 | Approved correction | Arrives as a new version in landing (`v2/`); bronze writes `drop_date=<date>/version=2/`, version 1 stays (D-016) |
| 7 | One bad file | Each file is processed inside its own error handling; failures are recorded and the loop continues |
| 8 | Crash halfway | Restart. Files already written are skipped, missing ones are built. An S3 write either completes or does not appear, so there is never a half file, only a half day, and a restart fixes it. The crashed run is recorded |
| 9 | Duplicates on re-run | One file per table per day at a fixed path, so a re-run replaces, never appends |
| 10 | Two runs at once | The scheduler allows only one run at a time. The second run logs "skipped: another run in progress" (never skips silently). Locks (with "create only if missing" and an expiry) are for later, when several jobs share data |
| 11 | `overwrite=True` by mistake | Remove the global overwrite option. Corrections come as versions (D-016), so normal runs never overwrite. A real rebuild (a bug in bronze itself) is narrow (one table, explicit dates), logged with who and why, and ideally written to a new location (`bronze_v2/`) and checked before silver switches to it |
| 12 | Permission error | Stop the run, alert |
| 13 | NaN / type changes | Prevented by `dtype=str` and `keep_default_na=False` |
| 14 | Wrong path | Paths come from one function (`make_bronze_key`); a test checks it |

## 7. When one file of a day fails

Bronze still loads the other files of that day and quarantines the bad one. Bronze works file by file, and
holding back good files gains nothing.

The question "should we wait for the missing file?" belongs to the layer that joins. Silver cleans each table
on its own, so it can continue. Gold joins systems (for example historian assemblies with MES batches), so gold
checks that every system it needs is complete for that day, and either waits or builds the day marked
incomplete (same rule as D-015). Each layer decides only about its own output.

## 8. What is recorded

- **Quarantine records** in `bronze/_quarantine/`: landing path, drop date, error type, error message, time.
  The file itself is not copied; the original is safe in landing.
- **Run record** in `bronze/_runs/<run timestamp>.json`: days processed, files written, skipped, quarantined,
  run stopped or not, and why.

## 9. Compared with the current code (`build_bronze.py`)

| Item | Today | Gap |
|---|---|---|
| Raw text, no NaN conversion | ✔ | — |
| Row count vs manifest | ✔ quarantined with `.quarantine.json` sidecar | — |
| Lineage columns | ✔ (`drop_date`, `version`, `source_file`, `ingested_at`) | Optional: also store the landing file's MD5 |
| Fixed path per table per day, skip if built | ✔ | — |
| Late days picked up | ✔ | — |
| One bad file stops the run | ✔ per-file `try/except`, quarantined, other files continue | — |
| Error types (temporary / file / system) | ✔ fatal S3 errors stop fast; file errors quarantine | Explicit retry wrapper for temporary errors |
| Quarantine records | ✔ `bronze/quarantine/<date>/<system>/` (file + `.quarantine.json`) | — |
| Run record | ✔ `bronze/_runs/<UTC>.json` | — |
| Expected columns check (both schemas) | ✘ | Known header sets per table |
| Version partitions (D-016) | ✔ `version=<n>/` for `v2+` (v1 backward-compatible) | — |
| Global `overwrite` flag | ✔ removed (corrections arrive as `v2+` only) | — |
| One run at a time | ✘ | Scheduler setting; log when skipped |
| Tests | ✔ 6 unit tests in `tests/test_build_bronze.py` | — |

Next coding steps, in order: expected columns check (both schemas) → scheduler single-run lock → Silver layer.

## 10. Interview summary

> "Bronze converts each landed CSV once into Parquet, one file per table per day, keeping every value as raw
> text and adding lineage so any row traces back to its source file. It checks structure, not content: row
> counts against the manifest and expected columns. File problems are quarantined with a reason while the rest
> of the day still loads; temporary errors are retried; system errors stop the run with one clear alert.
> Re-runs are safe because paths are fixed per day, corrections arrive as new versions instead of overwrites,
> and the decision to wait for missing data sits in the layer that joins."
