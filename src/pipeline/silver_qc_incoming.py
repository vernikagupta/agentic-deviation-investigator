# WHAT: Clean and deduplicate qc/incoming_inspection into Silver.
# WHY: Turns raw incoming filter-lot QC inspection records into one trusted table keyed by vendor_lot
#      (the ID other systems use), verifying lot/vendor consistency and alerting on non-RELEASED lots.
#      No pass/fail flag for the 3.2 bar bubble point limit — that is a Gold business rule.
#
# FLOW (Silver qc_incoming_inspection Checklist):
# 1. Check required columns exist (inspection_id, material_code, vendor_code, vendor_lot, received_date,
#    coa_bubble_point_bar, coa_integrity_result, visual_inspection, disposition); missing -> raise ValueError.
# 2. Strip spaces from all text columns. Treat "" and "-" as missing.
# 3. Keep vendor_lot as exact text (do NOT remove "Y2" suffix, do NOT parse). Missing -> quarantine "QCI-NO-LOT".
# 4. Lot/vendor check: VL1- must match V-FLT-01, VL2- must match V-FLT-02.
#    Mismatch -> quarantine "lot/vendor mismatch: <lot> / <vendor>", rule_id "QCI-LOT-VENDOR".
# 5. Parse received_date to date only (no time). Fails -> quarantine "QCI-PARSE-DATE".
# 6. Parse coa_bubble_point_bar to float. Fails -> quarantine "QCI-PARSE-NUM".
# 7. Do NOT add a pass/fail column for the 3.2 bar limit (Gold rule).
# 8. Keep coa_integrity_result and disposition. If coa_integrity_result != "PASS" or disposition != "RELEASED",
#    KEEP the row (real data) and log ERROR "QC LOT NOT RELEASED: <vendor_lot> <disposition>".
# 9. Keep visual_inspection and inspection_id as text.
# 10. Keep Bronze lineage columns (drop_date, version, source_file, ingested_at).
# 11. Return (clean_df, quarantine_df); quarantined rows keep all raw columns + reason, rule_id, row_number.
# 12. Deduplicate on vendor_lot (winner: highest version -> latest drop_date) and check inspection_id is unique.

import logging

import pandas as pd

logger = logging.getLogger("silver_qc_incoming")

REQUIRED_COLUMNS = {
    "inspection_id",
    "material_code",
    "vendor_code",
    "vendor_lot",
    "received_date",
    "coa_bubble_point_bar",
    "coa_integrity_result",
    "visual_inspection",
    "disposition",
}

EXPECTED_VENDOR_BY_PREFIX = {
    "VL1-": "V-FLT-01",
    "VL2-": "V-FLT-02",
}

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw qc/incoming_inspection table contains all required columns.
# WHY: Never guess column meanings on an unknown schema — raise loudly so the runner holds the file.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown qc_incoming_inspection schema; missing columns: {sorted(missing)}")


# WHAT: Strip spaces from raw text and turn "" or "-" into None.
# WHY: Handles whitespace and missing-value placeholders consistently across columns.
def _clean_text(value):
    if pd.isna(value):
        return None
    text = str(value).strip()
    if text in ("", "-"):
        return None
    return text


# WHAT: Add a rejected raw row plus audit metadata to the quarantine list.
# WHY: Silver never silently drops bad rows; keeping raw columns lets engineers inspect the exact source value.
def _quarantine_row(quarantine_rows, raw_dict, reason, rule_id, row_idx):
    q_row = dict(raw_dict)
    q_row["reason"] = reason
    q_row["rule_id"] = rule_id
    q_row["row_number"] = row_idx
    quarantine_rows.append(q_row)


# WHAT: Check that a vendor_lot prefix (VL1- or VL2-) matches the vendor_code (V-FLT-01 or V-FLT-02).
# WHY: Always true in clean data (DATA_FINDINGS #7); a mismatch indicates a data entry or join error.
def _lot_matches_vendor(vendor_lot, vendor_code):
    for prefix, expected_vendor in EXPECTED_VENDOR_BY_PREFIX.items():
        if vendor_lot.startswith(prefix):
            return vendor_code == expected_vendor
    return False


