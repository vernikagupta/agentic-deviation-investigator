# Decisions Log

One entry per major decision: what we chose, what else we considered, why.

## D-001 Domain: sterile syringe fill line, filter integrity testing as the core
- **Chosen:** a fictional prefilled-syringe line with Tyvek removal, two filter integrity test carts per line,
  rotary filling and vacuum stoppering. Filter integrity is the main investigation area.
- **Considered:** automotive welding line (data already existed), filter integrity only.
- **Why:** filter integrity investigations need evidence from many systems (historian, MES, ERP, CMMS,
  autoclave, QMS), which is exactly what an agentic investigator is for. The other stations add cases where
  evidence is unrelated, so agents must tell related from unrelated.

## D-002 Synthetic data in two layers: truth, then messy export
- **Chosen:** simulate what physically happened first (`datagen/simulate.py`), then write what each source
  system would record, with its own flaws (`datagen/export.py`).
- **Considered:** writing messy CSVs directly.
- **Why:** every messy file can be checked against a known truth, and the answer key (`data/eval/`) is
  produced from the same run, so evaluation is exact.

## D-003 Planted scenarios overlap in time on purpose
- **Chosen:** e.g. cart seal wear (S1) overlaps a new filter lot (red herring) and a filler needle problem
  (S8); sensor drift (S5) overlaps the bad filter lot (S2) on line C.
- **Considered:** isolated, one-at-a-time scenarios.
- **Why:** real investigations are hard because several things change at once. Agents must rule causes out,
  not only find one that fits.

## D-004 Answer key isolated in `data/eval/`, enforced by a test
- **Chosen:** no scenario names or labels anywhere in `data/raw`; `tests/test_datagen.py` fails if they leak.
- **Why:** prevents accidentally training on, or prompting with, the answers.

## D-005 Acceptance tests prove each scenario is detectable from raw data
- **Chosen:** tests check, using raw files only, that each scenario leaves a statistically visible signal.
- **Why:** if a scenario is too weak to detect, the agents would be evaluated on an impossible task.

## D-006 Tech stack: AWS-native, production-style
- **Chosen:** Python 3.11; pandas + Parquet + DuckDB + Pandera for data; SciPy/statsmodels then
  scikit-learn for anomaly detection; **AWS Bedrock** (Claude models + embeddings) as the LLM; a plain
  Python agent loop first, then LangGraph; Pydantic for structured outputs; PostgreSQL + pgvector for app
  data, sessions and RAG; Redis for caching; FastAPI with streaming; Langfuse for tracing; pytest-based eval
  harness; Docker Compose locally; GitHub Actions CI; AWS (S3, ECS Fargate, RDS, ElastiCache, Secrets
  Manager, CloudWatch) provisioned with Terraform.
- **Considered:** direct Claude/OpenAI API (simpler setup), a separate vector database, Snowflake,
  LangSmith.
- **Why:** goal is maximum closeness to production. One cloud account for LLM, data and deployment;
  pgvector avoids an extra service at this scale; DuckDB is free and local; Langfuse is open source and
  self-hosted. Building the agent loop by hand first shows what LangGraph does underneath.

## D-007 Dataset v2: two years, delivered as daily drops
- **Chosen:** 730 days; each source system delivers a daily drop (`data/raw/drops/YYYY-MM-DD/<system>/`)
  with realistic behaviour: upserts (MES, CMMS, QMS), ERP reversals, late and resent historian rows, a
  3-day outage with backfill, a historian schema and tag-name change, and a CMMS column added mid-way.
- **Considered:** one static 120-day snapshot (v1).
- **Why:** v1 was too short for a 6-month training window and could not teach incremental loading,
  idempotency, schema evolution or point-in-time investigation, which are core production skills.

## D-008 Realistic statistics and text
- **Chosen:** log-normal flows with a right tail, slow cart aging reset by seal replacement, yearly room
  temperature cycle, crews and shifts, terse work order notes with abbreviations, incoming lot inspection,
  cart alarm log, and a recurrence of an earlier failure (S10 repeats S1 on another cart).
- **Why:** matches what real filter integrity data looks like (non-normal, drifting), and the recurrence
  lets the agent use memory of past closed investigations.

## D-009 Generated data is not committed
- **Chosen:** `data/raw/` and `data/eval/` are gitignored; anyone can regenerate them deterministically.
  Reference data, SOP docs and the data dictionary are committed.
