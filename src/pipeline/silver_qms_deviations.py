# WHAT: Clean and deduplicate qms/deviations into Silver current + _history tables (D-017).
# WHY: Deviations are the quality record of each failure. Each one arrives twice: "Open" (1-5 days after it
#      was opened, with an initial assessment that is often wrong) and "Closed" (with the confirmed root cause).
#      An "as of" investigation must only see what had arrived by then, so every version is kept in _history.
#
# FLOW (Silver qms_deviations Checklist):
# 1. Check required columns exist; missing -> raise ValueError (the runner holds the file).
# 2. Strip spaces; "" and "-" = missing. Missing deviation_id -> quarantine "QMS-NO-ID".
# 3. Parse opened_at, closed_at, record_updated_at as UTC. Unparseable -> quarantine "QMS-PARSE-TS".
#    closed_at earlier than opened_at -> quarantine "QMS-CLOSED-BEFORE-OPEN".
# 4. line must be LINE-A / LINE-B / LINE-C, otherwise quarantine "QMS-LINE".
# 5. equipment may be blank (26 rows). If given, map to equipment_id with load_cart_alias_map();
#    unknown -> quarantine "QMS-EQ-UNKNOWN". Keep equipment_raw.
# 6. batch_id may be blank (18 rows): keep as missing. initial_assessment and root_cause: keep text as is.
# 7. available_from = arrival time of the file (same rule as cmms_work_orders).
# 8. Keep lineage columns and return (clean_df, quarantine_df).
# 9. Dedupe (current table) on deviation_id: Closed > Open -> latest record_updated_at -> version -> drop_date.
# 10. History table: keep every version (deviation_id + status), sorted by available_from.

import pandas as pd

from src.pipeline.silver_assembly_summary import load_cart_alias_map

REQUIRED_COLUMNS = {
    "deviation_id",
    "opened_at",
    "line",
    "batch_id",
    "equipment",
    "category",
    "short_description",
    "initial_assessment",
    "status",
    "root_cause",
    "closed_at",
    "record_updated_at",
}

VALID_LINES = {"LINE-A", "LINE-B", "LINE-C"}

STATUS_RANK = {
    "Open": 1,
    "Closed": 2,
}

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw qms/deviations table contains all required columns.
# WHY: Never guess column meanings on an unknown schema; raise so the runner holds the file.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown qms_deviations schema; missing columns: {sorted(missing)}")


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


# WHAT: Parse one UTC timestamp text. Returns (timestamp_or_NaT, failed).
# WHY: A blank value is allowed (e.g. closed_at on an Open row); only non-blank text that cannot be read fails.
def _parse_utc(value):
    text = _clean_text(value)
    if text is None:
        return pd.NaT, False
    ts = pd.to_datetime(text, utc=True, errors="coerce")
    if pd.isna(ts):
        return pd.NaT, True
    return ts, False


