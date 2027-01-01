# Silver layer design

Status: design complete (28 Dec 2026), not built. First build: the FIT cart tables only (section 12).
As-of history decision finalized: Option B (D-017, section 7).

Input: bronze as built by `src/pipeline/build_bronze.py` (commit 73ce40f):
`bronze/<system>/<table>/drop_date=<date>/part.parquet` (v1) and
`bronze/<system>/<table>/drop_date=<date>/version=<N>/part.parquet` (approved corrections, D-016).

Layers: landing (exact copy of what arrived) → bronze (same data as Parquet, with lineage) →
**silver (one clean table per source table)** → gold (business rules across sources).

## 1. Promise

Silver takes the **latest version** of every file from bronze (v2 over v1, D-016) and, for each source
table, gives **one clean table across all days**.

For example: `silver/mes_batches`, `silver/historian_assembly_summary`, `silver/historian_test_signals`.

Every silver table has:
- **Correct types:** numbers as numbers, timestamps as timestamps, not text.
- **Standard names:** one spelling per thing (cart written 4 ways in the source becomes one form, e.g. `B1`).
- **Standard units and UTC:** one unit per measurement; all timestamps converted to UTC.
- **One row per real thing:** duplicates and resends removed; when a record is updated, the latest
  version is kept.
- **No silent drops:** bad rows go to quarantine with a reason, never deleted without a record.
- **Lineage:** every row can be traced back to its bronze file (`source_file`, `drop_date`).
- **Same input, same output:** re-running on the same bronze data gives the same silver tables.

## 2. Why one table per source table (not per system, not per drop)

- **Not per system:** one system sends several files with different content (for example the historian
  sends `assembly_summary.csv` and `test_signals.csv`). Different content needs different tables.
- **Not per drop:** users and agents ask "show me batch B556224", not "show me the file from 3 Nov".
  They need one table with all days combined.

## 3. What silver does NOT do

Silver does **not** join systems (for example, matching an assembly to its batch). Joins happen in **gold**.

Why:
1. **A late source doesn't block others.** Each silver table depends on one source only. If MES is late,
   the historian silver table can still be built.
2. **Joins are business rules.** "Which batch does this assembly belong to" uses time windows, cancelled
   batches and changeover gaps (D-012). That is a business decision, not cleaning. Keeping it in gold
   means the rule can change without re-cleaning any data.
3. **Reuse.** A clean `mes_batches` table serves many gold tables and agent tools. A joined table
   serves only one purpose.
4. **Easier to find bugs.** If a gold number is wrong, check silver first. If silver is right, the bug
   is in the join.

**Interview answer:** "Silver gives one clean, trusted table per source. Gold applies business rules
across sources. Separating them means a late source doesn't block the others, and I can change a rule
without re-cleaning."

## 4. Idempotency: running silver again must not change the result

Rule: **processing a file twice must give the same result as processing it once.**
If nothing changed in bronze, a re-run skips.

### 4.1 Two ways to build

| Option | How | Good | Bad |
|---|---|---|---|
| A. Full rebuild | Rebuild the whole table from all bronze files whenever anything changed | Very simple, always correct, v2 corrections picked up automatically | Slow and costly when data is very large |
| B. Incremental + upsert | Read only new or changed bronze files, upsert their rows by key | Fast at scale; what production uses | More logic: keys, winner rule, history |

**Chosen:** B (CLAUDE.md asks for idempotent, incremental processing). A is kept as a **test**: a full
rebuild must give exactly the same table as the incremental runs. If they differ, there is a bug.

Our data is small (2 years, biggest table ~630,000 rows), so a full rebuild takes seconds. Real teams
also use full rebuilds for small and medium tables (in dbt this is called "full refresh").

### 4.2 Write to a new location, then switch

- A run writes to a new folder, e.g. `silver/mes_batches/run=20261228T1030/`.
- Users keep reading the old folder until the new one is fully written and checked.
- Then one small pointer is changed (e.g. `silver/mes_batches/_current.json` → `{"path": "run=20261228T1030"}`,
  or the table location in AWS Glue).
- **If the run crashes halfway:** the switch never happens. Users see the old, complete table, with no
  error and no broken data. The half-written folder is ignored and deleted later.
- **Without this:** a crash leaves a mix of new, old and missing files. Users see a half table, often with
  no error, only wrong numbers. That is worse than an error, because nobody notices.

