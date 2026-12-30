# WHAT: Unit tests for src/pipeline/silver_test_signals.py (SILVER_DESIGN.md §12.3, D-011).

import pandas as pd

from src.pipeline.silver_test_signals import (
    clean_test_signals,
    dedupe_test_signals,
    load_signal_tag_map,
)


def test_tag_map_has_all_36_cart_tags():
    tag_map = load_signal_tag_map()
    assert len(tag_map) == 36
    assert tag_map["FITC_A1.DiffFlow"] == ("FITC-A1", "flow")
    assert tag_map["PLT1.LA.FITC1.FLOW_MLMIN"] == ("FITC-A1", "flow")
    assert tag_map["PLT1.LC.FITC2.STEP_IDX"] == ("FITC-C2", "step")


def test_clean_signals_keeps_zero_flags_d011_and_quarantines_unknown_tag():
    tag_map = load_signal_tag_map()
    ts = "2025-10-05T06:30:45.000Z"
    raw = pd.DataFrame([
        # Step 1300 Questionable while flow & pressure are Good -> D-011 flag = True!
        {"timestamp": ts, "tag": "PLT1.LA.FITC1.STEP_IDX", "value": "1300", "quality": "Questionable", "drop_date": "2025-10-05", "version": "1"},
        {"timestamp": ts, "tag": "PLT1.LA.FITC1.FLOW_MLMIN", "value": "0.0", "quality": "Good", "drop_date": "2025-10-05", "version": "1"},
        {"timestamp": ts, "tag": "PLT1.LA.FITC1.PRES_MBAR", "value": "2500.0", "quality": "Good", "drop_date": "2025-10-05", "version": "1"},
        # Unknown tag -> QUARANTINE
        {"timestamp": ts, "tag": "UNKNOWN.TAG", "value": "1.0", "quality": "Good", "drop_date": "2025-10-05", "version": "1"},
    ])

    clean_df, q_df = clean_test_signals(raw, tag_map)

    assert len(clean_df) == 3
    assert len(q_df) == 1
    assert "unknown tag prefix" in q_df.loc[0, "reason"]

    # Real 0.0 value kept
    flow_row = clean_df[clean_df["signal"] == "flow"].iloc[0]
    assert flow_row["value"] == 0.0

    # D-011 flag set on step 1300 row only
    step_row = clean_df[clean_df["signal"] == "step"].iloc[0]
    assert step_row["step_marker_questionable"] == True  # noqa: E712
    assert flow_row["step_marker_questionable"] == False  # noqa: E712


def test_dedupe_test_signals_enforces_unique_key():
    tag_map = load_signal_tag_map()
    ts = "2025-10-05T06:30:45.000Z"
    raw = pd.DataFrame([
        {"timestamp": ts, "tag": "FITC_A1.DiffFlow", "value": "1.2", "quality": "Good", "drop_date": "2025-10-05", "version": "1"},
        {"timestamp": ts, "tag": "PLT1.LA.FITC1.FLOW_MLMIN", "value": "1.5", "quality": "Good", "drop_date": "2025-10-05", "version": "2"},
    ])
    clean_df, _ = clean_test_signals(raw, tag_map)
    deduped, merged = dedupe_test_signals(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "value"] == 1.5
