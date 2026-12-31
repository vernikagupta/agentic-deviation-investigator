# WHAT: Unit & acceptance tests for src/pipeline/silver_qc_incoming.py.
# WHY: Proves schema validation, exact Y2 lot preservation, float/date types, lot/vendor check,
#      quarantine reasons, ERROR logging on unreleased lots, v2 winner rule, unique inspection_id gate,
#      and full local dataset counts (121 rows, 0 quarantined, 0 duplicates merged).

import datetime as dt
from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_qc_incoming import (
    check_unique_inspection_id,
    clean_qc_incoming,
    dedupe_qc_incoming,
)


def _make_row(
    inspection_id="QCI-3003",
    vendor_code="V-FLT-01",
    vendor_lot="VL1-1025",
    received_date="2024-10-02",
    bubble_point="3.6",
    coa_result="PASS",
    visual="PASS",
    disposition="RELEASED",
    drop_date="2024-10-03",
    version="1",
):
    return {
        "inspection_id": inspection_id,
        "material_code": "FLT-CAP-0.2PES",
        "vendor_code": vendor_code,
        "vendor_lot": vendor_lot,
        "received_date": received_date,
        "coa_bubble_point_bar": bubble_point,
        "coa_integrity_result": coa_result,
        "visual_inspection": visual,
        "disposition": disposition,
        "drop_date": drop_date,
        "version": version,
    }


def test_missing_required_column_raises_value_error():
    bad_df = pd.DataFrame([{"inspection_id": "QCI-3003", "vendor_lot": "VL1-1025"}])
    with pytest.raises(ValueError, match="Unknown qc_incoming_inspection schema"):
        clean_qc_incoming(bad_df)


def test_normal_row_types_y2_suffix_and_one_decimal_float():
    raw = pd.DataFrame([
        _make_row(vendor_lot=" VL1-1020Y2 ", received_date="2025-09-10", bubble_point="3.6"),
    ])

    clean_df, q_df = clean_qc_incoming(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "vendor_lot"] == "VL1-1020Y2"
    assert clean_df.loc[0, "received_date"] == dt.date(2025, 9, 10)
    assert clean_df.loc[0, "coa_bubble_point_bar"] == 3.6
    assert isinstance(clean_df.loc[0, "coa_bubble_point_bar"], float)
    # No pass/fail column for the 3.2 bar limit (Gold rule)
    assert "pass_fail" not in clean_df.columns
    assert "bubble_point_pass" not in clean_df.columns


def test_lot_vendor_mismatch_is_quarantined():
    raw = pd.DataFrame([
        _make_row(vendor_code="V-FLT-01", vendor_lot="VL2-0704"),
    ])

    clean_df, q_df = clean_qc_incoming(raw)

    assert len(clean_df) == 0
    assert len(q_df) == 1
    assert q_df.loc[0, "rule_id"] == "QCI-LOT-VENDOR"
    assert q_df.loc[0, "reason"] == "lot/vendor mismatch: VL2-0704 / V-FLT-01"
    assert q_df.loc[0, "row_number"] == 0


def test_bad_date_and_bad_bubble_point_are_quarantined():
    raw = pd.DataFrame([
        _make_row(inspection_id="QCI-3004", vendor_lot="VL1-1001", received_date="not-a-date"),
        _make_row(inspection_id="QCI-3005", vendor_lot="VL1-1002", bubble_point="bad-num"),
        _make_row(inspection_id="QCI-3006", vendor_lot="-"),
    ])

    clean_df, q_df = clean_qc_incoming(raw)

    assert len(clean_df) == 0
    assert len(q_df) == 3
    assert list(q_df["rule_id"]) == ["QCI-PARSE-DATE", "QCI-PARSE-NUM", "QCI-NO-LOT"]
    assert list(q_df["reason"]) == [
        "cannot parse received_date",
        "cannot parse bubble point",
        "missing vendor_lot",
    ]


def test_rejected_disposition_is_kept_and_logs_error(caplog):
    raw = pd.DataFrame([
        _make_row(vendor_lot="VL1-9999", disposition="REJECTED"),
    ])

    with caplog.at_level("ERROR", logger="silver_qc_incoming"):
        clean_df, q_df = clean_qc_incoming(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "disposition"] == "REJECTED"
    assert "QC LOT NOT RELEASED: VL1-9999 REJECTED" in caplog.text


def test_duplicate_lot_dedupes_and_version_2_wins():
    raw = pd.DataFrame([
        _make_row(inspection_id="QCI-3003", vendor_lot="VL1-1025", bubble_point="3.5", drop_date="2024-10-05", version="1"),
        _make_row(inspection_id="QCI-3003", vendor_lot="VL1-1025", bubble_point="3.7", drop_date="2024-10-03", version="2"),
    ])

    clean_df, q_df = clean_qc_incoming(raw)
    assert len(q_df) == 0

    deduped, merged = dedupe_qc_incoming(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "coa_bubble_point_bar"] == 3.7
    assert deduped.loc[0, "version"] == "2"
    assert check_unique_inspection_id(deduped) == []


def test_duplicate_inspection_id_fails_gate():
    df = pd.DataFrame([
        {"vendor_lot": "VL1-1001", "inspection_id": "QCI-3003"},
        {"vendor_lot": "VL1-1002", "inspection_id": "QCI-3003"},
    ])
    assert check_unique_inspection_id(df) == ["duplicate inspection_id"]


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/qc/incoming_inspection.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_qc_incoming(raw)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True) if q_parts else pd.DataFrame()
    deduped, merged = dedupe_qc_incoming(all_clean)

    assert total_read == len(deduped) + merged + len(all_q)
    assert len(deduped) == 121
    assert len(all_q) == 0
    assert merged == 0
    assert check_unique_inspection_id(deduped) == []