### 4.3 Which bronze files are new or changed: history table

Silver keeps a table of the bronze files it has used: `silver/_processed_files`.

Columns: `bronze_key`, `source_table`, `drop_date`, `version`, `etag` (file fingerprint), `rows_read`,
`rows_quarantined`, `run_id`, `processed_at`.

Each run:
1. List all bronze files.
2. Compare with the history table.
3. Not in history → **new** → process.
4. In history but a different `etag` → **changed** → process again.
5. Otherwise → skip.

**Why not use S3 timestamps ("files modified after the last run")?**
- A file written while a run is going on can be missed.
- If a run fails, it is unclear which "last run time" to trust.
- A timestamp says when a file changed, not whether its content changed.
- It gives no record of which file built which silver rows (needed for audit).

**Why not only "latest date processed"?** A v2 correction for 3 Nov that arrives on 20 Dec would be
missed, because 3 Nov is already behind the marker.

**Order rule: write the history row only after the silver write succeeds.**
- History first, then silver crashes → history says "done", the data never reached silver → the next run
  skips the file → **data lost silently**.
- Silver first, then the run crashes before history → the next run processes the file again → safe only
  because of the upsert (4.4).

### 4.4 Upsert, not append

**Upsert** = **up**date + in**sert**: if a row with that key is already in silver, update it; if not, insert it.

| Case | What history does | With append | With upsert |
|---|---|---|---|
| Re-run, nothing changed | Skip | - | - |
| New file | Process | Rows added | Rows inserted |
| Same name, content changed | Process again (`etag` differs) | Old rows stay + new added → duplicates, old values | Rows with the same key updated → correct |
| Same content, different name | Looks new → process | Every row added twice → duplicates | Every key already exists → same values written → no change |

**Lesson:** history decides **which files to read**. Upsert by key makes sure **rows never duplicate**,
whatever the file is called. History alone is not enough (last row of the table). Upsert is the real safety net.

## 5. Keys

A **key** (business key) is the column, or set of columns, that identifies **one real thing**: one batch,
one test, one reading. Never the file name or row number.

Purpose: the key is how silver answers **"do I already have this thing?"**, so it updates instead of
adding a duplicate.

Example: bronze has two rows for one batch.

| batch_id | status | batch_end | record_updated_at |
|---|---|---|---|
| B556224 | IN_PROGRESS | (empty) | 3 Nov 06:30 |
| B556224 | COMPLETED | 4 Nov 09:51 | 4 Nov 09:51 |

- 3 Nov: `B556224` not in silver → insert.
- 4 Nov: `B556224` already in silver → update to COMPLETED.
- Result: 1 row. Without a key: 2 rows for one batch, and batch counts are wrong.

**Unique where?**
- In **silver**: one row per key.
- In **bronze**: the same key can appear many times (two deliveries, resends). Silver turns them into one row.

### 5.1 Keys per table

Tables with an ID:

| Silver table | Key | Note |
|---|---|---|
| `mes_batches` | `batch_id` | Arrives twice (IN_PROGRESS, then COMPLETED/CANCELLED) |
| `autoclave_cycles` | `cycle_id` | |
| `cmms_work_orders` | work order number | Arrives twice (WAPPR, then COMP) |
| `qms_deviations` | deviation number | Arrives twice (Open, then Closed) |
| `erp_material_movements` | `document_no` | A reversal (movement 262) is a new document, not an update |

Tables with no ID use a **composite key** (several columns together):

| Silver table | Key |
|---|---|
| `historian_assembly_summary` | cart + cycle start time (UTC) |
| `historian_test_signals` | tag + timestamp |
| `line_filling_checks` | filler + needle + check time |
| `line_stoppering_checks` | station + check time |
| `environment_room_conditions` | line + timestamp |

(Remaining tables, e.g. post-use tests, cart alarms, Tyvek alarms, QC incoming: keys to confirm during
their walkthrough.)

**Rule: build the key from cleaned values, not raw values.** The same assembly resent as cart `FITC_B1`
and as `B1` looks like two different keys if raw text is used, and the duplicate survives. So cleaning
(standard names, UTC) happens **before** the upsert.

**Check after every run:** count rows per key. Any key with more than 1 row → the run fails → alert, and
do not switch to the new table (4.2).

