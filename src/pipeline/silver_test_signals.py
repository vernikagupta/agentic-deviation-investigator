# WHAT: Clean and deduplicate historian/test_signals into Silver (SILVER_DESIGN.md §12.3, D-011).
# WHY: Maps all 36 tags (old v1 + new v2 formats) into canonical (equipment_id, signal), keeps real 0.0
#      and Questionable rows, and flags "step_marker_questionable" when step 1300 is Questionable while
#      flow & pressure at that same timestamp are Good (D-011).
#
# FLOW (Silver historian_test_signals Checklist):
# 1. Verify expected columns exist (timestamp, tag, value, quality).
# 2. Build a 36-tag lookup map from data/reference/equipment_master.csv (v1 + v2 tag prefixes -> equipment_id + signal).
# 3. Map every tag vectorized (fast even for 2.1M rows!). Unknown tag prefixes -> quarantine "unknown tag prefix".
# 4. Parse timestamp to UTC and value to float (keeping 0.0 as a real physical reading, NOT missing!).
# 5. Quarantine any row with unparseable timestamp or value.
# 6. Keep ALL quality="Questionable" rows (never silently drop them — D-011).
# 7. Flag step_marker_questionable=True on step 1300 rows where quality=="Questionable" AND flow & pressure
#    at the same (equipment_id, timestamp_utc) are both "Good".
# 8. Deduplicate (upsert) on composite key (equipment_id, signal, timestamp_utc).

from pathlib import Path

import pandas as pd

EQUIPMENT_MASTER_PATH = Path("data/reference/equipment_master.csv")
REQUIRED_COLUMNS = {"timestamp", "tag", "value", "quality"}
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]

# Exact signal suffixes seen in v1 (pre-Oct 2025) and v2 (post-Oct 2025) historian tags
V1_SIGNAL_SUFFIXES = {
    "DiffFlow": "flow",
    "Pressure": "pressure",
    "StepIndex": "step",
}

V2_SIGNAL_SUFFIXES = {
    "FLOW_MLMIN": "flow",
    "PRES_MBAR": "pressure",
    "STEP_IDX": "step",
}


# WHAT: Verify the raw test_signals table contains all expected columns.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown test_signals schema; missing columns: {sorted(missing)}")


# WHAT: Build a dict mapping all 36 raw tags -> (equipment_id, signal).
# WHY: Uses equipment_master.csv as the single source of truth so no tag names are hardcoded.
def load_signal_tag_map(equipment_master_path=EQUIPMENT_MASTER_PATH):
    master = pd.read_csv(equipment_master_path, dtype=str)
    carts = master[master["equipment_type"] == "filter_integrity_test_cart"]

    tag_map = {}
    for _, row in carts.iterrows():
        eq_id = row["equipment_id"].strip()
        v1_prefix = row["historian_tag_prefix_v1"].strip()
        v2_prefix = row["historian_tag_prefix_v2"].strip()

        for suffix, signal in V1_SIGNAL_SUFFIXES.items():
            tag_map[f"{v1_prefix}.{suffix}"] = (eq_id, signal)

        for suffix, signal in V2_SIGNAL_SUFFIXES.items():
            tag_map[f"{v2_prefix}.{suffix}"] = (eq_id, signal)

    return tag_map


