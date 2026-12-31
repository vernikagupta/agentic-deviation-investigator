# Data Findings

What the data walkthrough found, per file. Each finding becomes a silver-layer rule or test later.
Counts are over all drops (1 Oct 2024 – 30 Sep 2026). Notebook links show the evidence.

---

## historian/assembly_summary.csv
Notebook: `notebooks/01_assembly_summary.ipynb`

**One row:** one filter assembly's integrity tests (Pre-IT and PUPSIT). No batch ID.
**Rows:** 2834 in files → **2776 real assemblies** (after removing 27 junk rows and 31 duplicate copies).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | Two header formats; schema change on 1 Oct 2025 | 1403 old, 1431 new | map old and new column names to one name each |
| 2 | README misses two renames: `Attempts` → `PreIT_Attempts`, `PUPSIT_Flow` → `PUPSIT_DiffFlow_mL_min` | – | include in the column mapping |
| 3 | Old `Wetting_Time` and `Attempts` mean Pre-IT only (name does not say so) | – | rename to `preit_*` |
| 4 | Old cycle time is one string `"start - end"`; new has two columns | 1403 | split, convert to UTC datetime |
| 5 | Old wetting time is text with unit (`"85 s"`); new is a number | 1403 | strip unit, convert to number |
| 6 | Missing written as `-` (old); `isna()` does not count it | 45 in `PreIT_Flow` | read `-` as NaN (`na_values=["-"]`) |
| 7 | Pre-IT flow `-` but attempts ≥ 1: test ran, value not recorded | 28 | keep row, flow = NaN, flag "not recorded" |
| 8 | Junk rows: attempts 0, exactly 12 min long, all results `-` / blank (real rows 4.9–6.7 h) | 27 (17 old, 10 new) | quarantine, reason "empty assembly row" |
| 9 | Cart name written 4 ways (`A1`, `FITC_A1`, `FITC-A1`, `Cart A1`) in both `Cart` and `Equipment` | all | map to one `equipment_id` via `reference/equipment_master.csv` |
| 10 | Duplicates: same assembly resent in next day's drop; only 13 exact copies, 18 differ in cart form | 31 copies (~1.1%) | dedupe on start time + normalised cart, **after** rule 9 |
| 11 | Late rows: arrive 1–3 days after the test ended | 48 of 2776 (~1.7%) | incremental load must accept past dates |
| 12 | Line A outage 28–30 Jul 2025, backfilled in 1 Aug drop | 3 drops | covered by rule 11; compare lines to detect outages |
| 13 | Flow `0` (README: aborted test) does not appear in this file | 0 | none (aborts are visible in `test_signals.csv`) |

---

## historian/test_signals.csv
Notebook: `notebooks/test_signal.ipynb` (done)

