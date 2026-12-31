# WHAT: Clean and deduplicate cmms/work_orders into Silver current + _history tables (D-017).
# WHY: CMMS work orders confirm root causes of equipment issues. Each WO arrives twice (WAPPR, then COMP),
#      times are IST (UTC+5:30) in 2 date formats, legacy cart locations appear before Aug 2025,
#      notes are HTML, and failurecode exists only from Feb 2026.
#
# FLOW (Silver cmms_work_orders Checklist):
# 1. Check required columns exist (failurecode is OPTIONAL -> add as missing if absent).
# 2. Strip spaces; "" and "-" = missing. Missing wonum -> quarantine "WO-NO-ID".
# 3. Parse createdate, actfinish, statusdate (both "YYYY-MM-DD HH:MM:SS" and "DD/MM/YYYY HH:MM AM/PM",
#    day first) as IST local time and convert to UTC (-5:30).
#    Truncated statusdate like "11:33.0" -> missing + statusdate_truncated=True (do NOT quarantine).
#    Any other unparseable date -> quarantine "WO-PARSE-DATE".
# 4. Rewrite legacy cart location "PLT1-L<X>-FITC-0<n>" -> "PLT1-L<X>-FITC<n>", then map to
#    equipment_id via equipment_master.csv cmms_location. Unknown -> quarantine "WO-LOC-UNKNOWN".
# 5. Keep raw longdescription; add notes_text with HTML tags removed and spaces collapsed (no abbrev expansion).
# 6. Keep worktype (including "SA"), status, and optional failurecode as-is.
# 7. available_from = arrival time of file (ingested_at -> drop_date UTC -> createdate_utc fallback).
# 8. Keep lineage columns and return (clean_df, quarantine_df).
# 9. Dedupe (current table) on wonum: COMP > WAPPR -> latest statusdate_utc -> highest version -> latest drop_date.
# 10. History table: keep every version (wonum + status), sorted by available_from.

import html
from pathlib import Path
import re

import pandas as pd

EQUIPMENT_MASTER_PATH = Path("data/reference/equipment_master.csv")

REQUIRED_COLUMNS = {
    "wonum",
    "location",
    "worktype",
    "createdate",
    "description",
    "siteid",
    "status",
    "actfinish",
    "statusdate",
    "longdescription",
}

IST_OFFSET = pd.Timedelta(hours=5, minutes=30)
LEGACY_LOC_PATTERN = re.compile(r"^(PLT1-L[A-Z]-FITC)-0(\d)$", re.IGNORECASE)
TRUNCATED_TIME_PATTERN = re.compile(r"^\d{1,2}:\d{2}(\.\d+)?$")
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")

STATUS_RANK = {
    "WAPPR": 1,
    "COMP": 2,
}

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify all required CMMS columns are present (failurecode is optional).
# WHY: failurecode was added in Feb 2026; older files legitimately omit it.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown cmms_work_orders schema; missing columns: {sorted(missing)}")


# WHAT: Build a lookup dict mapping cmms_location -> equipment_id from equipment_master.csv.
def load_cmms_location_map(equipment_master_path=EQUIPMENT_MASTER_PATH):
    master = pd.read_csv(equipment_master_path, dtype=str)
    loc_map = {}
    for _, row in master.iterrows():
        cmms_loc = row.get("cmms_location")
        eq_id = row.get("equipment_id")
        if pd.notna(cmms_loc) and pd.notna(eq_id):
            loc_map[str(cmms_loc).strip().upper()] = str(eq_id).strip()
    return loc_map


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


# WHAT: Parse an IST local timestamp in either ISO or day-first AM/PM format and convert to UTC.
# WHY: CMMS exports IST (UTC+5:30) in two formats; subtracting 5:30 aligns work orders with UTC cart tests.
def parse_ist_to_utc(value):
    text = _clean_text(value)
    if text is None:
        return pd.NaT, False, False  # (utc_ts, is_truncated, parse_failed)

    if TRUNCATED_TIME_PATTERN.match(text):
        return pd.NaT, True, False

    parsed = pd.NaT
    # Format 1: ISO "2025-11-15 01:37:00"
    try:
        parsed = pd.Timestamp(text)
        # If the string is DD/MM/YYYY..., pandas.Timestamp may misread day/month — re-parse explicitly below
        if "/" in text:
            parsed = pd.NaT
    except (ValueError, TypeError):
        parsed = pd.NaT

    # Format 2: day-first "15/11/2025 01:37 AM" or "22/10/2024 08:47 PM"
    if pd.isna(parsed) and "/" in text:
        for fmt in ("%d/%m/%Y %I:%M %p", "%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
            try:
                parsed = pd.to_datetime(text, format=fmt)
                break
            except (ValueError, TypeError):
                continue

    if pd.isna(parsed):
        return pd.NaT, False, True

    # Convert IST local time -> UTC by subtracting 5h 30m and attaching UTC timezone
    utc_ts = (parsed - IST_OFFSET).tz_localize("UTC")
    return utc_ts, False, False


# WHAT: Normalize legacy cart location names (e.g. "PLT1-LB-FITC-02" -> "PLT1-LB-FITC2").
def normalize_cmms_location(location_raw):
    upper = location_raw.strip().upper()
    match = LEGACY_LOC_PATTERN.match(upper)
    if match:
        return f"{match.group(1)}{match.group(2)}"
    return upper


# WHAT: Strip HTML tags, decode HTML entities, and collapse whitespace without expanding abbreviations.
def strip_html_notes(raw_html):
    text = _clean_text(raw_html)
    if text is None:
        return None
    no_tags = HTML_TAG_PATTERN.sub(" ", text)
    unescaped = html.unescape(no_tags)
    collapsed = re.sub(r"\s+", " ", unescaped).strip()
    return collapsed if collapsed else None


# WHAT: Clean one raw cmms/work_orders DataFrame into (clean_df, quarantine_df).
def clean_cmms_work_orders(raw_df, loc_map=None):
    validate_schema(raw_df.columns)

    if loc_map is None:
        loc_map = load_cmms_location_map()

    has_failurecode_col = "failurecode" in raw_df.columns
    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        wonum = _clean_text(raw_dict.get("wonum"))
        if wonum is None:
            _quarantine_row(quarantine_rows, raw_dict, "missing wonum", "WO-NO-ID", row_idx)
            continue

        # Step 3: Parse IST timestamps -> UTC
        createdate_utc, _, create_fail = parse_ist_to_utc(raw_dict.get("createdate"))
        actfinish_utc, _, finish_fail = parse_ist_to_utc(raw_dict.get("actfinish"))
        statusdate_utc, statusdate_truncated, status_fail = parse_ist_to_utc(raw_dict.get("statusdate"))

        if create_fail or finish_fail or status_fail:
            _quarantine_row(quarantine_rows, raw_dict, "cannot parse date", "WO-PARSE-DATE", row_idx)
            continue

        # Step 4: Normalize legacy cart location and map to equipment_id
        location_raw = _clean_text(raw_dict.get("location"))
        equipment_id = None
        if location_raw is not None:
            normalized_loc = normalize_cmms_location(location_raw)
            equipment_id = loc_map.get(normalized_loc)

        if equipment_id is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                f"unknown location: {location_raw}",
                "WO-LOC-UNKNOWN",
                row_idx,
            )
            continue

        # Step 5: Keep raw HTML note and add cleaned notes_text
        longdescription_raw = raw_dict.get("longdescription")
        if pd.isna(longdescription_raw) or str(longdescription_raw).strip() == "":
            longdescription = None
        else:
            longdescription = str(longdescription_raw)
        notes_text = strip_html_notes(longdescription)

        # Step 6: Optional failurecode (missing before Feb 2026 = "not recorded")
        failurecode = _clean_text(raw_dict.get("failurecode")) if has_failurecode_col else None

        # Step 7: available_from = arrival time (ingested_at -> drop_date UTC -> createdate_utc fallback)
        available_from = pd.NaT
        if raw_dict.get("ingested_at"):
            available_from = pd.to_datetime(raw_dict["ingested_at"], utc=True, errors="coerce")
        if pd.isna(available_from) and raw_dict.get("drop_date"):
            available_from = pd.to_datetime(raw_dict["drop_date"], utc=True, errors="coerce")
        if pd.isna(available_from):
            available_from = createdate_utc

        out_row = {
            "wonum": wonum,
            "location_raw": location_raw,
            "equipment_id": equipment_id,
            "worktype": _clean_text(raw_dict.get("worktype")),
            "createdate_utc": createdate_utc,
            "description": _clean_text(raw_dict.get("description")),
            "siteid": _clean_text(raw_dict.get("siteid")),
            "status": _clean_text(raw_dict.get("status")),
            "actfinish_utc": actfinish_utc,
            "statusdate_utc": statusdate_utc,
            "statusdate_truncated": statusdate_truncated,
            "longdescription": longdescription,
            "notes_text": notes_text,
            "failurecode": failurecode,
            "available_from": available_from,
        }

        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    return pd.DataFrame(clean_rows), pd.DataFrame(quarantine_rows)


# WHAT: Deduplicate (upsert) cmms_work_orders current table on wonum.
# WHY: Winner = COMP over WAPPR -> latest statusdate_utc -> highest version -> latest drop_date.
def dedupe_cmms_work_orders(clean_df):
    if clean_df.empty:
        return clean_df.copy(), 0

    df = clean_df.copy()
    df["_status_rank"] = df["status"].map(STATUS_RANK).fillna(0)
    df["_sort_version"] = pd.to_numeric(df["version"], errors="coerce").fillna(1) if "version" in df.columns else 1
    df["_sort_drop_date"] = df["drop_date"].astype(str) if "drop_date" in df.columns else ""

    df = df.sort_values(
        by=["wonum", "_status_rank", "statusdate_utc", "_sort_version", "_sort_drop_date"],
        na_position="first",
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["wonum"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_status_rank", "_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count


# WHAT: Build cmms_work_orders_history (D-017) keeping every distinct (wonum, status) sorted by available_from.
def build_cmms_history(clean_df):
    if clean_df.empty:
        return clean_df.copy()
    history = clean_df.drop_duplicates(subset=["wonum", "status"], keep="last")
    return history.sort_values(by=["wonum", "available_from"], kind="stable").reset_index(drop=True)
