# WHAT: Clean and deduplicate erp/material_movements into Silver.
# WHY: ERP is the only link between a batch and its filter lot (genealogy / GMP traceability).
#      Silver keeps ALL postings including 262 reversals — netting (261 minus 262) happens in Gold.
#
# FLOW (Silver erp_material_movements Checklist):
# 1. Check required columns exist; missing any -> raise ValueError so the runner holds the file.
# 2. Strip spaces from text columns. Treat "" and "-" as missing.
# 3. Keep document_no, process_order, batch_id as text. Missing document_no or batch_id -> quarantine "ERP-NO-ID".
# 4. movement_type must be "261" (issue) or "262" (reversal). Other -> quarantine "ERP-MOVE-TYPE".
# 5. Convert quantity to int (fails -> "ERP-PARSE-NUM"). For material FLT-CAP-0.2PES: 261 must be 1
#    and 262 must be -1; otherwise quarantine "unexpected quantity", rule_id "ERP-QTY".
# 6. Parse posting_date to date only -> posting_date_local (IST local date, NO UTC conversion).
#    Fails -> quarantine "ERP-PARSE-DATE".
# 7. Keep vendor_lot as exact text (preserve "Y2" suffixes). Blank lot is NOT quarantined:
#    set vendor_lot=None and vendor_lot_known=False (otherwise True).
# 8. For filter rows with a lot: VL1- must match V-FLT-01, VL2- must match V-FLT-02.
#    Mismatch -> quarantine "lot/vendor mismatch", rule_id "ERP-LOT-VENDOR".
# 9. Keep ALL rows including 262 reversals (no netting in Silver).
# 10. Keep Bronze lineage columns and return (clean_df, quarantine_df).
# 11. Deduplicate on document_no (winner: highest version -> latest drop_date).
# 12. Run-level warning check: every 262 should have an earlier 261 with the same batch_id + vendor_lot.

import logging

import pandas as pd

logger = logging.getLogger("silver_erp_movements")

REQUIRED_COLUMNS = {
    "document_no",
    "process_order",
    "batch_id",
    "material_code",
    "material_text",
    "movement_type",
    "quantity",
    "vendor_code",
    "vendor_name",
    "vendor_lot",
    "step_text",
    "posting_date",
}

VALID_MOVEMENT_TYPES = {"261", "262"}
FILTER_MATERIAL_CODE = "FLT-CAP-0.2PES"

EXPECTED_VENDOR_BY_PREFIX = {
    "VL1-": "V-FLT-01",
    "VL2-": "V-FLT-02",
}

LINEAGE_COLUMNS = ["drop_date", "version", "source_file", "ingested_at"]


# WHAT: Verify the raw erp/material_movements table contains all required columns.
# WHY: Never guess column meanings on an unknown schema — raise loudly so the runner holds the file.
def validate_schema(columns):
    missing = REQUIRED_COLUMNS - set(columns)
    if missing:
        raise ValueError(f"Unknown erp_material_movements schema; missing columns: {sorted(missing)}")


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


# WHAT: Check that a filter vendor_lot prefix (VL1- or VL2-) matches the vendor_code (V-FLT-01 or V-FLT-02).
# WHY: Always true in clean data (DATA_FINDINGS #11); mismatch indicates a bad posting or vendor error.
def _lot_matches_vendor(vendor_lot, vendor_code):
    for prefix, expected_vendor in EXPECTED_VENDOR_BY_PREFIX.items():
        if vendor_lot.startswith(prefix):
            return vendor_code == expected_vendor
    return False