**One row:** one sensor reading: timestamp, tag (cart + signal), value, quality. Long format, stored on change.
**Rows:** 2,125,464 from 719 drops.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | File missing in 12 drops: 27–31 Dec 2024, 26–31 Dec 2025 (Christmas shutdowns), 2026-10-01 (after data end). Some of these drops have no `historian` folder at all | 12 drops | loader must skip missing folders/files without crashing |
| 2 | No missing values in any column | 0 | – |
| 3 | 36 distinct tags = 6 carts × 3 signals × 2 formats (old `FITC_A1.DiffFlow`, new `PLT1.LA.FITC1.FLOW_MLMIN`) | all | split tag into cart + signal; map both formats to one name |
| 4 | No duplicates on the key (timestamp + tag) | 0 | still enforce the key in silver (unlike assembly summary) |
| 5 | Quality `Questionable` on 4,041 rows (0.19%). Even spread: same rate on flow, pressure and step (~0.19–0.20%), on all 6 carts (624–721 each), and on all steps → looks like random sensor/communication noise, not an equipment problem. The data does not say why a reading is Questionable (in a real plant: ask the automation team) | 4,041 | keep the rows and carry the quality flag through; never delete them silently |
| 5a | 27 Questionable readings are on step **1300 (test complete)**. For all 27, the flow (result) and pressure (~2500 mbar) at the same second are `Good` → the result looks trustworthy, only the completion marker is in doubt | 27 tests | keep the result and flag it "step marker questionable" (decision D-011) |
| 6 | Value `0.0` on 115,592 rows: step 0 (idle) 26,244, flow 52,368, pressure 36,980. Flow is 0 only in idle/init (0, 100), release/cleanup (1400, 1500) and abort (9999); pressure is 0 only in idle/init/start of pressurizing (0, 100, 200) and cleanup (1500). **Never 0 during stabilize → measure → complete (500–1300).** Physical reason: no test pressure → no gas flows through the filter, so flow 0 is a real reading, not missing | 115,592 | keep as real values; flag flow 0 or pressure 0 during steps 500–1300 as an anomaly (none today) |
| 7 | Mapping: all 36 tags map to one cart ID (`equipment_master.csv`) and one signal name (flow, pressure, step); 0 unmapped | 0 unmapped | map via equipment master; quarantine unknown prefixes ("unknown tag prefix") |
| 8 | Completed tests (step 1300) per cart: 1,404–1,462, within ~4% → carts used evenly. Row counts are not a fair usage measure (stored on change) | 8,628 tests | – |
| 9 | Test pressure is 2500 mbar for all tests; pressure ~2500 (2490–2510) during steps 500–1400. Aborts (9999) stop at ~1025 mbar | – | result valid only if pressure ~2500 during measuring (1200–1300) |
| 10 | Late rows: 2,459 rows arrive 2–4 days after the reading, **all in the 2025-08-01 drop, all line A** (A1 1,235, A2 1,224). This is the Line A outage 28–30 Jul 2025, backfilled; same event as assembly_summary #12. All other rows arrive the same day (lag 0). No negative lags | 2,459 | do not assume drop date = data date; incremental load must accept and insert rows for past dates |
| 11 | Units are the same in old and new format: flow 0–~20 mL/min, pressure 0–~2514 mbar, step 0–9999 in both. Flow median slightly higher in new format (~4.0 vs ~3.7): too small for a unit change, possibly slow drift over time (for anomaly detection later) | – | mapping both formats to one signal is safe; no unit conversion needed |

---

## mes/batches.csv
Notebook: `notebooks/03_mes_batches.ipynb` (done)