- **Why:** about 200 MB of CSVs does not belong in git. In production the drops land in S3.

## D-010 Minimal CI before the first code PR, not in Phase 6
- **Chosen:** before Day 2 (landing + bronze), add a GitHub Actions workflow that runs `pytest` on every
  pull request, and branch protection on `main` so a PR cannot merge unless it passes. All changes reach
  `main` through a feature branch and a PR. Linting and the eval harness are added later. CD (automatic AWS
  deployment) stays in Phase 6.
- **Considered:** CI in Phase 6 with the rest of the deployment work (original plan).
- **Why:** the production standard "CI blocks merges on failure" cannot hold in Phases 2-5 without CI.
  Real teams add basic CI at the start; adding it late means months of code never checked automatically.
  CD waits because there is nothing to deploy until the API exists.

## D-011 Questionable "test complete" readings: keep the result and flag it
- **Chosen:** when the step-1300 ("test complete") reading of a test has quality `Questionable` but the
  flow and pressure at that moment are `Good`, the test result is kept and used, with a flag
  "step marker questionable" carried into silver and gold. More generally, Questionable rows are never
  deleted; the quality flag is carried through.
- **Considered:** A) use as normal and ignore the flag; C) quarantine the test until someone checks it.
- **Why:** 27 tests affected; for all of them the result (flow) and condition (pressure ~2500 mbar) are
  `Good`. Quarantining would block valid-looking results without a real reason; ignoring the flag would
  silently drop a data quality signal, which is not acceptable in GMP. The flag lets the agent and the
  reviewer see the doubt.

## D-012 Match assemblies to completed and cancelled batches; product impact only for completed
- **Chosen:** when matching filter assemblies to MES batches (gold), use batches with final status
  `COMPLETED` or `CANCELLED`. Exclude only test and placeholder records (`TEST` status, `B000000`,
  `B000001`, `NA-PENDING`). Carry the batch `status` onto the matched assembly. Product impact (units
  affected, release/reject) uses `COMPLETED` batches only.
- **Considered:** match only to batches where filling happened (`COMPLETED`).
- **Why:** all 13 cancelled batches have the comment "Batch cancelled - filter integrity failure on
  replacement assembly". These are exactly the deviations the agent must investigate; excluding them would
  cut the link between the failed assemblies and their batch. Cancelled batches have 0 tubs and 0 good
  units, so they have no product impact.

## D-013 Branch protection on `main` with an admin bypass for docs
- **Chosen:** a GitHub ruleset `protect-main` (Active, target: default branch) with: restrict deletions,
  block force pushes, require a pull request before merging (0 approvals), require the status check `test`
  (the CI job). "Require branches to be up to date" is off. Repository admin is on the bypass list
  ("always"), so docs (CLAUDE.md, LEARNING_QA.md, DATA_FINDINGS.md, DECISIONS.md, other .md) can still be
  pushed straight to `main`. Code always goes through a PR, and bypass is never used for code merges.
- **Considered:** no bypass (docs also through PRs); "Restrict updates" (blocks every change to `main`,
  so every merge would need a bypass, which also skips CI).
- **Why:** the production standard "CI blocks merges on failure" needs the status check to be enforced,
  not just reported. Solo project, so required approvals would block every merge (GitHub does not allow
  approving your own PR). The bypass keeps small doc updates fast. Limit: GitHub cannot tell a doc push
  from a code push, so "code via PR" relies on discipline for the admin.

## D-014 Landing never overwrites a delivered file; conflicts go to a separate folder for a person to decide
- **Chosen:** if a file arrives with the same path as a stored file but different content (different MD5),
  it is not uploaded over the original. It is stored under
  `landing/conflicts/<date>/<system>/<file>__<received UTC>__<md5 start>.csv`, logged with both checksums,
  and an alert is raised. A person checks with the source team: an approved correction is promoted as a newer
  delivery for that day (silver rebuilds it); a rejected file stays in `conflicts/` as evidence. The decision is
  recorded. Identical re-sends are still skipped.
- **Considered:** B) allow the overwrite and make bronze rebuild the day automatically; rely on S3 versioning.
- **Why:** landing is the record of what was received. Under GMP, received data must not change silently; an
  investigation could otherwise give a different answer next month without anyone knowing the input changed.
  S3 versioning keeps the old version but still changes the "current" file silently, and bronze (which skips
  days already built) would not notice. Trade-off accepted: a real correction waits until a person reviews it;
  conflicts should be rare. Full landing design: `docs/LANDING_DESIGN.md`.


