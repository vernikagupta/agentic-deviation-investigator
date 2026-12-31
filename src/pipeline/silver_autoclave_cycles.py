# WHAT: Clean and deduplicate autoclave/cycles into Silver.
# WHY: Standardizes sterilization cycle timestamps (UTC), numeric temp/hold values, and parses
#      load_description into canonical line ("LINE-B") and assemblies_in_load (1 or 2).
#      No pass/fail flag here — temperature (121-124 C) and hold (>= 30 min) are Gold business rules.
#
# FLOW (Silver autoclave_cycles Checklist):
# 1. Check required columns exist; missing any -> raise ValueError so the runner holds the file.
# 2. Strip spaces; "" and "-" = missing. Missing cycle_id -> quarantine "AC-NO-ID".
# 3. Parse cycle_start and cycle_end to UTC -> cycle_start_utc, cycle_end_utc.
#    Parse failure, or cycle_end_utc < cycle_start_utc -> quarantine "AC-PARSE-TS".
# 4. Parse max_chamber_temp_c and hold_time_min to float. Failure -> quarantine "AC-PARSE-NUM".
# 5. Parse load_description "Line B filter assemblies x2" -> line="LINE-B", assemblies_in_load=2.
#    Blank -> both missing. Text that does not match this pattern -> quarantine "AC-LOAD-TEXT".
# 6. If line is missing and autoclave_id == "AC-01", set line="LINE-A" and line_source="inferred_ac01".
#    Otherwise line_source="load_description" (if parsed) or None. Never infer line from cycle_id!
# 7. Keep cycle_result as text, with NO pass/fail column (limits live in spec_limits.yaml for Gold).
# 8. Keep Bronze lineage columns and return (clean_df, quarantine_df).
# 9. Deduplicate on cycle_id (winner: highest version -> latest drop_date).

import re

import pandas as pd

REQUIRED_COLUMNS = {
    "autoclave_id",
    "cycle_id",
    "cycle_start",
    "cycle_end",
    "max_chamber_temp_c",
    "hold_time_min",
    "load_description",
    "cycle_result",
}

LOAD_PATTERN = re.compile(r"^Line\s+([A-Z])\s+filter\s+assemblies\s+x(\d+)$", re.IGNORECASE)
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw autoclave/cycles table contains all required columns.
# WHY: Never guess column meanings on an unknown schema — raise loudly so the runner holds the file.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown autoclave_cycles schema; missing columns: {sorted(missing)}")


# WHAT: Strip spaces from raw text and turn "" or "-" into None.
# WHY: Handles whitespace and missing-value placeholders consistently across columns.
def _clean_text(value):
    if pd.isna(value):
        return None
    text = str(value).strip()
    if text in ("", "-"):
        return None
    return text


# WHAT: Add a rejected raw row plus audit metadata to the quarantine list.
# WHY: Silver never silently drops bad rows; keeping raw columns lets engineers inspect the exact source value.
def _quarantine_row(quarantine_rows, raw_dict, reason, rule_id, row_idx):
    q_row = dict(raw_dict)
    q_row["reason"] = reason
    q_row["rule_id"] = rule_id
    q_row["row_number"] = row_idx
    quarantine_rows.append(q_row)


# WHAT: Clean one raw autoclave/cycles DataFrame into (clean_df, quarantine_df).
# WHY: Enforces UTC timestamps, valid cycle ordering, float temp/hold, and canonical line/load fields.
def clean_autoclave_cycles(raw_df):
    validate_schema(raw_df.columns)

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2: Strip spaces and turn "" / "-" into None
        autoclave_id = _clean_text(raw_dict.get("autoclave_id"))
        cycle_id = _clean_text(raw_dict.get("cycle_id"))
        load_description = _clean_text(raw_dict.get("load_description"))
        cycle_result = _clean_text(raw_dict.get("cycle_result"))

        if cycle_id is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "missing cycle_id",
                "AC-NO-ID",
                row_idx,
            )
            continue

        # Step 3: Parse cycle_start and cycle_end to UTC; end must not be before start
        raw_start = _clean_text(raw_dict.get("cycle_start"))
        raw_end = _clean_text(raw_dict.get("cycle_end"))
        cycle_start_utc = pd.to_datetime(raw_start, utc=True, errors="coerce") if raw_start else pd.NaT
        cycle_end_utc = pd.to_datetime(raw_end, utc=True, errors="coerce") if raw_end else pd.NaT

        if pd.isna(cycle_start_utc) or pd.isna(cycle_end_utc):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse timestamp",
                "AC-PARSE-TS",
                row_idx,
            )
            continue

        if cycle_end_utc < cycle_start_utc:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cycle_end before cycle_start",
                "AC-PARSE-TS",
                row_idx,
            )
            continue

        # Step 4: Parse max_chamber_temp_c and hold_time_min to float
        raw_temp = _clean_text(raw_dict.get("max_chamber_temp_c"))
        raw_hold = _clean_text(raw_dict.get("hold_time_min"))
        try:
            max_chamber_temp_c = float(raw_temp) if raw_temp is not None else None
            hold_time_min = float(raw_hold) if raw_hold is not None else None
        except (ValueError, TypeError):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse numeric field",
                "AC-PARSE-NUM",
                row_idx,
            )
            continue

        # Step 5: Parse load_description ("Line B filter assemblies x2" -> "LINE-B", 2)
        line = None
        assemblies_in_load = None
        line_source = None

        if load_description is not None:
            match = LOAD_PATTERN.match(load_description)
            if not match:
                _quarantine_row(
                    quarantine_rows,
                    raw_dict,
                    f"unrecognized load_description: {load_description}",
                    "AC-LOAD-TEXT",
                    row_idx,
                )
                continue
            line_letter = match.group(1).upper()
            line = f"LINE-{line_letter}"
            assemblies_in_load = int(match.group(2))
            line_source = "load_description"

        # Step 6: If line is missing and autoclave is AC-01, infer LINE-A (AC-01 only serves Line A).
        # Never infer the line from cycle_id number (not documented).
        if line is None and autoclave_id == "AC-01":
            line = "LINE-A"
            line_source = "inferred_ac01"

        # Step 7: Build clean output row (no pass/fail column — limits checked in Gold)
        out_row = {
            "autoclave_id": autoclave_id,
            "cycle_id": cycle_id,
            "cycle_start_utc": cycle_start_utc,
            "cycle_end_utc": cycle_end_utc,
            "max_chamber_temp_c": max_chamber_temp_c,
            "hold_time_min": hold_time_min,
            "load_description": load_description,
            "line": line,
            "line_source": line_source,
            "assemblies_in_load": assemblies_in_load,
            "cycle_result": cycle_result,
        }

        # Step 8: Carry Bronze lineage columns through when present
        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    clean_df = pd.DataFrame(clean_rows)
    quarantine_df = pd.DataFrame(quarantine_rows)
    return clean_df, quarantine_df


# WHAT: Deduplicate (upsert) cleaned autoclave_cycles on cycle_id.
# WHY: Winner = highest version, then latest drop_date.
def dedupe_autoclave_cycles(clean_df):
    if clean_df.empty:
        return clean_df.copy(), 0

    df = clean_df.copy()

    if "version" in df.columns:
        df["_sort_version"] = pd.to_numeric(df["version"], errors="coerce").fillna(1)
    else:
        df["_sort_version"] = 1

    if "drop_date" in df.columns:
        df["_sort_drop_date"] = df["drop_date"].astype(str)
    else:
        df["_sort_drop_date"] = ""

    df = df.sort_values(
        by=["cycle_id", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["cycle_id"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count
