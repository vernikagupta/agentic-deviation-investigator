# WHAT: Clean and deduplicate historian/assembly_summary into Silver (docs/SILVER_DESIGN.md §12.1).
# WHY: Turns messy raw text from two different historian header formats into one trusted table
#      (2,776 real assemblies, 27 quarantined junk rows) with composite key (equipment_id, cycle_start_utc).
#
# FLOW (Silver historian_assembly_summary Checklist):
# 1. Detect header schema: match columns against known v1 (pre-Oct 2025) or v2 (post-Oct 2025) sets;
#    if unknown -> raise ValueError so the file is held instead of guessed.
# 2. Rename columns to one canonical schema (v1 Wetting_Time -> preit_wetting_time_s,
#    v1 Attempts -> preit_attempts, v1 PUPSIT_Flow -> pupsit_diff_flow_ml_min).
# 3. Parse timestamps to UTC (split v1 "start - end" string; parse v2 ISO UTC directly).
# 4. Clean values: turn "-" and "" into missing (NaN), strip " s" from v1 wetting times, cast numbers.
# 5. Quarantine junk rows (attempts 0 and all results empty) -> reason "empty assembly row".
# 6. Map cart name (4 spellings: A1, FITC_A1, FITC-A1, Cart A1) to official equipment_id using
#    data/reference/equipment_master.csv; unknown -> quarantine "unknown equipment".
# 7. Quarantine any row with unparseable timestamps -> reason "cannot parse timestamp".
# 8. Flag preit_flow_not_recorded when Pre-IT attempts >= 1 but Pre-IT flow is missing (DATA_FINDINGS #7).
# 9. Deduplicate (upsert) on cleaned key (equipment_id, cycle_start_utc) using winner rule §5.2:
#    highest version -> latest drop_date.
# 10. Check reconciliation: rows_read == rows_kept + rows_merged_dupes + rows_quarantined.

from pathlib import Path
import re

import pandas as pd

EQUIPMENT_MASTER_PATH = Path("data/reference/equipment_master.csv")

# Known header sets (lineage columns like drop_date/version/source_file/ingested_at are ignored here)
V1_COLUMNS = {
    "FIT_Cycle_Window",
    "Cart",
    "PreIT_Flow",
    "PUPSIT_Flow",
    "Wetting_Time",
    "PUPSIT_Wetting_Time",
    "Attempts",
    "PUPSIT_Attempts",
}

V2_COLUMNS = {
    "Cycle_Start_UTC",
    "Cycle_End_UTC",
    "Equipment",
    "PreIT_DiffFlow_mL_min",
    "PUPSIT_DiffFlow_mL_min",
    "PreIT_Wetting_Time_s",
    "PUPSIT_Wetting_Time_s",
    "PreIT_Attempts",
    "PUPSIT_Attempts",
}

V1_RENAME = {
    "Cart": "cart_raw",
    "PreIT_Flow": "preit_diff_flow_ml_min",
    "PUPSIT_Flow": "pupsit_diff_flow_ml_min",
    "Wetting_Time": "preit_wetting_time_s",
    "PUPSIT_Wetting_Time": "pupsit_wetting_time_s",
    "Attempts": "preit_attempts",
    "PUPSIT_Attempts": "pupsit_attempts",
}

V2_RENAME = {
    "Cycle_Start_UTC": "cycle_start_raw",
    "Cycle_End_UTC": "cycle_end_raw",
    "Equipment": "cart_raw",
    "PreIT_DiffFlow_mL_min": "preit_diff_flow_ml_min",
    "PUPSIT_DiffFlow_mL_min": "pupsit_diff_flow_ml_min",
    "PreIT_Wetting_Time_s": "preit_wetting_time_s",
    "PUPSIT_Wetting_Time_s": "pupsit_wetting_time_s",
    "PreIT_Attempts": "preit_attempts",
    "PUPSIT_Attempts": "pupsit_attempts",
}

