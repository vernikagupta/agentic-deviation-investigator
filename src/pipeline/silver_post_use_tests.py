# WHAT: Clean and deduplicate historian/post_use_tests into Silver.
# WHY: Turns raw Bronze post-use filter integrity test results into one trusted table
#      with canonical equipment_id, UTC timestamps, numeric types, and composite key
#      (equipment_id, test_end_utc). No pass/fail flag here — the 4.5 mL/min limit is a Gold rule.
#
# FLOW (Silver historian_post_use_tests Checklist):
# 1. Check required columns exist (Test_End_UTC, Equipment, PostUse_DiffFlow_mL_min, Attempts);
#    missing any -> raise ValueError so the runner holds the file instead of guessing.
# 2. Map Equipment (4 spellings: A1, FITC_A1, FITC-A1, Cart A1) to official equipment_id using
#    load_cart_alias_map() from silver_assembly_summary. Unknown -> quarantine "PUT-EQ-UNKNOWN".
# 3. Parse Test_End_UTC to UTC -> column test_end_utc. Fails -> quarantine "PUT-PARSE-TS".
# 4. Convert PostUse_DiffFlow_mL_min -> post_use_diff_flow_ml_min (float) and
#    Attempts -> post_use_attempts (int). Treat "" and "-" as missing.
#    Fails -> quarantine "PUT-PARSE-NUM".
# 5. Do NOT add a pass/fail column (the 4.5 mL/min limit belongs in Gold).
# 6. Keep Bronze lineage columns (drop_date, version, source_file, ingested_at).
# 7. Return (clean_df, quarantine_df); quarantined rows keep all raw columns + reason, rule_id, row_number.
# 8. Deduplicate (upsert) on (equipment_id, test_end_utc); winner = highest version, then latest drop_date.

import pandas as pd

from src.pipeline.silver_assembly_summary import load_cart_alias_map

REQUIRED_COLUMNS = {
    "Test_End_UTC",
    "Equipment",
    "PostUse_DiffFlow_mL_min",
    "Attempts",
}

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw post_use_tests table has all expected columns.
# WHY: Never guess column meanings on an unknown schema — raise loudly so the runner holds the file.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown post_use_tests schema; missing columns: {sorted(missing)}")


# WHAT: Normalize raw text so cart alias lookups ignore extra spaces and letter case.
# WHY: Ensures "Cart a1", "a1 ", and "A1" all match the same entry in cart_map.
def _normalize_alias(value):
    return str(value).strip().upper()


# WHAT: Replace blank strings and "-" with None so missing values are handled consistently.
# WHY: Historian exports write missing values as "-" or empty strings.
def _clean_missing_text(value):
    if pd.isna(value):
        return None
    text = str(value).strip()
    if text in ("", "-"):
        return None
    return text


# WHAT: Convert a raw text value into a float, or return None when missing.
# WHY: Post-use flow must be numeric in Silver for trending and Gold limit checks.
def _parse_float(value):
    text = _clean_missing_text(value)
    if text is None:
        return None
    return float(text)


# WHAT: Convert a raw text value into an int, or return None when missing.
# WHY: Attempt counts are whole numbers (handles "1" and "1.0").
def _parse_int(value):
    text = _clean_missing_text(value)
    if text is None:
        return None
    return int(float(text))


# WHAT: Add a rejected raw row plus audit metadata to the quarantine list.
# WHY: Silver never silently drops bad rows; keeping raw columns lets engineers inspect the exact source value.
def _quarantine_row(quarantine_rows, raw_dict, reason, rule_id, row_idx):
    q_row = dict(raw_dict)
    q_row["reason"] = reason
    q_row["rule_id"] = rule_id
    q_row["row_number"] = row_idx
    quarantine_rows.append(q_row)


# WHAT: Clean one raw historian/post_use_tests DataFrame into (clean_df, quarantine_df).
# WHY: Enforces standard equipment IDs, UTC timestamps, and numeric types before deduplication.
def clean_post_use_tests(raw_df, cart_map=None):
    validate_schema(raw_df.columns)

    # Allow callers/tests to pass cart_map once for speed, or load it automatically
    if cart_map is None:
        cart_map = load_cart_alias_map()

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2: Map Equipment spelling to official equipment_id
        raw_equipment = _clean_missing_text(raw_dict.get("Equipment"))
        equipment_id = None
        if raw_equipment is not None:
            equipment_id = cart_map.get(_normalize_alias(raw_equipment))

        if equipment_id is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                f"unknown equipment: {raw_equipment}",
                "PUT-EQ-UNKNOWN",
                row_idx,
            )
            continue

        # Step 3: Parse Test_End_UTC to UTC timestamp
        raw_ts = _clean_missing_text(raw_dict.get("Test_End_UTC"))
        if raw_ts is None:
            test_end_utc = pd.NaT
        else:
            test_end_utc = pd.to_datetime(raw_ts, utc=True, errors="coerce")

        if pd.isna(test_end_utc):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse timestamp",
                "PUT-PARSE-TS",
                row_idx,
            )
            continue

        # Step 4: Parse numeric columns (treat "" and "-" as missing)
        try:
            post_use_flow = _parse_float(raw_dict.get("PostUse_DiffFlow_mL_min"))
            post_use_attempts = _parse_int(raw_dict.get("Attempts"))
        except (ValueError, TypeError):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse numeric field",
                "PUT-PARSE-NUM",
                row_idx,
            )
            continue

        # Step 5: Build clean output row (no pass/fail column — 4.5 mL/min limit is a Gold rule)
        out_row = {
            "equipment_id": equipment_id,
            "test_end_utc": test_end_utc,
            "post_use_diff_flow_ml_min": post_use_flow,
            "post_use_attempts": post_use_attempts,
        }

        # Step 6: Carry Bronze lineage columns through when present
        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    clean_df = pd.DataFrame(clean_rows)
    quarantine_df = pd.DataFrame(quarantine_rows)
    return clean_df, quarantine_df


# WHAT: Deduplicate (upsert) cleaned post_use_tests on composite key (equipment_id, test_end_utc).
# WHY: Prevents duplicate test records on resends or different cart spellings.
#      Winner rule: highest version -> latest drop_date (same as dedupe_assemblies).
def dedupe_post_use_tests(clean_df):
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

    # Sort ascending so keep="last" picks highest version -> latest drop_date
    df = df.sort_values(
        by=["equipment_id", "test_end_utc", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["equipment_id", "test_end_utc"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count