# WHAT: Clean one raw erp/material_movements DataFrame into (clean_df, quarantine_df).
# WHY: Validates IDs, movement types, filter quantities, local dates, and lot/vendor pairing without netting.
def clean_erp_movements(raw_df):
    validate_schema(raw_df.columns)

    clean_rows = []
    quarantine_rows = []

    for row_idx, raw_row in raw_df.iterrows():
        raw_dict = raw_row.to_dict()

        # Step 2: Strip spaces and treat "" / "-" as missing
        document_no = _clean_text(raw_dict.get("document_no"))
        process_order = _clean_text(raw_dict.get("process_order"))
        batch_id = _clean_text(raw_dict.get("batch_id"))
        material_code = _clean_text(raw_dict.get("material_code"))
        material_text = _clean_text(raw_dict.get("material_text"))
        movement_type = _clean_text(raw_dict.get("movement_type"))
        vendor_code = _clean_text(raw_dict.get("vendor_code"))
        vendor_name = _clean_text(raw_dict.get("vendor_name"))
        vendor_lot = _clean_text(raw_dict.get("vendor_lot"))
        step_text = _clean_text(raw_dict.get("step_text"))

        # Step 3: Missing document_no or batch_id -> quarantine
        if document_no is None or batch_id is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "missing document_no or batch_id",
                "ERP-NO-ID",
                row_idx,
            )
            continue

        # Step 4: movement_type must be "261" or "262"
        if movement_type not in VALID_MOVEMENT_TYPES:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                f"invalid movement_type: {movement_type}",
                "ERP-MOVE-TYPE",
                row_idx,
            )
            continue

        # Step 5: Convert quantity to int; check filter quantity rules
        raw_qty = _clean_text(raw_dict.get("quantity"))
        try:
            quantity = int(float(raw_qty)) if raw_qty is not None else None
        except (ValueError, TypeError):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse quantity",
                "ERP-PARSE-NUM",
                row_idx,
            )
            continue

        if quantity is None:
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse quantity",
                "ERP-PARSE-NUM",
                row_idx,
            )
            continue

        if material_code == FILTER_MATERIAL_CODE:
            expected_qty = 1 if movement_type == "261" else -1
            if quantity != expected_qty:
                _quarantine_row(
                    quarantine_rows,
                    raw_dict,
                    "unexpected quantity",
                    "ERP-QTY",
                    row_idx,
                )
                continue

        # Step 6: Parse posting_date to local date ONLY (IST date with no time — never convert to UTC)
        raw_date = _clean_text(raw_dict.get("posting_date"))
        if raw_date is None:
            parsed_ts = pd.NaT
        else:
            parsed_ts = pd.to_datetime(raw_date, errors="coerce")

        if pd.isna(parsed_ts):
            _quarantine_row(
                quarantine_rows,
                raw_dict,
                "cannot parse posting_date",
                "ERP-PARSE-DATE",
                row_idx,
            )
            continue

        posting_date_local = parsed_ts.date()

        # Step 7: Keep blank vendor_lot (do NOT quarantine) and flag vendor_lot_known
        vendor_lot_known = vendor_lot is not None

        # Step 8: For filter rows with a lot, check VL1-/VL2- matches V-FLT-01/V-FLT-02
        if material_code == FILTER_MATERIAL_CODE and vendor_lot_known:
            if not vendor_code or not _lot_matches_vendor(vendor_lot, vendor_code):
                _quarantine_row(
                    quarantine_rows,
                    raw_dict,
                    "lot/vendor mismatch",
                    "ERP-LOT-VENDOR",
                    row_idx,
                )
                continue

        # Step 9: Keep ALL rows including 262 reversals (netting happens in Gold)
        out_row = {
            "document_no": document_no,
            "process_order": process_order,
            "batch_id": batch_id,
            "material_code": material_code,
            "material_text": material_text,
            "movement_type": movement_type,
            "quantity": quantity,
            "vendor_code": vendor_code,
            "vendor_name": vendor_name,
            "vendor_lot": vendor_lot,
            "vendor_lot_known": vendor_lot_known,
            "step_text": step_text,
            "posting_date_local": posting_date_local,
        }

        # Step 10: Carry Bronze lineage columns through when present
        for col in LINEAGE_COLUMNS:
            if col in raw_dict:
                out_row[col] = raw_dict[col]

        clean_rows.append(out_row)

    clean_df = pd.DataFrame(clean_rows)
    quarantine_df = pd.DataFrame(quarantine_rows)
    return clean_df, quarantine_df


# WHAT: Deduplicate (upsert) cleaned erp_material_movements on document_no.
# WHY: Each ERP posting document is immutable; winner = highest version, then latest drop_date.
def dedupe_erp_movements(clean_df):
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
        by=["document_no", "_sort_version", "_sort_drop_date"],
        kind="stable",
    )
    before_count = len(df)
    df = df.drop_duplicates(subset=["document_no"], keep="last")
    merged_count = before_count - len(df)

    df = df.drop(columns=["_sort_version", "_sort_drop_date"]).reset_index(drop=True)
    return df, merged_count


# WHAT: Warn if any 262 reversal lacks an earlier 261 issue with the same batch_id and vendor_lot.
# WHY: Run-level warning (NOT a gate failure) so engineers notice orphan reversals without blocking the table.
def check_unmatched_reversals(df):
    if df.empty:
        return []

    issues = df[df["movement_type"] == "261"]
    reversals = df[df["movement_type"] == "262"]

    unmatched = []
    for _, rev in reversals.iterrows():
        rev_batch = rev["batch_id"]
        rev_lot = rev["vendor_lot"]
        rev_date = rev["posting_date_local"]

        matches = issues[
            (issues["batch_id"] == rev_batch)
            & (issues["vendor_lot"] == rev_lot)
            & (issues["posting_date_local"] <= rev_date)
        ]
        if matches.empty:
            unmatched.append(rev["document_no"])

    if unmatched:
        logger.warning(
            "UNMATCHED ERP REVERSALS (262 without earlier 261 for same batch_id + vendor_lot): %s",
            unmatched,
        )

    # Warning only — always return empty list so build_silver does not fail the table gate
    return []
