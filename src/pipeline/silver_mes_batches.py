# WHAT: Clean and deduplicate mes/batches into Silver current + _history tables (SILVER_DESIGN.md §12.2, D-017).
# WHY: Each real batch arrives twice (IN_PROGRESS, then COMPLETED/CANCELLED). Silver keeps ONE latest row
#      in mes_batches for fast queries AND every version in mes_batches_history for "as of" investigations.
#
# FLOW (Silver mes_batches Checklist):
# 1. Verify expected columns exist (unknown schema -> raise ValueError so the file is held).
# 2. Quarantine test and placeholder records: status == "TEST" or batch_id in ("B000000", "B000001", "NA-PENDING").
# 3. Convert timestamps (batch_start, batch_end, record_updated_at) to UTC.
# 4. Convert count columns (tubs_processed, total_good, rejects) from text to numeric (empty -> NaN).
# 5. Build mes_batches_history (D-017): keep EVERY valid version with available_from = arrival time
#    (ingested_at from Bronze lineage, else drop_date UTC) — NOT record_updated_at, so late-arriving
#    records (like QMS 1-5 days late) never leak into past "as of" investigations!
# 6. Deduplicate mes_batches (current table) on batch_id using winner rule §5.2:
#    highest record_updated_at -> highest version -> latest drop_date.
# 7. Check for overlapping batches on the same line (check_no_line_overlaps).

import pandas as pd

REQUIRED_COLUMNS = {
    "batch_id",
    "line",
    "product",
    "recipe",
    "shift_crew",
    "batch_start",
    "batch_end",
    "status",
    "tubs_processed",
    "total_good",
    "rejects",
    "comment",
    "record_updated_at",
}

PLACEHOLDER_BATCH_IDS = {"B000000", "B000001", "NA-PENDING"}
COUNT_COLUMNS = ["tubs_processed", "total_good", "rejects"]
TIMESTAMP_COLUMNS = ["batch_start", "batch_end", "record_updated_at"]
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw MES batches table contains all expected columns.
# WHY: Never guess column meanings on an unknown schema — hold the file instead.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown mes_batches schema; missing columns: {sorted(missing)}")