## D-015 One manifest per source system per day (implemented)
- **Chosen:** move from one combined `manifest.json` per day to one manifest per system per day, e.g.
  `landing/drops/<date>/mes/manifest.json`. Landing checks completeness per system, and bronze processes each
  system as soon as its manifest lands (event trigger in production). **Status: implemented** in
  `datagen/export.py`, `tests/test_datagen.py`, `src/pipeline/upload_landing.py`, and
  `src/pipeline/build_bronze.py` (all 15 datagen tests pass).
- **Considered:** keep the combined daily manifest (today's simplification from the data generator).
- **Why:** each source system delivers on its own schedule. With a combined manifest, one late system (for
  example the historian outage on line A) holds the whole day for all 9 systems. Per-system manifests let the
  other systems flow on time and match how real deliveries work.
- **Consequence:** completeness moves downstream. Silver/gold tables that join systems (for example
  assemblies matched to MES batches) must check that every system they need is complete for that day, or build
  the day marked incomplete and update it when the late system arrives. This check is needed with either
  manifest design.

## D-016 Approved corrections become a new delivery version; bronze builds that version
- **Chosen:** when a person approves a conflict (D-014), the corrected file is added to landing as a new
  delivery version for that day, e.g. `landing/drops/2026-12-25/v2/autoclave/cycles.csv`, with its own
  `v2/manifest.json` (uploaded last) that lists **only the corrected files**. The original (v1) is never
  changed. Bronze treats the new version as new input and writes it to its own partition, e.g.
  `bronze/autoclave/cycles/drop_date=2026-12-25/version=2/part.parquet`; version 1 stays. Silver uses, for
  each file of a day, the highest version available. **Status: implemented** in
  `src/pipeline/resolve_conflict.py`, `src/pipeline/build_bronze.py`, `tests/test_resolve_conflict.py`,
  and `tests/test_build_bronze.py`.
- **Considered:** 2) bronze compares landing fingerprints (MD5 / S3 version ID) and rebuilds a day when they
  change; 3) a manual "rebuild this day" marker created when the correction is approved.
- **Why:** keeps landing and bronze append-only, consistent with D-014: nothing is overwritten and both
  versions stay traceable. Bronze needs no special rebuild logic, because a new version is simply a new file.
  Option 2 allows changes in landing and overwrites bronze history; option 3 depends on a person remembering
  the marker. A fingerprint check can still be added later as a safety net that alerts on unexpected changes.

## D-017 Silver keeps a current table and a `_history` table for changing records (Option B)
- **Chosen:** for tables whose records update over time (`mes_batches`, `cmms_work_orders`,
  `qms_deviations`), Silver writes **two** tables:
  - `silver/<table>`: one row per key, latest version (fast normal queries).
  - `silver/<table>_history`: every version with `available_from` = when that file landed (exact "as of T"
    queries: filter `available_from <= T`, then take the latest version per key).
  Immutable event/reading tables (e.g., `historian_test_signals`, line checks) keep only the current table.
- **Considered:** A) current table only (breaks the fixed "as of" GMP acceptance criterion by leaking future
  states into past investigations); C) history table only (easy to forget filtering to the latest version).
- **Why:** satisfies the fixed GMP "as of" requirement without slowing down or complicating normal queries.
  Full design: `docs/SILVER_DESIGN.md` section 7.

## D-018 Gold has one table per question grain (4 tables), built as a full rebuild
- **Chosen (31 Dec 2026, Vernika asked to build the 4 proposed tables):** `gold_assemblies` (one row per
  filter assembly, with summary columns from every other system), `gold_batches`, `gold_station_daily`
  (long format: station, day, metric) and `gold_events` (timeline with `available_from`). Rebuilt in full
  each run and published by switching `_current.json` only after all 4 tables pass their gates.
- **Considered:** one big table with everything joined (rejected: fan-out doubles counts, mixed grains, and
  one row cannot hold two versions of a deviation for "as of"); one Gold table per source (that is Silver).
- **Why:** each table matches one question, counts stay correct, and the cross-system rules (batch and
  autoclave matching, ERP netting, limits) live in one place. Batch matching validated against ERP filter
  counts for 1,373 / 1,373 batches. Full design: `docs/GOLD_DESIGN.md`.