# WHAT: Clean one raw qms/deviations DataFrame into (clean_df, quarantine_df).
def clean_qms_deviations(raw_df, cart_map=None):
    validate_schema(raw_df.columns)

    if cart_map is None:
        cart_map = load_cart_alias_map()

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2: deviation_id is the business key
        deviation_id = _clean_text(raw_dict.get("deviation_id"))
        if deviation_id is None:
            _quarantine_row(quarantine_rows, raw_dict, "missing deviation_id", "QMS-NO-ID", row_idx)
            continue

        # Step 3: Parse UTC timestamps
        opened_at_utc, open_fail = _parse_utc(raw_dict.get("opened_at"))
        closed_at_utc, close_fail = _parse_utc(raw_dict.get("closed_at"))
        updated_at_utc, upd_fail = _parse_utc(raw_dict.get("record_updated_at"))

        if open_fail or close_fail or upd_fail or pd.isna(opened_at_utc):
            _quarantine_row(quarantine_rows, raw_dict, "cannot parse timestamp", "QMS-PARSE-TS", row_idx)
            continue

        if not pd.isna(closed_at_utc) and closed_at_utc < opened_at_utc:
            _quarantine_row(
                quarantine_rows, raw_dict, "closed_at before opened_at", "QMS-CLOSED-BEFORE-OPEN", row_idx
            )
            continue

        # Step 4: line must be one of the 3 known lines
        line = _clean_text(raw_dict.get("line"))
        if line is not None:
            line = line.upper()
        if line not in VALID_LINES:
            _quarantine_row(quarantine_rows, raw_dict, f"unknown line: {line}", "QMS-LINE", row_idx)
            continue

        # Step 5: equipment is optional; if given it must map to a known cart
        equipment_raw = _clean_text(raw_dict.get("equipment"))
        equipment_id = None
        if equipment_raw is not None:
            equipment_id = cart_map.get(equipment_raw.upper())
            if equipment_id is None:
                _quarantine_row(
                    quarantine_rows, raw_dict, f"unknown equipment: {equipment_raw}", "QMS-EQ-UNKNOWN", row_idx
                )
                continue

        # Step 7: available_from = arrival time (ingested_at -> drop_date UTC -> record_updated_at fallback)
        available_from = pd.NaT
        if raw_dict.get("ingested_at"):
            available_from = pd.to_datetime(raw_dict["ingested_at"], utc=True, errors="coerce")
        if pd.isna(available_from) and raw_dict.get("drop_date"):
            available_from = pd.to_datetime(raw_dict["drop_date"], utc=True, errors="coerce")
        if pd.isna(available_from):
            available_from = updated_at_utc

        out_row = {
            "deviation_id": deviation_id,
            "opened_at_utc": opened_at_utc,
            "line": line,
            "batch_id": _clean_text(raw_dict.get("batch_id")),
            "equipment_raw": equipment_raw,
            "equipment_id": equipment_id,
            "category": _clean_text(raw_dict.get("category")),
            "short_description": _clean_text(raw_dict.get("short_description")),
            "initial_assessment": _clean_text(raw_dict.get("initial_assessment")),
            "status": _clean_text(raw_dict.get("status")),
            "root_cause": _clean_text(raw_dict.get("root_cause")),
            "closed_at_utc": closed_at_utc,
            "record_updated_at_utc": updated_at_utc,
            "available_from": available_from,
        }

        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    return pd.DataFrame(clean_rows), pd.DataFrame(quarantine_rows)


# WHAT: Deduplicate (upsert) qms_deviations current table on deviation_id.
# WHY: Winner = Closed over Open -> latest record_updated_at -> highest version -> latest drop_date.
def dedupe_qms_deviations(clean_df):
    if clean_df.empty:
        return clean_df.copy(), 0

    df = clean_df.copy()
    df["_status_rank"] = df["status"].map(STATUS_RANK).fillna(0)
    if "version" in df.columns:
        df["_sort_version"] = pd.to_numeric(df["version"], errors="coerce").fillna(1)
    else:
        df["_sort_version"] = 1
    if "drop_date" in df.columns:
        df["_sort_drop_date"] = df["drop_date"].astype(str)
    else:
        df["_sort_drop_date"] = ""

    df = df.sort_values(
        by=["deviation_id", "_status_rank", "record_updated_at_utc", "_sort_version", "_sort_drop_date"],
        na_position="first",
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["deviation_id"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_status_rank", "_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count


# WHAT: Build qms_deviations_history (D-017): every distinct (deviation_id, status), sorted by available_from.
# WHY: An "as of" query needs the Open version (initial assessment) before the Closed version arrived.
def build_qms_history(clean_df):
    if clean_df.empty:
        return clean_df.copy()
    history = clean_df.drop_duplicates(subset=["deviation_id", "status"], keep="last")
    return history.sort_values(by=["deviation_id", "available_from"], kind="stable").reset_index(drop=True)