# WHAT: Clean one raw qc/incoming_inspection DataFrame into (clean_df, quarantine_df).
# WHY: Enforces exact lot IDs, lot/vendor consistency, date/float types, and alerts on unreleased lots.
def clean_qc_incoming(raw_df):
    validate_schema(raw_df.columns)

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2: Strip spaces from text columns and turn "" / "-" into None
        inspection_id = _clean_text(raw_dict.get("inspection_id"))
        material_code = _clean_text(raw_dict.get("material_code"))
        vendor_code = _clean_text(raw_dict.get("vendor_code"))
        vendor_lot = _clean_text(raw_dict.get("vendor_lot"))
        coa_integrity_result = _clean_text(raw_dict.get("coa_integrity_result"))
        visual_inspection = _clean_text(raw_dict.get("visual_inspection"))
        disposition = _clean_text(raw_dict.get("disposition"))

        # Step 3: vendor_lot kept EXACTLY as text (do NOT strip "Y2"); missing -> quarantine
        if vendor_lot is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "missing vendor_lot",
                "QCI-NO-LOT",
                row_idx,
            )
            continue

        # Step 4: Lot/vendor check (VL1- = V-FLT-01, VL2- = V-FLT-02)
        if not vendor_code or not _lot_matches_vendor(vendor_lot, vendor_code):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                f"lot/vendor mismatch: {vendor_lot} / {vendor_code}",
                "QCI-LOT-VENDOR",
                row_idx,
            )
            continue

        # Step 5: Parse received_date to date only (no time component)
        raw_date = _clean_text(raw_dict.get("received_date"))
        if raw_date is None:
            parsed_ts = pd.NaT
        else:
            parsed_ts = pd.to_datetime(raw_date, errors="coerce")

        if pd.isna(parsed_ts):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse received_date",
                "QCI-PARSE-DATE",
                row_idx,
            )
            continue

        received_date = parsed_ts.date()

        # Step 6: Parse coa_bubble_point_bar to float
        raw_bp = _clean_text(raw_dict.get("coa_bubble_point_bar"))
        if raw_bp is None:
            bubble_point = None
        else:
            try:
                bubble_point = float(raw_bp)
            except (ValueError, TypeError):
                _quarantine_row(
                    quarantine_rows,
                    raw_dict,
                    "cannot parse bubble point",
                    "QCI-PARSE-NUM",
                    row_idx,
                )
                continue

        # Step 8: Alert loudly (ERROR) if lot did not pass CoA integrity or is not RELEASED — still KEEP row
        if coa_integrity_result != "PASS" or disposition != "RELEASED":
            logger.error("QC LOT NOT RELEASED: %s %s", vendor_lot, disposition)

        # Step 7 & 9: Build clean row (NO 3.2 bar pass/fail column; visual_inspection & inspection_id stay text)
        out_row = {
            "inspection_id": inspection_id,
            "material_code": material_code,
            "vendor_code": vendor_code,
            "vendor_lot": vendor_lot,
            "received_date": received_date,
            "coa_bubble_point_bar": bubble_point,
            "coa_integrity_result": coa_integrity_result,
            "visual_inspection": visual_inspection,
            "disposition": disposition,
        }

        # Step 10: Carry Bronze lineage columns through when present
        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    clean_df = pd.DataFrame(clean_rows)
    quarantine_df = pd.DataFrame(quarantine_rows)
    return clean_df, quarantine_df


# WHAT: Deduplicate (upsert) cleaned qc_incoming_inspection rows on vendor_lot.
# WHY: vendor_lot is the key other systems join on. Winner = highest version, then latest drop_date.
def dedupe_qc_incoming(clean_df):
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
        by=["vendor_lot", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["vendor_lot"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count


# WHAT: Verify inspection_id is unique across the deduped table (used as an extra gate check in build_silver.py).
# WHY: DATA_FINDINGS #4 — both vendor_lot and inspection_id must be unique.
def check_unique_inspection_id(df):
    if df.empty or "inspection_id" not in df.columns:
        return []
    dup_count = int(df["inspection_id"].duplicated().sum())
    if dup_count > 0:
        return ["duplicate inspection_id"]
    return []