# Lineage columns carried through from Bronze if present
LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Build a lookup dict mapping every known cart spelling -> official equipment_id (e.g. "FITC-B1").
# WHY: Source writes the same cart 4 ways (B1, FITC_B1, FITC-B1, Cart B1); key MUST be built AFTER mapping.
def load_cart_alias_map(equipment_master_path=EQUIPMENT_MASTER_PATH):
    master = pd.read_csv(equipment_master_path, dtype=str)
    carts = master[master["equipment_type"] == "filter_integrity_test_cart"]

    alias_map = {}
    for _, row in carts.iterrows():
        eq_id = row["equipment_id"].strip()  # e.g. "FITC-B1"
        short_name = eq_id.removeprefix("FITC-")  # e.g. "B1"
        aliases = [
            eq_id,  # "FITC-B1"
            row["historian_tag_prefix_v1"],  # "FITC_B1"
            row["historian_tag_prefix_v2"],  # "PLT1.LB.FITC1"
            row["cmms_location"],  # "PLT1-LB-FITC1"
            short_name,  # "B1"
            f"Cart {short_name}",  # "Cart B1"
        ]
        for alias in aliases:
            key = _normalize_alias(alias)
            alias_map[key] = eq_id
    return alias_map


def _normalize_alias(value):
    return str(value).strip().upper()


# WHAT: Identify whether a raw assembly_summary DataFrame uses the v1 or v2 header format.
# WHY: Never guess column meanings on an unknown schema — raise loudly so the file is held for review.
def detect_schema(columns):
    col_set = set(columns)
    if V1_COLUMNS.issubset(col_set):
        return "v1"
    if V2_COLUMNS.issubset(col_set):
        return "v2"
    raise ValueError(f"Unknown assembly_summary schema columns: {sorted(col_set)}")


# WHAT: Replace "-" and blank strings with None so numeric/timestamp parsing works consistently.
# WHY: Source systems write missing values as "-" (DATA_FINDINGS #6) in both v1 and v2 formats.
def _clean_missing_text(value):
    if pd.isna(value):
        return None
    text = str(value).strip()
    if text in ("", "-"):
        return None
    return text


# WHAT: Strip a trailing unit like " s" (e.g. "85 s" -> 85.0) and return a float or None.
def _parse_seconds(value):
    text = _clean_missing_text(value)
    if text is None:
        return None
    text = re.sub(r"\s*s$", "", text, flags=re.IGNORECASE).strip()
    return float(text)


# WHAT: Parse a float column value, returning None when missing.
def _parse_float(value):
    text = _clean_missing_text(value)
    if text is None:
        return None
    return float(text)


# WHAT: Parse an integer attempt count, returning None when missing.
def _parse_int(value):
    text = _clean_missing_text(value)
    if text is None:
        return None
    return int(float(text))


