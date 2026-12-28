# Landing Layer Design

Written from our design review on 27 Dec 2026. Read it top to bottom: each part follows from the one before.
Code today: `src/pipeline/upload_landing.py`. Background and trade-offs: `ETL_NOTES.md` sections 4–5.

## 1. What landing promises

**Every file a source system delivers is stored exactly as received, and nothing in landing is ever changed
or deleted.**

Everything else in this page follows from that one sentence. Landing is our proof of what we received. If a
later layer has a bug, we rebuild it from landing. If an auditor asks "where did this number come from?", the
answer ends at a landing file. So landing **stores and labels**. It does not clean, judge or fix data. That is
the job of bronze and silver.

## 2. What can go wrong

An experienced data engineer lists the failures before writing code. We looked at two sides.

**From the source (what it delivers)**
1. Half file: the source's export stopped halfway.
2. Empty file: can be correct (nothing happened that day) or an error.
3. Different format than agreed: renamed or new columns, other delimiter or encoding.
4. Same file sent twice, identical content.
5. Same file name, **different content**: a correction, or an error.
6. Same content under a different file name.
7. File in the wrong folder or path.
8. Manifest missing, or wrong (lists a file that is not there, or wrong row counts).
9. A day arrives late.
10. Days arrive out of order (day 5 before day 4).
11. Nothing arrives at all for a day.
12. Rows inside a file belong to another date than the folder says.

**From the transfer and our own side**
13. Network error during upload.
14. Permission error (the source cannot write, or our pipeline role cannot).
15. Someone runs the pipeline twice, or again on another day.

## 3. Three kinds of action

Not every problem is equally serious. If everything is only logged, problems are missed. If everything
raises an alert, people stop reading alerts. So every case gets exactly one of three actions:

| Action | Meaning | Use when |
|---|---|---|
| **Log only** | Record it, carry on | Normal, but worth a record |
| **Log + alert** | Record it, tell a person, carry on | A person must check, but other data is not harmed |
| **Block + alert** | Hold the day, tell a person loudly | Carrying on would create wrong data downstream |

## 4. How each case is detected and handled

| # | Case | How we detect it | Action |
|---|---|---|---|
| 1 | Half file | Row count in the file ≠ row count in the manifest | **Block + alert** (day marked incomplete) |
| 2 | Empty file | 0 rows: compare with the manifest. Manifest says 0 → fine; says more → mismatch | Log only (if 0 expected) / **Block + alert** (if not) |
| 3 | Different format | Cheap check at landing: header line differs from the expected header | Store it, **log + alert**. Full column check happens in bronze, which quarantines the file |
| 4 | Identical re-send | Same path, same size, same MD5 | Log only (skip the upload) |
| 5 | Same name, different content | Same path, different MD5 | **Block + alert** for that file: never overwrite. Store the new file under `conflicts/` (section 5). A person decides |
| 6 | Same content, different name | MD5 equals another file of the same day | Store it, **log + alert** ("same content as X"). Silver uses one copy |
| 7 | Wrong path / unexpected file | File present but not listed in the manifest | Store it, **log + alert** |
| 8 | Manifest missing or wrong | No `manifest.json`, or a listed file is missing | **Block + alert** (day held) |
| 9 | Late day | Day arrives after its expected time | Process it, log how late it was |
| 10 | Out of order | Days arrive in a different order | Log only. Each day is processed on its own, so order does not matter |
| 11 | Nothing arrives | **Freshness check**: by an agreed time each day, every source must have delivered | **Block + alert** (the day is "missing", not "empty") |
| 12 | Rows from another date | Not checked in landing. Bronze/silver compare row timestamps with the folder date | Alert from bronze/silver, confirm with the source |
| 13 | Network error | Upload fails | Retry 2–3 times (safe because uploads are idempotent), then **log + alert** |
| 14 | Permission error | AWS returns AccessDenied | Fail loudly and **alert**. If it is our role, we fix it; if it is the source, contact their team |
| 15 | Re-runs | Covered by case 4 | Log only |

Two rules from this table:
- **Landing never deletes, overwrites or skips a delivered file.** The only skip is an identical re-send,
  because that file is already stored.
- **A day is either complete or held.** Bronze only processes days whose manifest is in landing and fully
  matched. Half a day looks like real data (missing batches look like "no production"), so waiting is always
  safer than processing it.

## 5. Folder layout