**One row:** one version of one batch record. Each batch is sent twice: `IN_PROGRESS` at start (no end, no
counts), then a final record (`COMPLETED` / `CANCELLED`) at the end. The latest version (`record_updated_at`) is
the true one.
**Rows:** 2,749 from 717 drops → **1,376 distinct batch IDs** (1,373 real batches + 3 test/placeholder).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | File missing in 14 drops: the same 12 as signals (Christmas shutdowns, 2026-10-01) plus 2025-02-06 and 2025-04-20 | 14 drops | loader skips missing files (see #11 for the 2 extra dates) |
| 2 | Each real batch has exactly 2 records (`IN_PROGRESS` + final) | 1,373 batches | keep the latest record per batch by `record_updated_at` |
| 3 | 3 single-record batches are not real: `B000000`, `B000001` (status `TEST`) and `NA-PENDING` (no status). All line B, start at exactly 08:00:00, no end | 3 | quarantine ("test batch" / "pending ID"); exclude from matching |
| 4 | Status of final records: `COMPLETED` 1,360, `CANCELLED` 13 | 1,373 | – |
| 5 | Duration of `COMPLETED` batches: 19 h to 1 d 18 h, median ~1 d 6 h | 1,360 | batch window = `batch_start` to `batch_end` of the final record |
| 6 | All 13 `CANCELLED` batches: 7 min to ~15 h long, 0 tubs, 0 good, 0 rejects. **Every comment says "Batch cancelled - filter integrity failure on replacement assembly".** Clustered: 6 in Jan 2026, 7 between 30 Mar and 3 Apr 2026 | 13 | **D-012:** include in assembly matching (they are the deviations to investigate); exclude from product impact |
| 7 | Counts per `COMPLETED` batch: tubs 1,723–3,184 (median ~2,400); good units 274,367–506,815 (median ~381,000); rejects 576–3,907 (median ~1,860, about 0.5% of good) | 1,360 | convert to numbers (text sums join strings); reference ranges for later anomaly checks |
| 8 | Counts are text after loading (`dtype=str`); summing text joins the strings ("2168"+"1779" = "21681779") with no error | – | convert count columns to numeric in silver |
| 9 | No overlapping batches: on every line each batch starts after the previous one ended | 0 overlaps | still check in silver (an overlap would let one assembly match two batches) |
| 10 | Gaps between batches on the same line: normal changeover 4–9 h (median ~7.3 h; 25% under 6 h, 75% under 9 h). 12 gaps > 24 h: year-end shutdown 145–176 h on all lines (ending 1 Jan 2025 and 1 Jan 2026), and 2 planned shutdowns per line of 50–78 h on different dates (one line at a time) | 1,370 gaps | an assembly in a normal changeover gap belongs to the **next** batch on that line; an assembly inside a shutdown gap is suspicious → flag |
| 11 | The 2 extra missing drops (2025-02-06, 2025-04-20): no batch started or ended on those days → nothing to send, not data loss | 2 drops | a missing file is not always missing data; check for expected events before raising an alert |
| 12 | No late records: every record arrives in the drop of the day it was written (`record_updated_at` date = drop date). Checked outside the notebook | 0 late | still accept past-dated records in silver (other files do arrive late) |

---

## historian/post_use_tests.csv
Notebook: none (checked with scripts outside a notebook, 31 Dec 2026)

**One row:** one post-use integrity test on one cart, after filtration. Limit ≤ 4.5 mL/min (DOMAIN_NOTES).
**Rows:** 2,720 from 687 drops = **2 per COMPLETED batch** (cart 1 and cart 2 of the line) × 1,360.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | File missing in 44 of 731 drops. 41: no batch ended that day. 3: the batch ended just after midnight and its tests ran before midnight, so they are in the previous day's file | 44 drops | a missing file is not missing data; no alert |
| 2 | CANCELLED batches have no post-use test (the filter was never used for filling) | 0 for 13 batches | – (Gold: no post-use row expected for a cancelled batch) |
| 3 | The test ends 5–30 min **before** the MES `batch_end` (median ~17 min). Every COMPLETED batch has its 2 tests in that window | 1,360 batches | – (Gold: match test to batch with a window that ends up to 30 min after the test, not "after batch_end") |
| 4 | Cart written 4 ways: `A1` 1,503, `FITC_A1` 676, `Cart A1` 276, `FITC-A1` 265 | 2,720 | map to `equipment_id` via equipment_master |
| 5 | One header format only (no 1 Oct 2025 change in this file) | – | schema check still on |
| 6 | No duplicates, exact or by cart + time | 0 | key `equipment_id` + `test_end_utc` still enforced |
| 7 | All times ISO UTC with `Z`; none unparseable; no local time zones | 0 issues | parse as UTC |
| 8 | Late rows: 1–4 days after the test | 69 | accept past-dated rows |
| 9 | Attempts: 1 → 2,681 (max flow 4.493); 2 → 37 (all passed, max 3.622); 3 → 2 (both failed) | 2,720 | convert to int |
| 10 | **2 failed post-use tests:** B2 on 9 Nov 2025, 4.612 mL/min; A2 on 20 Jan 2026, 4.547 mL/min. Both after 3 attempts, both on COMPLETED batches → product filled through a filter that failed afterwards | 2 | keep; pass/fail is decided in Gold (limit in config). Later: check QMS has a deviation for each |
| 11 | Flow always present and numeric: 1.921–4.612 mL/min, median 3.124 | 2,720 | convert to float |

---

## qc/incoming_inspection.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one incoming filter lot. QC reviews the supplier's certificate (CoA), inspects the boxes
visually and releases the lot. QC does **not** run its own integrity test, so a lot can pass QC and still be
bad; the first plant test of each filter is the Pre-IT on the cart.
**Rows:** 121 lots in 114 drops (1 lot per file, 2 lots in 7 files). Only material `FLT-CAP-0.2PES`
(0.2 µm PES filter capsule). 2 vendors: `V-FLT-01` 60 lots, `V-FLT-02` 61 lots.

**Bubble point (`coa_bubble_point_bar`):** the supplier's test before shipping. The membrane is wetted, then
gas pressure is raised until gas pushes the liquid out of the largest pores and bubbles come through. That
pressure is the bubble point. Bigger pores give way at lower pressure, so **higher = tighter filter**.
Limit: **≥ 3.2 bar** (`spec_limits.yaml`, `filter_bubble_point_min_bar`). It checks the same thing as
the cart's diffusion tests (membrane intact), but once per lot, at the supplier.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | File only on days a lot was inspected: every ~6 days on average (1–19 days apart) | 114 drops | missing file = no lot arrived; no alert |
| 2 | Inspected the day after receipt (96 lots) or the same day (25) | 121 | keep `received_date` and `drop_date` separately |
| 3 | One header format; no blank cells, no `-` | 121 | schema check still on |
| 4 | No duplicates: `inspection_id` and `vendor_lot` are both unique | 0 | key `vendor_lot` (the ID other systems use); also check `inspection_id` unique |
| 5 | `inspection_id` QCI-3003 to QCI-3123, no gaps, but **not in date order** (29 out of order) | 29 | never use the ID to sort by time; use `received_date` |
| 6 | Lot number format changes: `VL1-1025` (received Oct 2024 – Jan 2026, 61 lots) and `VL1-1020Y2` with a `Y2` suffix (Sep 2025 – Sep 2026, 60 lots). No lot number repeats | 121 | keep as text, don't parse; don't strip `Y2` |
| 7 | The digit after `VL` matches the vendor: `VL1-` = V-FLT-01, `VL2-` = V-FLT-02, always | 121 | check it in silver; a mismatch → quarantine "lot/vendor mismatch" |
| 8 | Bubble point 3.32–3.79 bar (median 3.59); all ≥ 3.2. Same spread for both vendors. Lowest: VL2-0704 (3.32), VL1-0926 (3.38) | 121 | convert to float; |

---

## erp/material_movements.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one material posting to a batch. `261` = issue to the batch, `262` = reversal of a wrong issue.
**Rows:** 5,622 in 698 drops. Filters 2,876 (2,826 issues + 50 reversals), syringes 1,373, stoppers 1,373.
**Why it matters:** the only link from a batch to its filter lot (genealogy, GMP traceability).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | One header format; no duplicate rows; `document_no` unique | 5,622 | key `document_no` |
| 2 | Every `batch_id` is in MES, and every real MES batch is in ERP. 1 `process_order` per batch and 1 batch per `process_order` | 1,373 batches | keep both IDs as text |
| 3 | Syringe quantity = MES `tubs_processed` (1,373/1,373); stoppers = tubs × 160 (1,373/1,373) | 2,746 | convert quantity to int |
| 4 | Quantity 0 for syringes and stoppers on the 13 CANCELLED batches | 26 | keep (real: nothing filled) |
| 5 | Filter quantity: `261` always 1, `262` always −1. Reversals exist only for filters | 2,876 | check; any other value → quarantine "unexpected quantity" |
| 6 | **Vendor lot blank on 1,212 of 2,826 filter issues (43%)**, the same for both vendors. Never blank on reversals | 1,212 | keep the row; lot = missing; add `vendor_lot_known` = False. Do not quarantine (it is real, the lot is unknown) |
| 7 | **50 reversals = wrong-lot postings.** Each `262` has a matching earlier `261` (same batch + lot), 1–2 days before, and a re-post with a different lot after | 50 | keep all postings in Silver; netting (261 minus 262) is done in Gold |
| 8 | **60 postings use a lot before QC received it (24–653 days)**. All 60 are wrong-lot postings that were reversed (#7). After netting, none remain | 60 | – (explains the QC finding) |
| 9 | Filters per batch after netting: 2 for 1,350 batches; 3–4 for 10 COMPLETED and all 13 CANCELLED batches (replacement assemblies) | 1,373 | – (Gold: more than 2 filters = a replacement assembly) |
| 10 | **No cart column**: the 2 filter rows of a batch don't say which cart each went to | – | Gold can link lot → batch, not lot → assembly |
| 11 | Lot prefix matches vendor always (`VL1-` = V-FLT-01, `VL2-` = V-FLT-02); 1 vendor name per vendor code | 1,664 lots given | check; mismatch → quarantine "lot/vendor mismatch" |
| 12 | `posting_date` is a **local (IST) date with no time**. It falls 1 day before to 2 days after the batch end (IST), because materials are issued around the batch, not at an exact moment | 5,622 | keep as a date column `posting_date_local`; never convert to UTC (there is no time); never match on it: join to MES by `batch_id` |
| 13 | `step_text` has 2 forms: "Aseptic Filling - Main Isolator" (4,526) and "Main Isolator & Filler - Line X" (1,096). Each batch uses one form | 5,622 | keep as text; not used for matching |
| 14 | Drop date = posting date or 1 day before it (IST date runs ahead of the UTC drop day) | 5,622 | – |

**The 2 important findings:**
1. **The "used before received" mystery is solved.** All 60 of those postings (30 issues + 30 reversals) are wrong-lot postings that were reversed later. ERP sometimes posts a wrong lot, reverses it 1–2 days later, then posts the correct one. All 50 reversals follow that pattern. Once reversals are subtracted, no impossible lots remain.
2. **ERP doesn't say which cart got which filter.** A batch has 2 filter rows (cart 1 and cart 2), but no cart column. So Gold can link a lot to a batch, but not to a specific assembly. And 43% of filter issues have a blank lot, so for many batches the lot is unknown — the agent must say **"lot unknown"**, never guess.

---

## autoclave/cycles.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one steam sterilisation cycle. Normally the 2 filter assemblies of a line together (`x2`);
a replacement assembly alone (`x1`). Spec: 121–124 °C, hold ≥ 30 min (`spec_limits.yaml`, DOMAIN_NOTES).
**Rows:** 1,403 cycles in 686 drops. `AC-01` 461 cycles (Line A only), `AC-02` 942 (Lines B and C).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | One header format; no duplicates; `cycle_id` unique | 1,403 | key `cycle_id` |
| 2 | Times ISO UTC with `Z`, all parse | 1,403 | parse as UTC |
| 3 | Cycle length 3.6–4.4 h (median 3.9 h), matching DOMAIN_NOTES (3.5–4 h) | 1,403 | – |
| 4 | Late rows: 231 arrive the next day | 231 | accept past dates |
| 5 | `cycle_result` always `COMPLETE`, even for cycles out of spec (#7, #8) | 1,403 | keep, but never use it as pass/fail; Gold checks temperature and hold against the limits |
| 6 | Hold time 30.0–49.6 min; none below 30 | 1,403 | convert to float |
| 7 | **AC-02 overheating, 30 Mar – 2 Apr 2026: 20 cycles at 127.1–129.4 °C with hold 40.5–49.6 min (Lines B and C).** Same week as 7 of the 13 cancelled batches (MES #6). Pre-IT normal / PUPSIT high points to the autoclave (DOMAIN_NOTES) | 20 | keep; likely investigation scenario. Out-of-spec flag in Gold (limits in config) |
| 8 | 6 cycles slightly below 121 °C (120.73–120.99): Nov 2024, Feb 2025, Mar 2025, Jan 2026, Mar 2026, Jun 2026 | 6 | keep; out-of-spec flag in Gold |
| 9 | `load_description` blank in 290 cycles (21%), all months, both autoclaves (AC-01 112, AC-02 178) | 290 | line = missing; for AC-01 set line A (it only serves Line A); for AC-02 leave missing, Gold matches by time |
| 10 | `load_description` values: "Line X filter assemblies x2" or "x1" (x1: A 4, B 7, C 12 = replacement assemblies) | 1,113 | parse into `line` and `assemblies_in_load` (2 or 1) |
| 11 | `cycle_id` numbers: AC-01 00001–00461; AC-02 00462–01403, with Line B and Line C in separate number blocks | 1,403 | do not use the number to infer the line (not documented) |

**What happened (AC-02 overheating, 30 Mar – 2 Apr 2026):**
- **Machine:** autoclave **AC-02** (serves both **Line B** and **Line C**; Line A uses AC-01, which was normal).
- **What went wrong:** **20 cycles** ran too hot (**127–129 °C**, limit 121–124 °C) for too long (**40–50 min**, normal ~31 min) — yet every one still recorded `cycle_result = COMPLETE`.
- **Effect:** Pre-IT (OK) → autoclave (overheated) → PUPSIT (fails). That week, **7 batches were cancelled** for filter integrity failures. The root cause is the machine (AC-02), not a cart or filter lot.

---

## historian/cart_alarms.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one alarm raised by a FIT cart's control system during a test.
**Rows:** 845 in 499 drops (file only on days with an alarm).
**Codes:** A-101 "Low supply air pressure (transient)" 584 · A-990 "Test aborted - supply pressure unstable" 120 ·
A-210 "Pressure decay high during stabilization" 109 · A-205 "Pressure stability warning" 32.
Supply alarms (A-101, A-990) point to the plant air supply; decay/stability alarms (A-210, A-205) point to that
cart's seals, connections or wetting.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | One header format; no blanks; no duplicates (exact, or by cart + time) | 845 | key `equipment_id` + `alarm_time_utc` + `alarm_code` |
| 2 | Cart written 4 ways (`B1`, `FITC_B1`, `FITC-B1`, `Cart B1`) | 845 | map to `equipment_id` via equipment_master |
| 3 | Times ISO UTC with `Z`; none late (all in the drop of their day) | 845 | parse as UTC; still accept past dates |
| 4 | Each code always has the same text (4 codes, 4 texts) | 845 | keep both; unknown code later → keep row + WARNING |
| 5 | A-101 and A-990 spread evenly over all 6 carts (87–106 and 13–27 per cart); never on ≥ 3 carts in the same hour | 704 | – (background noise; a multi-cart burst later = plant air problem) |
| 6 | A-210 on all carts (14–24 each) and all months; no cart stands out | 109 | – |
| 7 | **A-205 only on 2 carts, in bursts: B2 23 Oct – 13 Nov 2025 (13); A2 5–26 Sep 2026 (19)** | 32 | keep |
| 8 | **B2's A-205 burst starts ~2 weeks before B2's post-use failure on 9 Nov 2025 (4.612)** → an early warning sign | 13 | – (detection scenario) |
| 9 | A2's A-205 burst is at the end of the data, with no failure yet → an emerging problem | 19 | – (early detection scenario) |
| 10 | A2's post-use failure on 20 Jan 2026 had no A-205 warnings before it → a different cause | – | – (check CMMS/QMS later) |

---

## cmms/work_orders.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one version of one maintenance work order (`WAPPR` at creation, then `COMP` at completion with notes).
**Rows:** 533 rows = 267 work orders (current + `_history` tables required per **D-017**).

### The 3 stories confirmed by CMMS

| Problem found earlier | What CMMS shows | Root cause |
|---|---|---|
| B2 warnings from 23 Oct, post-use failure on 9 Nov 2025 | 26 Oct: *"Operator reports higher flow values. Visual check OK, no action."* → 15 Nov: *"Leak at inlet manifold. Inlet seal flattened. Replaced seal kit, leak test passed."* | Worn inlet seal on cart B2 (early warning reported and missed — Problem 1) |
| AC-02 overheating, 30 Mar – 2 Apr 2026 | 1 Apr: routine maintenance, *"no abnormality"*. → 4 Apr: *"Chamber temp overshooting. Replaced temperature probe, retuned controller."* | Faulty temperature probe in AC-02 |
| A2 warnings in Sep 2026 | 28 Sep: *"Leak found inlet side, seal worn. Replaced seal kit."* | Worn seal on cart A2 (fixed at the end of the data) |

### Key data findings
**Work types:** `PM` 275 (preventive, e.g., "Annual seal kit"), `PMCAL` 140 (calibration), `CM` 98 (corrective), `SA` 20 (unclear).
**Rows:** 533 in 358 drops = **267 work orders** (266 with both rows, 1 still open: `703739`, `WAPPR` on `2026-09-30`).
Locations: carts, Tyvek robots (TRR), stoppering (VAC), fillers, autoclaves (AC01, AC02).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | 2 header formats: `failurecode` column added from 2026-02-19 | 533 | missing column = missing; blank `failurecode` before Feb 2026 = "not recorded", never "no failure" |
| 2 | Each WO has `WAPPR` then `COMP` | 266 WOs | current table (latest by `statusdate`/status) + `_history` (D-017), `available_from` = arrival |
| 3 | **Times are IST (UTC+5:30)** | 533 | convert to UTC |
| 4 | 2 date formats: `YYYY-MM-DD HH:MM:SS` (ISO) and `DD/MM/YYYY HH:MM AM/PM` (day first, e.g. 22/10/2024) | ~29% non-ISO | parse both; day first |
| 5 | 9 `statusdate` values truncated to `MM:SS.0` (all on COMP rows) | 9 | set to missing + flag; use `actfinish` for those |
| 6 | Legacy cart locations `PLT1-LX-FITC-0n` until 2025-07-27, then `PLT1-LX-FITCn`. Only these 6 are missing from equipment_master | ~90 | map `FITC-0n` → `FITCn`, then to `equipment_id` via `cmms_location`; unknown → quarantine |
| 7 | `longdescription` is HTML, terse, with abbreviations (LT = leak test, rplcd = replaced, chk = check) | 266 | keep raw + add `notes_text` with HTML stripped; don't expand abbreviations in Silver |
| 8 | `SA` work type: 20 rows, unrelated descriptions; meaning unknown | 20 | keep as is |
| 9 | **B2:** 26 Oct 2025 CM "readings high?" → "visual chk ok, no action"; 15 Nov 2025 CM "PUPSIT fail - leak chk" → "Inlet seal flattened. Rplcd seal kit" | 2 WOs | – (root cause of B2 failure; early warning missed) |
| 10 | **AC-02:** 1 Apr 2026 PM "no abn"; 4 Apr 2026 CM "temp overshoot alarms" → "Rplcd temp probe, retuned ctrl" | 2 WOs | – (root cause of the autoclave overheating) |
| 11 | **A2:** 28 Sep 2026 CM "IT fail FITC" → "seal worn, rplcd seal kit" (`LEAK`) | 1 WO | – (root cause of the A2 warnings) |

## qms/deviations.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one version of a deviation. `Open` arrives 1–5 days after opening (with an initial assessment),
then `Closed` (with the confirmed root cause). Current + `_history` tables (D-017).
**Rows:** 96 in 55 drops = **49 deviations** (47 Open → Closed, 2 still Open on 24 and 26 Sep 2026).
All are "Filter integrity test failure – PUPSIT failed all attempts".

### The initial assessment is wrong every time (problem 2 of the problem statement)

| Confirmed root cause (Closed) | Deviations | Lines | Opened | Initial assessment |
|---|---|---|---|---|
| Autoclave temperature overshoot damaged membranes (probe replaced) | 26 | B 14, C 12 | 31 Mar – 3 Apr 2026 | "PUPSIT failure after sterilization; investigation pending" |
| Filter capsule lot defect confirmed by supplier | 20 | A 7, C 13 | 16 – 28 Jan 2026 | "Possible cart leak or assembly error" ✗ |
| Gas leak at cart inlet manifold, worn inlet seal (cart B2) | 1 | B | 13 Nov 2025 | "Suspect filter capsule lot quality" ✗ |
| Still open (24, 26 Sep 2026) | 2 | – | Sep 2026 | "Suspect filter capsule lot quality" (CMMS 28 Sep: A2 seal worn) ✗ |

The Jan 2026 bad lot also explains cart A2's post-use failure on 20 Jan 2026 (post_use_tests #10).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | One header format; no duplicates; every Open row has a later Closed row except 2 | 96 | key `deviation_id`; Closed > Open, then latest `record_updated_at` |
| 2 | Open rows arrive 1–5 days after `opened_at` | 49 | `available_from` = arrival time; "as of" queries use `_history` |
| 3 | All times ISO UTC; `closed_at` never before `opened_at` | 96 | parse as UTC; close before open → quarantine |
| 4 | `equipment` blank in 26 rows (13 deviations); cart written 4 ways otherwise | 96 | blank = missing; map via equipment_master |
| 5 | `batch_id` blank in 18 rows (9 deviations); all given batch IDs exist in MES | 96 | blank = missing |
| 6 | Deviation ID year always matches `opened_at` year | 96 | – |
| 7 | `category` and `short_description` are the same for every row | 96 | keep |

## line/tyvek_removal_alarms.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one alarm from the Tyvek removal robot (removes lid and liner from each tub).
**Rows:** 13,419 in 719 drops. `TRR-101 LID_NOT_REMOVED` 6,436 · `TRR-102 LINER_TEAR` 3,975 · `TRR-103 CUP_VACUUM_LOW` 3,008.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | Code and text in one field ("TRR-101 LID_NOT_REMOVED") | 13,419 | split into `alarm_code` + `alarm_text` |
| 2 | Line written "A" (MES uses "LINE-A"); robot always matches the line (TRR-A on A) | 13,419 | `line` = "LINE-A"; mismatch → quarantine |
| 3 | No duplicates; 2 pairs share robot + second but are different tubs | 4 | key `robot_id` + `alarm_time_utc` + `tub_id` + `alarm_code` |
| 4 | Times ISO UTC; none late | 13,419 | parse as UTC |
| 5 | `cleared_after_min` 1.0–10.0 (median 2.6) | 13,419 | float |
| 6 | Every `batch_id` exists in MES; `tub_id` contains its batch number | 13,419 | keep as text |
| 7 | **TRR-A spike, 21 Apr – 4 May 2025: ~200 `CUP_VACUUM_LOW` a week (normally 5–20); April total 641 vs ~180** | ~400 | – (station problem; CMMS 3 May 2025 CM "lid removal alarms freq") |

## line/filling_checks.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** one fill weight on one needle, every 30 min (10 needles per filler).
**Rows:** 629,950 in 719 drops. Target 1,020 mg (1.0 mL products) or 510 mg (PRD-412, 0.5 mL). Tolerance ±2%.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | Line written "A"; filler always matches the line | 629,950 | `line` = "LINE-A"; mismatch → quarantine |
| 2 | No duplicates by filler + time + needle | 0 | key `filler_id` + `check_time_utc` + `needle` |
| 3 | `fill_weight_mg` blank in 3,201 rows (0.5%) | 3,201 | keep the row, weight missing, `fill_weight_missing` = True |
| 4 | Target always matches the product (PRD-412 = 510 mg, all others 1,020 mg) | 629,950 | float; pass/fail ±2% in Gold |
| 5 | Weight within ±2% except 195 rows; deviation −3.7% to +2.2% | 195 | keep; out-of-tolerance flag in Gold |
| 6 | **FILLER-B needle 7 under-fills from 29 Oct to 10 Nov 2025 (daily mean drifting to −2.75%), 187 of the 195 out-of-tolerance rows** | 187 | – (station problem; CMMS 11 Nov 2025 CM "N7 low fill wt") |

## line/stoppering_checks.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** vacuum level and plunger depth at one stoppering station, every 30 min (2 stations per line).
**Rows:** 125,990 in 719 drops. Limits: vacuum ≤ 150 mbar abs; depth 7.5–8.5 mm.

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | Line written "A"; pump always matches the line; stations ST-1, ST-2 | 125,990 | `line` = "LINE-A"; mismatch → quarantine |
| 2 | No duplicates by pump + station + time | 0 | key `vacuum_pump` + `station` + `check_time_utc` |
| 3 | Vacuum 60–188 mbar (median 90); depth 6.99–8.80 mm (median 8.00); no blanks | 125,990 | float; limits checked in Gold |
| 4 | **VAC-A vacuum rises from ~90 to ~160 mbar, 15–27 Aug 2026; above 150 at both stations 21–27 Aug (278 rows, all of the vacuum readings above 150)** | 278 | – (station problem; CMMS 9 Aug PM "PM" with no finding, then 28 Aug "Vac pump service") |
| 5 | Plunger depth outside 7.5–8.5 mm in 58 rows: 53 on VAC-A during the episode (15–28 Aug 2026; weak vacuum seats stoppers wrongly), 5 single scattered readings | 58 | – |

## environment/room_conditions.csv
Notebook: none (checked with scripts, 31 Dec 2026)

**One row:** hourly room temperature and humidity for one line.
**Rows:** 52,016 in 731 drops (17,326–17,355 per line; 17,544 expected → 189–218 hours missing per line, ~1.2%).

| # | Finding | Rows | Silver rule |
|---|---|---|---|
| 1 | **Line C in °F, Lines A and B in °C** (always) | 17,326 | `temperature_c` = (F − 32) × 5/9; keep raw value + unit |
| 2 | No duplicates by line + hour; all times on the hour, UTC | 0 | key `line` + `timestamp_utc` |
| 3 | ~1.2% of hours missing per line (616 in total) | 616 | do not fill in Silver (a gap is information) |
| 4 | Median 21.0 °C on all lines; mild yearly cycle (~20.2 °C Jan, ~21.8 °C Jul) | 52,016 | – |
| 5 | Humidity 28.2–55.8% (median 42) | 52,016 | float, must be 0–100 |
| 6 | **Line A warm spell, 13–21 Jul 2026: up to 27.9 °C (192 hours above 24 °C)**, only Line A | 192 | – (likely the benign room temperature change, the red herring) |
