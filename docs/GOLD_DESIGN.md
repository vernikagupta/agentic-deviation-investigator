# Gold layer design

Status: built (31 Dec 2026). Code: `src/pipeline/gold_tables.py` (rules, pure pandas),
`src/pipeline/build_gold.py` (S3 runner), `src/pipeline/local_silver.py` (Silver from local files, for tests).
Decision: D-018.

Layers: landing (exact copy) → bronze (Parquet + lineage) → silver (one clean table per source) →
**gold (business rules across sources, one table per question grain)**.

## 1. Promise

Gold gives the detection code and the agent tables they can use directly, with every cross-system business
rule applied once, in one place: batch matching, autoclave matching, netting ERP reversals, spec limits,
seal-kit age and recent alarms. Each Gold table has **one grain**, so no join can double a count.

## 2. How the tables were chosen

1. **List the consumers and their questions.** Detection: "is this cart drifting?", "is this needle
   under-filling?". Agent: "what happened to this assembly / batch / lot / cart, around this time?".
2. **Pick the grain for each question** (what one row is): assembly, batch, station-day, event.
3. **One Gold table per grain, not per source.** Mixing grains multiplies rows (fan-out): joining the 2
   filter lots of a batch onto assemblies would turn 2,776 assemblies into ~5,600 rows and double every count.
4. **Summarise lower-grain data into columns** (e.g. `leak_stability_alarms_14d`, `batch_filter_lots`)
   instead of joining their rows.

Why not one big table: different grains (assembly vs hourly room readings vs alarms), fan-out, and "as of":
one row can hold only one version of a deviation, so a past investigation would see the final root cause.
`gold_assemblies` **is** the "big table", at one grain.

## 3. The 4 tables

| Table | One row is | Key | Rows (full data) | Used by |
|---|---|---|---|---|
| `gold_assemblies` | one filter assembly | `assembly_id` (`<cart>_<start UTC>`) | 2,776 | cart detection, agent |
| `gold_batches` | one batch | `batch_id` | 1,373 | impact, lot clustering, agent |
| `gold_station_daily` | one station, one day, one metric (long format) | `date` + `station_type` + `station_id` + `metric` | 118,424 | detection on Tyvek robots, filler needles, stoppering stations, rooms |
| `gold_events` | one event on a timeline | `event_id` | 1,562 | agent's "what happened around X" tool |

### 3.1 `gold_assemblies` columns
- Identity: `assembly_id`, `equipment_id`, `line`, `cycle_start_utc`, `cycle_end_utc`
- Tests: Pre-IT and PUPSIT flow, wetting, attempts; `preit_in_spec`, `pupsit_in_spec`,
  `preit_wetting_ok`, `pupsit_wetting_ok`
- Batch: `batch_id`, `batch_match_method`, `batch_status`, `product`, `shift_crew`,
  `assembly_seq_on_cart_in_batch`, `is_replacement`
- Autoclave: `autoclave_cycle_id`, `autoclave_match_method`, `autoclave_id`, `autoclave_max_temp_c`,
  `autoclave_hold_min`, `autoclave_in_spec`