### 5.2 Which row wins when two rows have the same key

"Latest" must name a column. Rule, in order:
1. **Highest source update time**, where the table has one (MES `record_updated_at`, CMMS, QMS).
2. If tied or missing: **highest version** (an approved correction wins, D-016).
3. If still tied: **latest drop date**.

**Why source time first, not drop date:** files can arrive late. An old IN_PROGRESS row arriving 2 days
late has the newest drop date. By drop date it would overwrite COMPLETED, which is wrong.
`record_updated_at` does not change with delivery.

**Tables with no update time** (historian resends, line checks): a resend usually has the same values, so
either row is fine. Rules 2 and 3 still pick one, so the result is always the same.

## 6. Which bronze file is "the latest version"

- For each (table, drop_date), use the file with the **highest version**: `version=2` replaces the v1 file
  of that day for that table.
- A v2 manifest lists only the corrected files (D-016), so other tables of that day stay on v1.
- When a v2 appears, its `etag` is new in the history table (4.3), so that day is processed again and the
  upsert replaces the old rows. The winner rule (5.2, rule 2) makes sure v2 wins over v1.

## 7. Decision (D-017): keep the history of each record ("as of" questions)

**Problem.** CLAUDE.md: investigations use only data available at the investigation time. The upsert
keeps only the latest version of each key. Example: an agent investigating "as of 3 Nov 12:00" must see
batch B556224 as `IN_PROGRESS`, but the silver table only has `COMPLETED`. Same for QMS: a deviation's
first assessment (which can be wrong) is replaced by the closed root cause.

| Option | How | Good | Bad |
|---|---|---|---|
| A. Current table only | One row per key, latest version | Simple | "As of" questions get future data. Breaks a fixed acceptance criterion |
| B. Current table + history table | `silver/<table>` (one row per key) **and** `silver/<table>_history` (every version, with `available_from` = when it arrived) | Fast normal queries, correct "as of" queries | Two tables to keep in step |
| C. History table only | Every version; "latest" computed when queried | One source of truth | Every normal query must filter to the latest version; easy to forget |

**Decided (D-017): Option B.** `available_from` = the landing time of the file (from the bronze lineage). An
"as of T" query reads `_history` where `available_from <= T` and takes the latest version per key.
Needed for MES, CMMS and QMS (records that change). For readings that never change (signals, line checks)
the current table is enough.

## 8. Steps in one silver run (per table)

1. **Lock:** one run at a time per table (same as bronze). A second run is skipped and logged.
2. **Find work:** list bronze files, compare with `_processed_files` (4.3). Nothing new → skip, write the
   run record, stop.
3. **Read** the new or changed bronze files (all columns are text in bronze).
4. **Detect the header format** (old / new / unknown) and map columns to one name each (section 12).
5. **Clean** each row: types, `-` → missing, units, UTC, standard names (equipment master).
6. **Quarantine** rows that fail a rule, with a reason (section 10).
7. **Build the key** from cleaned values (5.1).
8. **Upsert** into the current table (and `_history`, if option B in section 7), written to a new run folder (4.2).
9. **Gate checks** (section 9). Any failure → do not switch, alert.
10. **Switch** `_current.json` to the new run folder.
11. **Write history rows** in `_processed_files`, only now (4.3).
12. **Write the run record** (section 11).

Every silver row also carries lineage: `bronze_key`, `drop_date`, `version`, `source_file`, `silver_run_id`.

## 9. What can go wrong, and the action

Action types (same as landing and bronze): **log** · **quarantine row** (row goes to quarantine, the run
continues) · **hold file** (the whole file is not used, the rest continues) · **fail table** (no switch;
the old table stays) · **stop run** (every table would fail the same way).