# WHAT: Clean one raw test_signals DataFrame (vectorized for speed on 2.1M+ rows).
# WHY: Preserves Questionable rows + real 0.0 values while quarantining unknown tags or bad parses.
def clean_test_signals(raw_df, tag_map):
    validate_schema(raw_df.columns)

    if raw_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    df = raw_df.copy().reset_index(drop=True)
    df["_row_number"] = df.index

    # Step 3: Map tags -> (equipment_id, signal)
    eq_map = {tag: pair[0] for tag, pair in tag_map.items()}
    sig_map = {tag: pair[1] for tag, pair in tag_map.items()}

    tag_clean = df["tag"].astype(str).str.strip()
    df["equipment_id"] = tag_clean.map(eq_map)
    df["signal"] = tag_clean.map(sig_map)

    unknown_mask = df["equipment_id"].isna()

    # Step 4: Parse UTC timestamps and numeric values (keep 0.0 as real reading!)
    df["timestamp_utc"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df["value_num"] = pd.to_numeric(df["value"], errors="coerce")
    df["quality_clean"] = df["quality"].astype(str).str.strip()

    bad_ts_mask = (~unknown_mask) & df["timestamp_utc"].isna()
    bad_val_mask = (~unknown_mask) & (~bad_ts_mask) & df["value_num"].isna()
    bad_mask = unknown_mask | bad_ts_mask | bad_val_mask

    # Build quarantine DataFrame with exact raw columns + reason
    quarantine_df = raw_df.loc[bad_mask].copy()
    if not quarantine_df.empty:
        reasons = []
        rule_ids = []
        for idx in quarantine_df.index:
            if unknown_mask.loc[idx]:
                reasons.append(f"unknown tag prefix: {raw_df.loc[idx, 'tag']}")
                rule_ids.append("SIG-TAG-UNKNOWN")
            elif bad_ts_mask.loc[idx]:
                reasons.append("cannot parse timestamp")
                rule_ids.append("SIG-PARSE-TS")
            else:
                reasons.append("cannot parse value")
                rule_ids.append("SIG-PARSE-VAL")
        quarantine_df["reason"] = reasons
        quarantine_df["rule_id"] = rule_ids
        quarantine_df["row_number"] = df.loc[bad_mask, "_row_number"].values

    # Build clean DataFrame
    good = df.loc[~bad_mask].copy()
    keep_cols = ["equipment_id", "signal", "timestamp_utc", "value_num", "quality_clean"]
    for col in LINEAGE_COLUMNS:
        if col in good.columns:
            keep_cols.append(col)

    clean_df = good[keep_cols].rename(columns={"value_num": "value", "quality_clean": "quality"})

    # Step 7 (D-011): Flag step 1300 readings where marker is Questionable but flow & pressure are Good
    clean_df["step_marker_questionable"] = False
    if not clean_df.empty:
        is_step_1300_q = (
            (clean_df["signal"] == "step")
            & (clean_df["value"] == 1300.0)
            & (clean_df["quality"] == "Questionable")
        )
        if is_step_1300_q.any():
            good_flow_keys = set(
                zip(
                    clean_df.loc[(clean_df["signal"] == "flow") & (clean_df["quality"] == "Good"), "equipment_id"],
                    clean_df.loc[(clean_df["signal"] == "flow") & (clean_df["quality"] == "Good"), "timestamp_utc"],
                )
            )
            good_pres_keys = set(
                zip(
                    clean_df.loc[(clean_df["signal"] == "pressure") & (clean_df["quality"] == "Good"), "equipment_id"],
                    clean_df.loc[(clean_df["signal"] == "pressure") & (clean_df["quality"] == "Good"), "timestamp_utc"],
                )
            )
            for idx in clean_df.index[is_step_1300_q]:
                pair = (clean_df.loc[idx, "equipment_id"], clean_df.loc[idx, "timestamp_utc"])
                if pair in good_flow_keys and pair in good_pres_keys:
                    clean_df.loc[idx, "step_marker_questionable"] = True

    return clean_df.reset_index(drop=True), quarantine_df.reset_index(drop=True)


# WHAT: Deduplicate (upsert) test_signals on composite key (equipment_id, signal, timestamp_utc).
# WHY: Enforces primary-key uniqueness even if a resend occurs; winner rule: highest version -> latest drop_date.
def dedupe_test_signals(clean_df):
    if clean_df.empty:
        return clean_df.copy(), 0

    df = clean_df.copy()
    df["_sort_version"] = pd.to_numeric(df["version"], errors="coerce").fillna(1) if "version" in df.columns else 1
    df["_sort_drop_date"] = df["drop_date"].astype(str) if "drop_date" in df.columns else ""

    df = df.sort_values(
        by=["equipment_id", "signal", "timestamp_utc", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before = len(df)
    df = df.drop_duplicates(subset=["equipment_id", "signal", "timestamp_utc"], keep="last")
    merged = before - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged
