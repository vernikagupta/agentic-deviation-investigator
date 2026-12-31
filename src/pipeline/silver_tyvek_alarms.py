# WHAT: Clean and deduplicate line/tyvek_removal_alarms into Silver.
# WHY: Tyvek removal robot alarms (lid not removed, liner tear, low cup vacuum) cause stops and downtime.
#      The source puts code and text in one field ("TRR-101 LID_NOT_REMOVED") and writes the line as "A",
#      while MES writes "LINE-A". Silver splits the field and uses the MES line form so tables line up.
#
# FLOW (Silver line_tyvek_removal_alarms Checklist):
# 1. Check required columns exist; missing -> raise ValueError.
# 2. Strip spaces; "" and "-" = missing.
# 3. alarm_time -> UTC alarm_time_utc. Fails -> quarantine "TRR-PARSE-TS".
# 4. line "A" -> "LINE-A". Unknown line -> quarantine "TRR-LINE".
#    robot_id must belong to that line (TRR-A on LINE-A), otherwise quarantine "TRR-LINE-ROBOT".
# 5. Split alarm_code "TRR-101 LID_NOT_REMOVED" -> alarm_code "TRR-101", alarm_text "LID_NOT_REMOVED".
#    Missing -> quarantine "TRR-NO-CODE". A code not in the known 3 is KEPT with a WARNING.
# 6. cleared_after_min -> float. Fails -> quarantine "TRR-PARSE-NUM".
# 7. Keep batch_id and tub_id as text. Keep lineage columns. Return (clean_df, quarantine_df).
# 8. Dedupe on (robot_id, alarm_time_utc, tub_id, alarm_code): two tubs can alarm in the same second.

import logging

import pandas as pd

logger = logging.getLogger("silver_tyvek_alarms")

REQUIRED_COLUMNS = {
    "alarm_time",
    "line",
    "robot_id",
    "batch_id",
    "tub_id",
    "alarm_code",
    "cleared_after_min",
}

LINE_LETTERS = {"A", "B", "C"}
KNOWN_CODES = {"TRR-101", "TRR-102", "TRR-103"}
KEY_COLS = ["robot_id", "alarm_time_utc", "tub_id", "alarm_code"]

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw table contains all required columns.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown tyvek_removal_alarms schema; missing columns: {sorted(missing)}")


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


# WHAT: Clean one raw line/tyvek_removal_alarms DataFrame into (clean_df, quarantine_df).
def clean_tyvek_alarms(raw_df):
    validate_schema(raw_df.columns)

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 3: Parse alarm time as UTC
        raw_ts = _clean_text(raw_dict.get("alarm_time"))
        alarm_time_utc = pd.NaT
        if raw_ts is not None:
            alarm_time_utc = pd.to_datetime(raw_ts, utc=True, errors="coerce")
        if pd.isna(alarm_time_utc):
            _quarantine_row(quarantine_rows, raw_dict, "cannot parse timestamp", "TRR-PARSE-TS", row_idx)
            continue

        # Step 4: Line letter -> MES form, and robot must belong to that line
        letter = _clean_text(raw_dict.get("line"))
        if letter is not None:
            letter = letter.upper()
        if letter not in LINE_LETTERS:
            _quarantine_row(quarantine_rows, raw_dict, f"unknown line: {letter}", "TRR-LINE", row_idx)
            continue
        line = "LINE-" + letter

        robot_id = _clean_text(raw_dict.get("robot_id"))
        if robot_id is None or robot_id.upper() != "TRR-" + letter:
            _quarantine_row(
                quarantine_rows, raw_dict, f"robot {robot_id} does not belong to {line}", "TRR-LINE-ROBOT", row_idx
            )
            continue

        # Step 5: Split "TRR-101 LID_NOT_REMOVED" into code and text
        raw_code = _clean_text(raw_dict.get("alarm_code"))
        if raw_code is None:
            _quarantine_row(quarantine_rows, raw_dict, "missing alarm_code", "TRR-NO-CODE", row_idx)
            continue
        parts = raw_code.split(" ", 1)
        alarm_code = parts[0]
        alarm_text = None
        if len(parts) > 1:
            alarm_text = parts[1].strip()
        if alarm_code not in KNOWN_CODES:
            logger.warning("new Tyvek alarm code: %s", raw_code)

        # Step 6: Minutes until the alarm was cleared
        cleared_after_min = pd.to_numeric(_clean_text(raw_dict.get("cleared_after_min")), errors="coerce")
        if pd.isna(cleared_after_min):
            _quarantine_row(quarantine_rows, raw_dict, "cannot parse cleared_after_min", "TRR-PARSE-NUM", row_idx)
            continue

        out_row = {
            "robot_id": robot_id.upper(),
            "line": line,
            "alarm_time_utc": alarm_time_utc,
            "batch_id": _clean_text(raw_dict.get("batch_id")),
            "tub_id": _clean_text(raw_dict.get("tub_id")),
            "alarm_code": alarm_code,
            "alarm_text": alarm_text,
            "cleared_after_min": float(cleared_after_min),
        }

        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    return pd.DataFrame(clean_rows), pd.DataFrame(quarantine_rows)


# WHAT: Deduplicate (upsert) on (robot_id, alarm_time_utc, tub_id, alarm_code).
# WHY: Winner = highest version, then latest drop_date.
def dedupe_tyvek_alarms(clean_df):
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
