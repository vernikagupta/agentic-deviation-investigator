# WHAT: Clean and deduplicate environment/room_conditions into Silver (vectorized: ~52,000 rows).
# WHY: Hourly room temperature and humidity per line. Line C reports temperature in Fahrenheit, the
#      other lines in Celsius. Mixing them would make Line C look ~50 degrees too hot, so Silver converts
#      every reading to Celsius and keeps the raw value and unit for audit.
#
# FLOW (Silver environment_room_conditions Checklist):
# 1. Check required columns exist; missing -> raise ValueError.
# 2. timestamp -> UTC timestamp_utc. Fails -> quarantine "ENV-PARSE-TS".
# 3. line must be LINE-A / LINE-B / LINE-C, otherwise quarantine "ENV-LINE".
# 4. temperature -> float; temperature_unit must be "C" or "F" (otherwise quarantine "ENV-UNIT").
#    temperature_c = value (C) or (value - 32) * 5 / 9 (F). Keep temperature_raw and temperature_unit_raw.
# 5. rel_humidity_pct -> float in 0..100. Otherwise quarantine "ENV-PARSE-NUM".
# 6. Missing hours (~1%) are not filled here: a gap is information, and filling it is a Gold/detection choice.
# 7. Keep lineage columns. Return (clean_df, quarantine_df).
# 8. Dedupe on (line, timestamp_utc); winner = highest version, then latest drop_date.

import pandas as pd

REQUIRED_COLUMNS = {
    "timestamp",
    "line",
    "temperature",
    "temperature_unit",
    "rel_humidity_pct",
}

VALID_LINES = {"LINE-A", "LINE-B", "LINE-C"}
KEY_COLS = ["line", "timestamp_utc"]
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw table contains all required columns.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown room_conditions schema; missing columns: {sorted(missing)}")


# WHAT: Clean one raw environment/room_conditions DataFrame into (clean_df, quarantine_df).
def clean_room_conditions(raw_df):
    validate_schema(raw_df.columns)

    if raw_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    df = raw_df.copy().reset_index(drop=True)
    df["_row_number"] = df.index

    # Step 2: UTC timestamp
    df["timestamp_utc"] = pd.to_datetime(df["timestamp"].astype(str).str.strip(), utc=True, errors="coerce")
    bad_ts = df["timestamp_utc"].isna()

    # Step 3: line
    df["line_clean"] = df["line"].astype(str).str.strip().str.upper()
    bad_line = ~df["line_clean"].isin(VALID_LINES)

    # Step 4: temperature to Celsius
    df["temp_num"] = pd.to_numeric(df["temperature"].astype(str).str.strip(), errors="coerce")
    unit = df["temperature_unit"].astype(str).str.strip().str.upper()
    df["unit_clean"] = unit
    bad_unit = ~unit.isin(["C", "F"])
    df["temperature_c"] = df["temp_num"]
    is_f = unit == "F"
    df.loc[is_f, "temperature_c"] = (df.loc[is_f, "temp_num"] - 32) * 5 / 9

    # Step 5: humidity
    df["rh_num"] = pd.to_numeric(df["rel_humidity_pct"].astype(str).str.strip(), errors="coerce")
    bad_num = df["temp_num"].isna() | df["rh_num"].isna() | (df["rh_num"] < 0) | (df["rh_num"] > 100)

    bad_mask = bad_ts | bad_line | bad_unit | bad_num

    quarantine_df = raw_df.reset_index(drop=True).loc[bad_mask].copy()
    if not quarantine_df.empty:
        reasons = []
        rule_ids = []
        for idx in quarantine_df.index:
            if bad_ts.loc[idx]:
                reasons.append("cannot parse timestamp")
                rule_ids.append("ENV-PARSE-TS")
            elif bad_line.loc[idx]:
                reasons.append(f"unknown line: {df.loc[idx, 'line']}")
                rule_ids.append("ENV-LINE")
            elif bad_unit.loc[idx]:
                reasons.append(f"unknown temperature unit: {df.loc[idx, 'temperature_unit']}")
                rule_ids.append("ENV-UNIT")
            else:
                reasons.append("cannot parse numeric field")
                rule_ids.append("ENV-PARSE-NUM")
        quarantine_df["reason"] = reasons
        quarantine_df["rule_id"] = rule_ids
        quarantine_df["row_number"] = df.loc[bad_mask, "_row_number"].values

    good = df.loc[~bad_mask].copy()
    clean_df = pd.DataFrame({
        "line": good["line_clean"],
        "timestamp_utc": good["timestamp_utc"],
        "temperature_c": good["temperature_c"].round(2),
        "rel_humidity_pct": good["rh_num"],
        "temperature_raw": good["temp_num"],
        "temperature_unit_raw": good["unit_clean"],
    })
    for col in LINEAGE_COLUMNS:
        if col in good.columns:
            clean_df[col] = good[col]

    return clean_df.reset_index(drop=True), quarantine_df.reset_index(drop=True)


# WHAT: Deduplicate (upsert) on (line, timestamp_utc).
# WHY: Winner = highest version, then latest drop_date.
def dedupe_room_conditions(clean_df):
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