| # | What goes wrong | How we detect it | Action |
|---|---|---|---|
| 1 | Nothing new in bronze | History table: no new or changed files | Log, skip |
| 2 | Known schema change (historian upgrade, 1 Oct 2025) | Header matches the old or the new column set | Map both to one name (section 12). Normal, log only |
| 3 | **Unknown columns** (a new upgrade, a column missing or added) | Header matches neither known set | **Hold file** + alert. Never guess which column is which |
| 4 | A value cannot be converted (text in a number column, bad date) | Conversion fails for that row | Quarantine row, reason "cannot parse <column>" |
| 5 | Missing value written as `-` | Value is `-` | Set to missing, keep the row |
| 6 | Junk row (assembly: attempts 0, 12 min, all results empty) | Rule per table (section 12) | Quarantine row, reason "empty assembly row" |
| 7 | **Unknown equipment name** (not in `equipment_master.csv`) | Mapping returns nothing | Quarantine row "unknown equipment" + alert the data owner to update the master. After the fix, delete that file's row from `_processed_files` so it is processed again |
| 8 | Duplicate or resend | Same key | Upsert (4.4). Normal |
| 9 | Late rows, outage backfill | Data date older than drop date | Accept; upsert inserts rows for past dates. Normal |
| 10 | v2 correction | New `etag` in history | Process the day again; v2 wins (section 6) |
| 11 | **Too many rows quarantined in one file** | Quarantined > 5% of the file's rows | **Hold file** + alert |
| 12 | **Key not unique** after the upsert | Count rows per key > 1 | **Fail table** + alert |
| 13 | **Table got smaller** than the last good run | Row count new < old | **Fail table** + alert |
| 14 | A table has not received new data for a long time | No new bronze file for that table for 3+ days | Log a warning; check the calendar first (no batches on some days, Christmas shutdowns, MES finding #11) |
| 15 | Code bug or crash halfway | Exception | Old table stays (4.2); history not written, so the next run retries |
| 16 | AccessDenied, bucket missing | AWS error code | **Stop run** + alert |
| 17 | Two runs at once | Lock exists | Skip the second run, log it. A lock older than 2 h belongs to a run that died: take it over (delete, then create-only-if-missing) and log ERROR. A lock that cannot be deleted is logged as ERROR. The pipeline role may delete only `silver/_locks/*` and `gold/_locks/*` |

**Why 5% in #11:** on normal days about 1% of assembly rows are junk (27 of 2,834). 5% is five times the
normal rate: high enough not to fire on a normal day, low enough to catch a systematic problem (for
example a new export format where every row fails). A problem in every row is a file problem, not a row
problem, so the whole file is held. The number goes in config, not code, and is tuned per table.

**Why #13 fails the table:** an upsert only inserts or updates, it never removes keys. A smaller table means
a bug (for example a wrong filter). If rows are removed on purpose (a new rule), run a logged full rebuild
instead.

## 10. Quarantine

- Path: `silver/_quarantine/<table>/run=<run_id>/part.parquet`.
- Columns: all raw columns from bronze (text, unchanged) + `reason` + `rule_id` + `bronze_key` + row
  number + `silver_run_id`.
- Quarantined rows are never deleted. A person can see why each row was rejected.
- **Expected quarantine, not an alarm:** junk rows (assembly #8), test batches `B000000`, `B000001`,
  `NA-PENDING` (MES #3). The run record counts them, and an alert fires only past the threshold (9, #11).

## 11. Proof and alerts

**Run record:** `silver/_runs/<run_id>.json`, one per run, with: run time, tables processed, files read,
rows read / written / updated / quarantined / merged as duplicates, gate check results, switched yes/no,
and the error if any.

**Reconciliation (part of the gate):** for each file,
rows read = rows written (inserted + updated) + rows merged as duplicates + rows quarantined.
If the numbers don't add up, rows were lost → fail table.

| Who gets alerted | For what |
|---|---|
| Data engineer (pipeline owner) | Fail table, stop run, held file, too many quarantined rows, crash |
| Data owner (historian / MES admin) | Unknown columns (#3), unknown equipment (#7) |
| No one (log only) | Skip, normal duplicates, late rows, expected quarantine |

In AWS: logs go to CloudWatch; an alarm on ERROR lines sends an email (SNS). Locally: `logs/silver.log`.

## 12. First build: FIT cart tables only (thin slice)

Order: `historian_assembly_summary` → `mes_batches` → `historian_test_signals`. The rules come from the
data walkthrough (`DATA_FINDINGS.md`); the finding numbers are in brackets.

### 12.1 `historian_assembly_summary`
2,834 rows in the files → **2,776 real assemblies**. Key: `equipment_id` + `cycle_start_utc`.

| Fix | Rule |
|---|---|
| Two header formats (#1, #2) | Map old and new names to one name each, including `Attempts` → `preit_attempts` and `PUPSIT_Flow` → `pupsit_diff_flow_ml_min` |
| Old names mean Pre-IT only (#3) | `Wetting_Time` → `preit_wetting_time_s`, `Attempts` → `preit_attempts` |
| Old cycle window is one text `"start - end"` (#4) | Split into `cycle_start_utc` and `cycle_end_utc`, convert to UTC |
| Old wetting time is text with unit `"85 s"` (#5) | Remove the unit, convert to a number |
| `-` means missing (#6) | Set to missing |
| Flow missing but attempts ≥ 1 (#7, 28 rows) | Keep the row, flag `preit_flow_not_recorded` |
| Junk rows: attempts 0, exactly 12 min, all results empty (#8, 27 rows) | Quarantine, "empty assembly row" |
| Cart written 4 ways (#9) | Map to `equipment_id` via `equipment_master.csv`; unknown → quarantine |
| Duplicates, 18 of 31 with a different cart spelling (#10) | Upsert on the key **after** the cart mapping |
| Late rows (#11) and the Line A outage backfill (#12) | Accept past dates |

**Check:** after a full run, the table has exactly **2,776 rows** and **27 quarantined**. Any other number
means a rule is wrong.

### 12.2 `mes_batches`
2,749 rows → **1,376 batch IDs** → **1,373 real batches** in the current table. Key: `batch_id`.

| Fix | Rule |
|---|---|
| Each batch arrives twice (#2) | Winner = latest `record_updated_at` (5.2) |
| Test and placeholder records (#3) | Quarantine, "test batch" / "pending ID" |
| Counts are text (#8) | Convert to numbers |
| Overlapping batches on a line (#9, none today) | Check after every run; an overlap → fail table + alert (it would let one assembly match two batches in gold) |
| Missing files on some days (#1, #11) | Not an error; a day without batches sends nothing |

**Check:** 1,373 rows: 1,360 `COMPLETED` + 13 `CANCELLED`; 3 quarantined.
This table needs the as-of history (section 7).

### 12.3 `historian_test_signals`
2,125,464 rows. Key: `equipment_id` + `signal` + `timestamp_utc`.

| Fix | Rule |
|---|---|
| Two tag formats, 36 tags (#3, #7) | Split the tag into `equipment_id` + `signal` (flow, pressure, step); map both formats; unknown prefix → quarantine "unknown tag prefix" |
| `Questionable` quality (#5, #5a) | Keep the rows and the quality column; flag "step marker questionable" when step 1300 is Questionable but flow and pressure are Good (D-011) |
| Value 0 (#6) | Real value, keep it |
| Late rows from the outage (#10) | Accept past dates |
| Units the same in both formats (#11) | No conversion |

**Check:** no duplicates on the key today (#4), but the key is still enforced.

## 13. Folder layout

```
silver/
  historian_assembly_summary/
    _current.json                  points to the live run folder
    run=<run_id>/part.parquet
  mes_batches/
  mes_batches_history/             only if option B in section 7
  historian_test_signals/
  _processed_files/                history table (4.3)
  _quarantine/<table>/run=<run_id>/
  _runs/<run_id>.json
```

## 14. Build order (next steps)

1. ~~Vernika decides section 7 (as-of history) → `DECISIONS.md`~~ (done: **D-017**, Option B).
2. Column mapping and cleaning for `historian_assembly_summary`, with tests that use small sample rows
   (both header formats, every fix in 12.1).
3. Quarantine with reasons.
4. Key + upsert into a new run folder, switch, history table.
5. Gate checks and run record.
6. Check against the expected counts (2,776 and 27).
7. Same for `mes_batches`, then `historian_test_signals`.
8. Test: a full rebuild gives the same table as the incremental runs (4.1).

## 15. Interview summary

"Silver turns raw bronze text into one clean, typed table per source table across all days: standard
names, UTC, one row per real thing. It reads only new or changed bronze files, tracked in a history
table, and upserts by a business key built from cleaned values, so re-runs and resends never create
duplicates. When two versions share a key, the source's own update time wins, not the delivery date,
because files arrive late. Bad rows go to quarantine with a reason. A new table is written to a new folder
and switched only after gate checks pass: unique keys, row counts that reconcile, and a quarantine rate
under the threshold. A crash leaves users on the last good table. Joins across systems are left to gold,
so a late source never blocks the others."