- Post-use: `post_use_diff_flow_ml_min`, `post_use_attempts`, `post_use_test_end_utc`, `post_use_in_spec`
- Lots: `batch_filter_lots` (the batch's lots; ERP does not say which cart got which), `batch_filters_lot_unknown`
- Cart age: `last_seal_kit_utc`, `days_since_seal_kit`, `assemblies_since_seal_kit`
- Recent alarms: `cart_alarms_7d`, `cart_alarms_14d`, `leak_stability_alarms_7d`, `leak_stability_alarms_14d`

### 3.2 `gold_batches` columns
MES fields; `n_assemblies`, `n_replacement_assemblies`, `any_pupsit_out_of_spec`, `any_autoclave_out_of_spec`,
`max_post_use_flow_ml_min`, `post_use_failed`, `filter_lots`, `n_filters_lot_unknown`,
`min_lot_bubble_point_bar` (from QC), `deviation_ids` (from QMS), `product_at_risk`.

### 3.3 `gold_station_daily` metrics
- Tyvek robot: `alarms_TRR-101/102/103`, `mean_cleared_after_min`
- Filler needle (`FILLER-B-N7`): `mean_fill_dev_pct`, `n_fill_out_of_tolerance`, `n_fill_weight_missing`, `n_fill_checks`
- Stoppering station (`VAC-A-ST-1`): `mean_vacuum_mbar_abs`, `max_vacuum_mbar_abs`, `n_vacuum_over_limit`, `n_plunger_depth_out`
- Room (`ROOM-LINE-A`): `mean_temperature_c`, `max_temperature_c`, `mean_rel_humidity_pct`, `hours_recorded`

Long format because the 4 station types have different metrics; a wide table would be mostly empty.

### 3.4 `gold_events` types
`cart_alarm` (845), `work_order_created` (267), `work_order_completed` (266), `deviation_opened` (49),
`deviation_closed` (47), `pupsit_out_of_spec` (47), `autoclave_out_of_spec` (26), `batch_cancelled` (13),
`post_use_out_of_spec` (2). Each has `event_time_utc` and `available_from`.

## 4. Business rules (checked on the full data)

| Rule | How | Check |
|---|---|---|
| **Assembly → batch** (D-012) | Same line. 1) start inside batch window (2,333); 2) only end inside (204); 3) in a changeover gap ≤ 24 h → next batch (231); 4) after a shutdown gap > 24 h → next batch, labelled `next_after_shutdown` (8: first batches after year-end and planned shutdowns) | **Assemblies per batch = net ERP filters for 1,373 / 1,373 batches** (independent source) |
| **Replacement assembly** | 2nd or later assembly of the same cart in the same batch | 30 replacements |
| **Assembly → autoclave cycle** | Cycle inside the assembly window, right autoclave (AC-01 = Line A, AC-02 = B and C). Same line first (2,416); blank line (346); exclude cycles used by the other line (4); otherwise `ambiguous` (10) with no cycle. Never guessed | 1,375 cycles used by 2 assemblies, 16 by 1 |
| **Post-use → assembly** | Batch on the same line with `batch_start ≤ test end ≤ batch_end + 30 min` (the test ends before MES closes the batch); goes to the **last** assembly of that cart in that batch (the one used for filling) | 2,720 / 2,720 attached |
| **ERP lots** | Net 261 − 262 per batch and lot; lots with net > 0 were used; blank lots counted as unknown | 240 batches have no known lot |
| **Spec limits** | From `data/reference/spec_limits.yaml`; autoclave hold ≥ 30 min (DOMAIN_NOTES). A missing value gives a missing flag, never "in spec" | PUPSIT out of spec 47; post-use 2; autoclave 29 assemblies |
| **Seal-kit age** | Last completed CMMS work order on that cart mentioning "seal kit" before the assembly. Before the first one in the data: missing, not 0 | 14 seal kits (12 annual PM + B2 Nov 2025 + A2 Sep 2026) |
| **Product at risk** | COMPLETED batch with a failed post-use test or a deviation. Cancelled batches made no product (D-012) | 12 batches |

## 5. "As of"

Gold is built from the **current** Silver tables, so its values are the latest known. An investigation
"as of T" must:
- use `gold_events` with `available_from <= T` (e.g. a deviation's `deviation_opened` version with the first
  assessment is visible, its `deviation_closed` root cause is not), and
- use the Silver `_history` tables for record states (D-017).

`available_from` is never earlier than the event itself. **Known limitation:** for MES, CMMS and QMS,
Silver sets `available_from` from Bronze `ingested_at` (processing time). A Bronze rebuild would make every
record look newly arrived. Fix before the agent uses "as of": use the landing arrival time.

## 6. What can go wrong, and the action

| What goes wrong | Detect | Action |
|---|---|---|
| A Silver table missing or empty | read returns empty | **stop the run** (Gold would be silently incomplete); old Gold stays |
| A join doubles rows | `gold_assemblies` rows ≠ Silver assemblies; `gold_batches` ≠ MES batches | gate fails → no switch |
| Duplicate keys | gate per table | gate fails → no switch |
| Crash halfway | – | pointers switch only after all 4 tables are written; users keep the last good Gold |
| Two runs at once | lock `gold/_locks/gold.lock.json` (create-only-if-missing) | second run skipped and logged; a lock older than 2 h (a dead run) is taken over and logged as ERROR |
| Assembly cannot be matched safely | method column | labelled `ambiguous` / `unmatched`, never guessed |

## 7. Re-runs

Gold is a **full rebuild** every run (largest table ~118k rows, seconds to build). Same Silver in → same Gold
out, so re-runs are safe without a history table of processed files. If the data grows, switch to rebuilding
only the affected days.

## 8. Folder layout

```
gold/
  gold_assemblies/_current.json, run=<id>/part.parquet
  gold_batches/...
  gold_station_daily/...
  gold_events/...
  _runs/<run_id>.json
  _locks/gold.lock.json        (only while a run is in progress)
```

## 9. Interview summary

"Gold has one table per question grain: assemblies, batches, station-days and an event timeline. I picked
the grain from what detection and the agent ask, and I summarise lower-grain data into columns instead of
joining rows, so counts never double. The cross-system rules live only here: assemblies are matched to
batches by line and time, and I validated that against ERP's filter count for every batch; autoclave cycles
are matched by time, and ambiguous ones are labelled rather than guessed. Gold is a full rebuild, published
by switching pointers only after every table passes its gates, and the event timeline carries
`available_from` so the agent can investigate as of a past time without seeing the future."
