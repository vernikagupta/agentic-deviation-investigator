# WHAT: Clean and deduplicate line/filling_checks into Silver (vectorized: ~630,000 rows).
# WHY: Fill weight per needle every 30 min shows filler problems (e.g. one needle under-filling).
#      About 0.5% of weights are blank: the check ran but no weight was saved. Those rows are KEPT with
#      fill_weight_missing = True, because dropping them would hide gaps in the data.
#
# FLOW (Silver line_filling_checks Checklist):
# 1. Check required columns exist; missing -> raise ValueError.
# 2. check_time -> UTC check_time_utc. Fails -> quarantine "FIL-PARSE-TS".
# 3. line "A" -> "LINE-A"; filler_id must be "FILLER-<same letter>". Otherwise quarantine "FIL-LINE".
# 4. needle -> int 1..10. Otherwise quarantine "FIL-NEEDLE".
# 5. target_mg -> float. Fails -> quarantine "FIL-PARSE-NUM".
#    fill_weight_mg -> float; blank or "-" -> missing + fill_weight_missing = True (kept);
#    any other non-number -> quarantine "FIL-PARSE-NUM".
# 6. No pass/fail column: the +-2% tolerance is a business rule and goes in Gold (spec_limits.yaml).
# 7. Keep batch_id and lineage columns. Return (clean_df, quarantine_df).
# 8. Dedupe on (filler_id, check_time_utc, needle); winner = highest version, then latest drop_date.

import pandas as pd

REQUIRED_COLUMNS = {
    "check_time",
    "line",
    "filler_id",
    "batch_id",
    "needle",
    "fill_weight_mg",
    "target_mg",
}

KEY_COLS = ["filler_id", "check_time_utc", "needle"]
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw table contains all required columns.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown filling_checks schema; missing columns: {sorted(missing)}")


# WHAT: Clean one raw line/filling_checks DataFrame into (clean_df, quarantine_df).
def clean_filling_checks(raw_df):
    validate_schema(raw_df.columns)

    if raw_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    df = raw_df.copy().reset_index(drop=True)
    df["_row_number"] = df.index

    # Step 2: UTC timestamp
    df["check_time_utc"] = pd.to_datetime(df["check_time"].astype(str).str.strip(), utc=True, errors="coerce")
    bad_ts = df["check_time_utc"].isna()

    # Step 3: line letter -> MES form; filler must match the line
    letter = df["line"].astype(str).str.strip().str.upper()
    df["line_clean"] = "LINE-" + letter
    filler = df["filler_id"].astype(str).str.strip().str.upper()
    df["filler_clean"] = filler
    bad_line = (~letter.isin(["A", "B", "C"])) | (filler != "FILLER-" + letter)

    # Step 4: needle number 1..10
    df["needle_num"] = pd.to_numeric(df["needle"].astype(str).str.strip(), errors="coerce")
    bad_needle = df["needle_num"].isna() | (df["needle_num"] < 1) | (df["needle_num"] > 10)

    # Step 5: numbers; a blank weight is allowed (kept and flagged), any other bad text is not
    weight_text = df["fill_weight_mg"].astype(str).str.strip()
    weight_blank = weight_text.isin(["", "-", "nan"])
    df["weight_num"] = pd.to_numeric(weight_text.where(~weight_blank), errors="coerce")
    bad_weight = (~weight_blank) & df["weight_num"].isna()
    df["target_num"] = pd.to_numeric(df["target_mg"].astype(str).str.strip(), errors="coerce")
    bad_target = df["target_num"].isna()

    bad_mask = bad_ts | bad_line | bad_needle | bad_weight | bad_target

    # Quarantine rows keep the raw columns + reason, in the order the checks run
    quarantine_df = raw_df.reset_index(drop=True).loc[bad_mask].copy()
    if not quarantine_df.empty:
        reasons = []
        rule_ids = []
        for idx in quarantine_df.index:
            if bad_ts.loc[idx]:
                reasons.append("cannot parse timestamp")
                rule_ids.append("FIL-PARSE-TS")
            elif bad_line.loc[idx]:
                reasons.append(f"unknown line/filler: {df.loc[idx, 'line']} / {df.loc[idx, 'filler_id']}")
                rule_ids.append("FIL-LINE")
            elif bad_needle.loc[idx]:
                reasons.append(f"bad needle: {df.loc[idx, 'needle']}")
                rule_ids.append("FIL-NEEDLE")
            else:
                reasons.append("cannot parse numeric field")
                rule_ids.append("FIL-PARSE-NUM")
        quarantine_df["reason"] = reasons
        quarantine_df["rule_id"] = rule_ids
        quarantine_df["row_number"] = df.loc[bad_mask, "_row_number"].values

    # Build the clean table
    good = df.loc[~bad_mask].copy()
    clean_df = pd.DataFrame({
        "filler_id": good["filler_clean"],
        "line": good["line_clean"],
        "check_time_utc": good["check_time_utc"],
        "batch_id": good["batch_id"].astype(str).str.strip(),
        "needle": good["needle_num"].astype(int),
        "fill_weight_mg": good["weight_num"],
        "fill_weight_missing": good["weight_num"].isna(),
        "target_mg": good["target_num"],
    })
    for col in LINEAGE_COLUMNS:
        if col in good.columns:
            clean_df[col] = good[col]

    return clean_df.reset_index(drop=True), quarantine_df.reset_index(drop=True)


# WHAT: Deduplicate (upsert) on (filler_id, check_time_utc, needle).
# WHY: Winner = highest version, then latest drop_date.
def dedupe_filling_checks(clean_df):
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

    df = df.sort_values(by=KEY_COLS + ["_sort_version", "_sort_drop_date"], kind="stable")
    before_count = len(df)
    df = df.drop_duplicates(subset=KEY_COLS, keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count