# WHAT: Clean one raw assembly_summary DataFrame (single schema: v1 OR v2).
# WHY: Separates valid assemblies from quarantined rows (each tagged with reason + rule_id).
def clean_assembly_summary(raw_df, cart_map):
    schema = detect_schema(raw_df.columns)

    # Preserve raw columns so quarantined rows stay 100% untouched for audit review
    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2: Rename columns to canonical names
        if schema == "v1":
            mapped = {V1_RENAME[k]: raw_dict.get(k) for k in V1_RENAME}
            window_text = _clean_missing_text(raw_dict.get("FIT_Cycle_Window"))
            if window_text and " - " in window_text:
                start_raw, end_raw = window_text.split(" - ", 1)
            else:
                start_raw, end_raw = None, None
        else:
            mapped = {V2_RENAME[k]: raw_dict.get(k) for k in V2_RENAME}
            start_raw = _clean_missing_text(mapped.pop("cycle_start_raw"))
            end_raw = _clean_missing_text(mapped.pop("cycle_end_raw"))

        # Step 4: Parse numeric fields (catching unparseable text safely per row)
        try:
            preit_flow = _parse_float(mapped["preit_diff_flow_ml_min"])
            pupsit_flow = _parse_float(mapped["pupsit_diff_flow_ml_min"])
            preit_wet_s = _parse_seconds(mapped["preit_wetting_time_s"])
            pupsit_wet_s = _parse_seconds(mapped["pupsit_wetting_time_s"])
            preit_attempts = _parse_int(mapped["preit_attempts"])
            pupsit_attempts = _parse_int(mapped["pupsit_attempts"])
        except (ValueError, TypeError) as err:
            q_row = dict(raw_dict)
            q_row["reason"] = f"cannot parse numeric field: {err}"
            q_row["rule_id"] = "ASM-PARSE-NUM"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 5: Quarantine junk rows (attempts == 0 and all results empty; DATA_FINDINGS #8)
        both_attempts_zero = (preit_attempts in (None, 0)) and (pupsit_attempts in (None, 0))
        both_flows_missing = (preit_flow is None) and (pupsit_flow is None)
        if both_attempts_zero and both_flows_missing:
            q_row = dict(raw_dict)
            q_row["reason"] = "empty assembly row"
            q_row["rule_id"] = "ASM-EMPTY"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 6: Map cart name to official equipment_id (unknown -> quarantine)
        cart_raw = _clean_missing_text(mapped["cart_raw"])
        equipment_id = cart_map.get(_normalize_alias(cart_raw)) if cart_raw else None
        if equipment_id is None:
            q_row = dict(raw_dict)
            q_row["reason"] = f"unknown equipment: {cart_raw}"
            q_row["rule_id"] = "ASM-EQ-UNKNOWN"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 7: Parse cycle timestamps to UTC
        cycle_start_utc = pd.to_datetime(start_raw, utc=True, errors="coerce") if start_raw else pd.NaT
        cycle_end_utc = pd.to_datetime(end_raw, utc=True, errors="coerce") if end_raw else pd.NaT
        if pd.isna(cycle_start_utc) or pd.isna(cycle_end_utc):
            q_row = dict(raw_dict)
            q_row["reason"] = "cannot parse timestamp"
            q_row["rule_id"] = "ASM-PARSE-TS"
            q_row["row_number"] = row_idx
            quarantine_rows.append(q_row)
            continue

        # Step 8: Flag Pre-IT tests that ran (attempts >= 1) but recorded no flow value (DATA_FINDINGS #7)
        preit_flow_not_recorded = (preit_flow is None) and (preit_attempts is not None and preit_attempts >= 1)

        out_row = {
            "equipment_id": equipment_id,
            "cycle_start_utc": cycle_start_utc,
            "cycle_end_utc": cycle_end_utc,
            "preit_diff_flow_ml_min": preit_flow,
            "pupsit_diff_flow_ml_min": pupsit_flow,
            "preit_wetting_time_s": preit_wet_s,
            "pupsit_wetting_time_s": pupsit_wet_s,
            "preit_attempts": preit_attempts,
            "pupsit_attempts": pupsit_attempts,
            "preit_flow_not_recorded": preit_flow_not_recorded,
            "source_schema": schema,
        }

        # Carry Bronze lineage columns through when present
        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    clean_df = pd.DataFrame(clean_rows)
    quarantine_df = pd.DataFrame(quarantine_rows)
    return clean_df, quarantine_df


# WHAT: Deduplicate (upsert) cleaned assemblies on composite key (equipment_id, cycle_start_utc).
# WHY: Same assembly can be resent next day with a different cart spelling (DATA_FINDINGS #10).
#      Winner rule (§5.2): highest version -> latest drop_date.
def dedupe_assemblies(clean_df):
    if clean_df.empty:
        return clean_df.copy(), 0

    df = clean_df.copy()

    # Build sortable helper columns for the winner rule (version, then drop_date)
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
        by=["equipment_id", "cycle_start_utc", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["equipment_id", "cycle_start_utc"], keep="last")
    merged_dupes = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_dupes
