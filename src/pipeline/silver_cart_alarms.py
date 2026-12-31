# WHAT: Clean and deduplicate historian/cart_alarms into Silver.
# WHY: Standardizes cart spellings and UTC alarm timestamps, validates known codes (without dropping
#      new ones), and adds alarm_group from domain knowledge ("supply" vs "leak_or_stability").
#
# FLOW (Silver historian_cart_alarms Checklist):
# 1. Check required columns exist (alarm_time, equipment, alarm_code, alarm_text); missing -> raise ValueError.
# 2. Strip spaces; "" and "-" = missing.
# 3. Map equipment to equipment_id with load_cart_alias_map(). Unknown -> quarantine "CAL-EQ-UNKNOWN".
# 4. Parse alarm_time to UTC timestamp alarm_time_utc. Fails -> quarantine "CAL-PARSE-TS".
# 5. Keep alarm_code and alarm_text as text. Missing alarm_code -> quarantine "CAL-NO-CODE".
#    Code not in {A-101, A-205, A-210, A-990}: KEEP row and log WARNING "new alarm code".
# 6. Add alarm_group: "supply" (A-101, A-990), "leak_or_stability" (A-205, A-210), or "unknown".
# 7. Keep Bronze lineage columns and return (clean_df, quarantine_df).
# 8. Deduplicate on (equipment_id, alarm_time_utc, alarm_code); winner = highest version, then latest drop_date.

import logging

import pandas as pd

from src.pipeline.silver_assembly_summary import load_cart_alias_map

logger = logging.getLogger("silver_cart_alarms")

REQUIRED_COLUMNS = {
    "alarm_time",
    "equipment",
    "alarm_code",
    "alarm_text",
}

# Fixed domain mapping (DOMAIN_NOTES §10) — not a numeric threshold
ALARM_GROUP_BY_CODE = {
    "A-101": "supply",
    "A-990": "supply",
    "A-205": "leak_or_stability",
    "A-210": "leak_or_stability",
}

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw historian/cart_alarms table contains all required columns.
# WHY: Never guess column meanings on an unknown schema — raise loudly so the runner holds the file.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown cart_alarms schema; missing columns: {sorted(missing)}")


# WHAT: Normalize raw text so cart alias lookups ignore extra spaces and letter case.
def _normalize_alias(value):
    return str(value).strip().upper()


# WHAT: Strip spaces from raw text and turn "" or "-" into None.
def _clean_text(value):
    if pd.isna(value):
        return None
    text = str(value).strip()
    if text in ("", "-"):
        return None
    return text


# WHAT: Add a rejected raw row plus audit metadata to the quarantine list.
def _quarantine_row(quarantine_rows, raw_dict, reason, rule_id, row_idx):
    q_row = dict(raw_dict)
    q_row["reason"] = reason
    q_row["rule_id"] = rule_id
    q_row["row_number"] = row_idx
    quarantine_rows.append(q_row)


# WHAT: Clean one raw historian/cart_alarms DataFrame into (clean_df, quarantine_df).
# WHY: Standardizes cart IDs, UTC times, and domain alarm groups while keeping unknown alarm codes.
def clean_cart_alarms(raw_df, cart_map=None):
    validate_schema(raw_df.columns)

    if cart_map is None:
        cart_map = load_cart_alias_map()

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2 & 3: Strip spaces and map equipment spelling to canonical equipment_id
        raw_equipment = _clean_text(raw_dict.get("equipment"))
        equipment_id = None
        if raw_equipment is not None:
            equipment_id = cart_map.get(_normalize_alias(raw_equipment))

        if equipment_id is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                f"unknown equipment: {raw_equipment}",
                "CAL-EQ-UNKNOWN",
                row_idx,
            )
            continue

        # Step 4: Parse alarm_time to UTC timestamp
        raw_ts = _clean_text(raw_dict.get("alarm_time"))
        if raw_ts is None:
            alarm_time_utc = pd.NaT
        else:
            alarm_time_utc = pd.to_datetime(raw_ts, utc=True, errors="coerce")

        if pd.isna(alarm_time_utc):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse timestamp",
                "CAL-PARSE-TS",
                row_idx,
            )
            continue

        # Step 5: Keep alarm_code and alarm_text as text; warn (do not drop) on new alarm codes
        alarm_code = _clean_text(raw_dict.get("alarm_code"))
        alarm_text = _clean_text(raw_dict.get("alarm_text"))

        if alarm_code is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "missing alarm_code",
                "CAL-NO-CODE",
                row_idx,
            )
            continue

        # Step 6: Domain alarm group ("supply", "leak_or_stability", or "unknown")
        alarm_group = ALARM_GROUP_BY_CODE.get(alarm_code)
        if alarm_group is None:
            logger.warning("new alarm code: %s (%s)", alarm_code, alarm_text)
            alarm_group = "unknown"

        out_row = {
            "equipment_id": equipment_id,
            "alarm_time_utc": alarm_time_utc,
            "alarm_code": alarm_code,
            "alarm_text": alarm_text,
            "alarm_group": alarm_group,
        }

        # Step 7: Carry Bronze lineage columns through when present
        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    clean_df = pd.DataFrame(clean_rows)
    quarantine_df = pd.DataFrame(quarantine_rows)
    return clean_df, quarantine_df


# WHAT: Deduplicate (upsert) cleaned cart_alarms on (equipment_id, alarm_time_utc, alarm_code).
# WHY: Winner = highest version, then latest drop_date.
def dedupe_cart_alarms(clean_df):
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
        by=["equipment_id", "alarm_time_utc", "alarm_code", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["equipment_id", "alarm_time_utc", "alarm_code"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count