```text
landing/drops/<YYYY-MM-DD>/<system>/<file>.csv        every delivered file, as received
landing/drops/<YYYY-MM-DD>/manifest.json              uploaded LAST = "this day is complete"
landing/conflicts/<YYYY-MM-DD>/<system>/<file>__<received UTC>__<md5 start>.csv
                                                      same name, different content: kept, never used automatically
landing/_runs/<run timestamp>.json                    run record (section 6)
```

- The received time and MD5 in a conflict file's name make it unique, so a third version cannot overwrite the
  second.
- Bronze reads only `landing/drops/`, so conflicts are never picked up by accident.
- **Why not rely on S3 versioning?** Versioning keeps the old version, so nothing is lost. But an overwrite
  silently changes the "current" file and bronze would never notice. A separate `conflicts/` folder makes the
  problem visible and forces a decision.

**When a person resolves a conflict**
- Real correction from the source → approved. The new file is added as a new delivery version, e.g.
  `landing/drops/2026-12-25/v2/autoclave/cycles.csv` with its own `v2/manifest.json` listing only the corrected
  files. Bronze builds it into `.../drop_date=2026-12-25/version=2/`, and silver uses the highest version of
  each file (D-016). The original stays in landing as history.
- Error → rejected. The file stays in `conflicts/` as evidence and is never used.
- The decision is recorded (who, when, what was decided, who at the source confirmed it). In practice the
  source team is contacted by email or call; the record matters because an auditor may ask months later why a
  corrected file was accepted.

## 6. What is recorded, and who is told

**Run record** (one JSON file per run in `landing/_runs/`): run time, days checked, files uploaded, skipped,
held days with reasons, conflicts, unexpected files, late days. Printing to the terminal is not enough:
after the run there must be a permanent record (GMP audit trail).

**Alerts** go to the data engineer on duty with: what happened, which day, which system, which file, and
what to do next. Owner per source system: the source team, contacted by the data engineer.

The principle: **the system detects and holds, people decide, the decision is recorded.**

## 7. Compared with the current code (`upload_landing.py`)

| Case | Today | Gap |
|---|---|---|
| Least-privilege role | ✔ uses `adi-pipeline` | — |
| Manifest exists / listed files present | ✔ day skipped if not | No permanent record, no alert |
| Manifest uploaded last | ✔ | — |
| Identical re-send / re-runs | ✔ size + MD5 skip | — |
| AWS errors other than "not found" | ✔ raised loudly | No alert |
| Same name, different content | ✔ stored under `conflicts/` with D-014 unique name + `.conflict.json` sidecar + `manifest.json` held | Alerting (CloudWatch) |
| Row count vs manifest at landing | ✘ only checked later in bronze | Check at landing, hold the day |
| File not in the manifest | ✔ uploaded to Landing, logs `WARNING` | Alerting (CloudWatch) |
| Same content, different name | ✔ MD5 checked within system/day, both kept, logs `WARNING` | Alerting (CloudWatch) |
| Empty (0-byte) file | ✔ kept in Landing, logs `WARNING` | Alerting (CloudWatch) |
| Per-system manifest (D-015) | ✔ implemented in `datagen`, Landing, and Bronze | — |
| Logging | ✔ Python `logging` (stdout → CloudWatch + `logs/landing.log`) | — |
| Header check | ✘ none | Compare header line with expected header |
| Nothing arrives (freshness) | ✔ checks `EXPECTED_DAILY_SYSTEMS`, logs `WARNING`, saves in `_runs/` | Alerting (CloudWatch) |
| Late days | ✔ logs `LATE DROP` + returns `delay_days` (skipped during bulk backfill) | Alerting (CloudWatch) |
| Network retries | partly (boto3 retries by default) | Alert after retries fail |
| Run record | ✔ JSON run record saved to `landing/_runs/<timestamp>.json` | — |

Next coding steps, in order: row counts & header check at Landing → freshness check → alerts (CloudWatch).

## 8. Interview summary

> "For every layer I first write down its promise and list the failure modes, from the source, the transfer
> and our own side. Each case is either logged, logged with an alert, or blocks the day. My landing layer
> never overwrites or deletes a delivered file: identical re-sends are skipped, a different file with the
> same name goes to a conflicts folder for a person to decide, and a day is only released to bronze when its
> manifest fully matches. The system detects and holds, people decide, and every decision is recorded."
