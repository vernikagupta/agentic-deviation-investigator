# WHAT: Clean and deduplicate line/stoppering_checks into Silver (vectorized: ~126,000 rows).
# WHY: Vacuum level and plunger depth per stoppering station every 30 min show vacuum pump problems
#      (vacuum too weak -> stopper placed wrongly). Silver only cleans; the spec limits
#      (vacuum <= 150 mbar abs, depth 7.5-8.5 mm) are business rules and go in Gold.
#
# FLOW (Silver line_stoppering_checks Checklist):
# 1. Check required columns exist; missing -> raise ValueError.
# 2. check_time -> UTC check_time_utc. Fails -> quarantine "STP-PARSE-TS".
# 3. line "A" -> "LINE-A"; vacuum_pump must be "VAC-<same letter>"; station must be ST-1 or ST-2.
#    Otherwise quarantine "STP-LINE".
# 4. vacuum_mbar_abs, plunger_depth_mm -> float. Fails -> quarantine "STP-PARSE-NUM".
# 5. Keep batch_id and lineage columns. Return (clean_df, quarantine_df).
# 6. Dedupe on (vacuum_pump, station, check_time_utc); winner = highest version, then latest drop_date.

import pandas as pd

REQUIRED_COLUMNS = {
    "check_time",
    "line",
    "station",
    "vacuum_pump",
    "batch_id",
    "vacuum_mbar_abs",
    "plunger_depth_mm",
}

VALID_STATIONS = {"ST-1", "ST-2"}
KEY_COLS = ["vacuum_pump", "station", "check_time_utc"]
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw table contains all required columns.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown stoppering_checks schema; missing columns: {sorted(missing)}")


# WHAT: Clean one raw line/stoppering_checks DataFrame into (clean_df, quarantine_df).
def clean_stoppering_checks(raw_df):
    validate_schema(raw_df.columns)

    if raw_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    df = raw_df.copy().reset_index(drop=True)
    df["_row_number"] = df.index

    # Step 2: UTC timestamp
    df["check_time_utc"] = pd.to_datetime(df["check_time"].astype(str).str.strip(), utc=True, errors="coerce")
    bad_ts = df["check_time_utc"].isna()

    # Step 3: line, pump and station must agree
    letter = df["line"].astype(str).str.strip().str.upper()
    df["line_clean"] = "LINE-" + letter
    pump = df["vacuum_pump"].astype(str).str.strip().str.upper()
    df["pump_clean"] = pump
    station = df["station"].astype(str).str.strip().str.upper()
    df["station_clean"] = station
    bad_line = (~letter.isin(["A", "B", "C"])) | (pump != "VAC-" + letter) | (~station.isin(VALID_STATIONS))

    # Step 4: numbers
    df["vacuum_num"] = pd.to_numeric(df["vacuum_mbar_abs"].astype(str).str.strip(), errors="coerce")
    df["depth_num"] = pd.to_numeric(df["plunger_depth_mm"].astype(str).str.strip(), errors="coerce")
    bad_num = df["vacuum_num"].isna() | df["depth_num"].isna()

    bad_mask = bad_ts | bad_line | bad_num

    quarantine_df = raw_df.reset_index(drop=True).loc[bad_mask].copy()
    if not quarantine_df.empty:
        reasons = []
        rule_ids = []
        for idx in quarantine_df.index:
            if bad_ts.loc[idx]:
                reasons.append("cannot parse timestamp")
                rule_ids.append("STP-PARSE-TS")
            elif bad_line.loc[idx]:
                reasons.append(
                    f"unknown line/pump/station: {df.loc[idx, 'line']} / {df.loc[idx, 'vacuum_pump']} / "
                    f"{df.loc[idx, 'station']}"
                )
                rule_ids.append("STP-LINE")
            else:
                reasons.append("cannot parse numeric field")
                rule_ids.append("STP-PARSE-NUM")
        quarantine_df["reason"] = reasons
        quarantine_df["rule_id"] = rule_ids
        quarantine_df["row_number"] = df.loc[bad_mask, "_row_number"].values

    good = df.loc[~bad_mask].copy()
    clean_df = pd.DataFrame({
        "vacuum_pump": good["pump_clean"],
        "station": good["station_clean"],
        "line": good["line_clean"],
        "check_time_utc": good["check_time_utc"],
        "batch_id": good["batch_id"].astype(str).str.strip(),
        "vacuum_mbar_abs": good["vacuum_num"],
        "plunger_depth_mm": good["depth_num"],
    })
    for col in LINEAGE_COLUMNS:
        if col in good.columns:
            clean_df[col] = good[col]

    return clean_df.reset_index(drop=True), quarantine_df.reset_index(drop=True)


# WHAT: Deduplicate (upsert) on (vacuum_pump, station, check_time_utc).
# WHY: Winner = highest version, then latest drop_date.
def dedupe_stoppering_checks(clean_df):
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
