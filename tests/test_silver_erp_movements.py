# WHAT: Unit & acceptance tests for src/pipeline/silver_erp_movements.py.
# WHY: Proves schema validation, types, blank lot handling, Y2 preservation, lot/vendor check,
#      quantity & movement_type rules, 262 retention, unmatched reversal warning, v2 winner rule,
#      and full local dataset counts (5,622 rows, 0 quarantined, 1,212 unknown lots, 50 reversals).

import datetime as dt
from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_erp_movements import (
    check_unmatched_reversals,
    clean_erp_movements,
    dedupe_erp_movements,
)


def _make_row(
    document_no="DOC-001",
    batch_id="B001",
    material_code="FLT-CAP-0.2PES",
    movement_type="261",
    quantity="1",
    vendor_code="V-FLT-01",
    vendor_lot="VL1-0524",
    posting_date="2024-10-02",
    drop_date="2024-10-02",
    version="1",
):
    return {
        "document_no": document_no,
        "process_order": "PO-001",
        "batch_id": batch_id,
        "material_code": material_code,
        "material_text": "Filter capsule 0.2 um",
        "movement_type": movement_type,
        "quantity": quantity,
        "vendor_code": vendor_code,
        "vendor_name": "Vendor One",
        "vendor_lot": vendor_lot,
        "step_text": "Aseptic Filling - Main Isolator",
        "posting_date": posting_date,
        "drop_date": drop_date,
        "version": version,
    }


def test_missing_required_column_raises_value_error():
    bad_df = pd.DataFrame([{"document_no": "DOC-001", "batch_id": "B001"}])
    with pytest.raises(ValueError, match="Unknown erp_material_movements schema"):
        clean_erp_movements(bad_df)


def test_normal_filter_issue_types_and_local_date():
    raw = pd.DataFrame([_make_row()])
    clean_df, q_df = clean_erp_movements(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "quantity"] == 1
    assert isinstance(clean_df.loc[0, "posting_date_local"], dt.date)
    assert clean_df.loc[0, "posting_date_local"] == dt.date(2024, 10, 2)
    assert clean_df.loc[0, "vendor_lot_known"] == True  # noqa: E712


def test_blank_vendor_lot_is_kept_with_unknown_flag():
    raw = pd.DataFrame([_make_row(vendor_lot="")])
    clean_df, q_df = clean_erp_movements(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "vendor_lot"] is None
    assert clean_df.loc[0, "vendor_lot_known"] == False  # noqa: E712


def test_y2_lot_suffix_preserved():
    raw = pd.DataFrame([_make_row(vendor_lot=" VL1-0524Y2 ")])
    clean_df, q_df = clean_erp_movements(raw)

    assert len(q_df) == 0
    assert clean_df.loc[0, "vendor_lot"] == "VL1-0524Y2"


def test_lot_vendor_mismatch_is_quarantined():
    raw = pd.DataFrame([_make_row(vendor_code="V-FLT-01", vendor_lot="VL2-0524")])
    clean_df, q_df = clean_erp_movements(raw)

    assert len(clean_df) == 0
    assert len(q_df) == 1
    assert q_df.loc[0, "rule_id"] == "ERP-LOT-VENDOR"
    assert q_df.loc[0, "reason"] == "lot/vendor mismatch"


def test_bad_filter_quantity_and_bad_movement_type_are_quarantined():
    raw = pd.DataFrame([
        _make_row(document_no="DOC-1", movement_type="261", quantity="2"),
        _make_row(document_no="DOC-2", movement_type="999", quantity="1"),
    ])
    clean_df, q_df = clean_erp_movements(raw)

    assert len(clean_df) == 0
    assert len(q_df) == 2
    assert list(q_df["rule_id"]) == ["ERP-QTY", "ERP-MOVE-TYPE"]
    assert q_df.loc[0, "reason"] == "unexpected quantity"


def test_262_reversal_is_kept_not_netted():
    raw = pd.DataFrame([
        _make_row(document_no="DOC-1", movement_type="261", quantity="1", posting_date="2024-10-01"),
        _make_row(document_no="DOC-2", movement_type="262", quantity="-1", posting_date="2024-10-02"),
    ])
    clean_df, q_df = clean_erp_movements(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 2
    assert list(clean_df["movement_type"]) == ["261", "262"]
    assert list(clean_df["quantity"]) == [1, -1]


def test_unmatched_262_logs_warning_but_does_not_fail_gate(caplog):
    raw = pd.DataFrame([
        _make_row(document_no="DOC-REV", movement_type="262", quantity="-1", posting_date="2024-10-02"),
    ])
    clean_df, _ = clean_erp_movements(raw)

    with caplog.at_level("WARNING", logger="silver_erp_movements"):
        failures = check_unmatched_reversals(clean_df)

    assert failures == []
    assert "UNMATCHED ERP REVERSALS" in caplog.text
    assert "DOC-REV" in caplog.text


def test_duplicate_document_no_dedupes_and_version_2_wins():
    raw = pd.DataFrame([
        _make_row(document_no="DOC-1", vendor_lot="VL1-0001", drop_date="2024-10-05", version="1"),
        _make_row(document_no="DOC-1", vendor_lot="VL1-0002", drop_date="2024-10-02", version="2"),
    ])
    clean_df, q_df = clean_erp_movements(raw)
    assert len(q_df) == 0

    deduped, merged = dedupe_erp_movements(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "vendor_lot"] == "VL1-0002"
    assert deduped.loc[0, "version"] == "2"


def test_full_local_dataset_matches_expected_counts(caplog):
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/erp/material_movements.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_erp_movements(raw)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True) if q_parts else pd.DataFrame()
    deduped, merged = dedupe_erp_movements(all_clean)

    with caplog.at_level("WARNING", logger="silver_erp_movements"):
        failures = check_unmatched_reversals(deduped)

    assert failures == []
    assert "UNMATCHED ERP REVERSALS" not in caplog.text
    assert total_read == len(deduped) + merged + len(all_q)
    assert len(deduped) == 5622
    assert len(all_q) == 0
    assert merged == 0
    assert int((deduped["vendor_lot_known"] == False).sum()) == 1212  # noqa: E712
    assert int((deduped["movement_type"] == "262").sum()) == 50