# WHAT: Clean one raw mes/batches DataFrame into (clean_df, quarantined_df).
# WHY: Isolates test/placeholder batches and converts text counts/timestamps into real types.
def clean_mes_batches(raw_df):
    validate_schema(raw_df.columns)

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()
        batch_id = str(raw_dict.get("batch_id", "")).strip()
        status = str(raw_dict.get("status", "")).strip()

        # Step 2: Quarantine test/placeholder batches (DATA_FINDINGS #3)
        if batch_id in PLACEHOLDER_BATCH_IDS or status.upper() == "TEST":
            q_row = dict(raw_dict)
            if batch_id == "NA-PENDING":
                q_row["reason"] = "pending ID"
                q_row["rule_id"] = "MES-PENDING"
            else:
                q_row["reason"] = "test batch"
                q_row["rule_id"] = "MES-TEST"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        if not batch_id:
            q_row = dict(raw_dict)
            q_row["reason"] = "missing batch_id"
            q_row["rule_id"] = "MES-NO-ID"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 3: Parse timestamps to UTC
        ts_values = {}
        parse_error = None
        for col in TIMESTAMP_COLUMNS:
            raw_val = raw_dict.get(col)
            text = "" if pd.isna(raw_val) else str(raw_val).strip()
            if text in ("", "-"):
                ts_values[col] = pd.NaT
            else:
                parsed = pd.to_datetime(text, utc=True, errors="coerce")
                if pd.isna(parsed):
                    parse_error = f"cannot parse {col}"
                    break
                ts_values[col] = parsed

        if parse_error:
            q_row = dict(raw_dict)
            q_row["reason"] = parse_error
            q_row["rule_id"] = "MES-PARSE-TS"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 4: Convert count columns from text to float/numeric (DATA_FINDINGS #8)
        count_values = {}
        for col in COUNT_COLUMNS:
            raw_val = raw_dict.get(col)
            text = "" if pd.isna(raw_val) else str(raw_val).strip()
            if text in ("", "-"):
                count_values[col] = None
            else:
                try:
                    count_values[col] = int(float(text))
                except (ValueError, TypeError):
                    parse_error = f"cannot parse {col}"
                    break

        if parse_error:
            q_row = dict(raw_dict)
            q_row["reason"] = parse_error
            q_row["rule_id"] = "MES-PARSE-NUM"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 5: available_from for D-017 "as of" queries MUST be ARRIVAL time (not source write time!).
        # Priority: ingested_at (Bronze landing/ingestion timestamp) -> drop_date (UTC) -> record_updated_at fallback.
        # WHY: QMS deviations arrive 1-5 days after being opened; using record_updated_at would leak them early!
        available_from = pd.NaT
        if raw_dict.get("ingested_at"):
            available_from = pd.to_datetime(raw_dict["ingested_at"], utc=True, errors="coerce")
        if pd.isna(available_from) and raw_dict.get("drop_date"):
            available_from = pd.to_datetime(raw_dict["drop_date"], utc=True, errors="coerce")
        if pd.isna(available_from):
            available_from = ts_values["record_updated_at"]

        out_row = {
            "batch_id": batch_id,
            "line": str(raw_dict.get("line", "")).strip(),
            "product": str(raw_dict.get("product", "")).strip(),
            "recipe": str(raw_dict.get("recipe", "")).strip(),
            "shift_crew": str(raw_dict.get("shift_crew", "")).strip(),
            "batch_start": ts_values["batch_start"],
            "batch_end": ts_values["batch_end"],
            "status": status,
            "tubs_processed": count_values["tubs_processed"],
            "total_good": count_values["total_good"],
            "rejects": count_values["rejects"],
            "comment": "" if pd.isna(raw_dict.get("comment")) else str(raw_dict.get("comment", "")),
            "record_updated_at": ts_values["record_updated_at"],
            "available_from": available_from,
        }

        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    return pd.DataFrame(clean_rows), pd.DataFrame(quarantine_rows)


# WHAT: Deduplicate (upsert) mes_batches on batch_id using winner rule §5.2.
# WHY: Highest record_updated_at wins (so a late IN_PROGRESS never overwrites COMPLETED!),
#      then highest version (D-016), then latest drop_date.
def dedupe_mes_batches(clean_df):
    if clean_df.empty:
        return clean_df.copy(), 0

    df = clean_df.copy()
    df["_sort_version"] = pd.to_numeric(df.get("version", 1), errors="coerce").fillna(1) if "version" in df.columns else 1
    df["_sort_drop_date"] = df["drop_date"].astype(str) if "drop_date" in df.columns else ""

    df = df.sort_values(
        by=["batch_id", "record_updated_at", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before = len(df)
    df = df.drop_duplicates(subset=["batch_id"], keep="last")
    merged = before - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged


# WHAT: Build mes_batches_history (D-017) keeping every distinct version of each batch.
# WHY: Lets "as of T" investigations filter available_from <= T without seeing future COMPLETED/CANCELLED states.
def build_mes_history(clean_df):
    if clean_df.empty:
        return clean_df.copy()
    history = clean_df.drop_duplicates(subset=["batch_id", "record_updated_at", "status"], keep="last")
    return history.sort_values(by=["batch_id", "available_from"], kind="stable").reset_index(drop=True)


# WHAT: Check that no two batches on the same line overlap in time (DATA_FINDINGS #9).
# WHY: An overlap would allow one filter assembly to match two batches in Gold.
def find_line_overlaps(current_df):
    overlaps = []
    if current_df.empty:
        return overlaps

    valid = current_df.dropna(subset=["batch_start", "batch_end"])
    for line, group in valid.groupby("line"):
        ordered = group.sort_values("batch_start").reset_index(drop=True)
        for idx in range(1, len(ordered)):
            prev_row = ordered.iloc[idx - 1]
            curr_row = ordered.iloc[idx]
            if curr_row["batch_start"] < prev_row["batch_end"]:
                overlaps.append((line, prev_row["batch_id"], curr_row["batch_id"]))
    return overlaps
