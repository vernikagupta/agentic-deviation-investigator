# WHAT: Unit & acceptance tests for src/pipeline/silver_assembly_summary.py (SILVER_DESIGN.md §12.1).
# WHY: Verifies both v1/v2 schemas, cart alias mapping, "-" missing values, junk quarantine,
#      deduplication after mapping, winner rule (v2 > v1), and exact full-dataset counts (2,776 & 27).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_assembly_summary import (
    clean_assembly_summary,
    dedupe_assemblies,
    detect_schema,
    load_cart_alias_map,
)


def test_detect_schema_v1_v2_and_unknown():
    v1_cols = [
        "FIT_Cycle_Window", "Cart", "PreIT_Flow", "PUPSIT_Flow",
        "Wetting_Time", "PUPSIT_Wetting_Time", "Attempts", "PUPSIT_Attempts",
    ]
    v2_cols = [
        "Cycle_Start_UTC", "Cycle_End_UTC", "Equipment", "PreIT_DiffFlow_mL_min",
        "PUPSIT_DiffFlow_mL_min", "PreIT_Wetting_Time_s", "PUPSIT_Wetting_Time_s",
        "PreIT_Attempts", "PUPSIT_Attempts",
    ]
    assert detect_schema(v1_cols) == "v1"
    assert detect_schema(v2_cols) == "v2"
    with pytest.raises(ValueError, match="Unknown assembly_summary schema"):
        detect_schema(["col_a", "col_b"])


def test_clean_v1_schema_handles_window_units_dash_junk_and_aliases():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        # Valid row with short cart spelling "B1" and " s" units
        {
            "FIT_Cycle_Window": "2024-10-01 07:05:19 - 2024-10-01 12:58:58",
            "Cart": "B1",
            "PreIT_Flow": "0.757",
            "PUPSIT_Flow": "3.261",
            "Wetting_Time": "88 s",
            "PUPSIT_Wetting_Time": "81 s",
            "Attempts": "1",
            "PUPSIT_Attempts": "1",
            "drop_date": "2024-10-01",
            "version": "1",
        },
        # Flow missing ("-") but attempts >= 1 -> KEEP with flag preit_flow_not_recorded=True
        {
            "FIT_Cycle_Window": "2024-10-02 07:00:00 - 2024-10-02 12:00:00",
            "Cart": "Cart A2",
            "PreIT_Flow": "-",
            "PUPSIT_Flow": "2.9",
            "Wetting_Time": "90 s",
            "PUPSIT_Wetting_Time": "85 s",
            "Attempts": "1",
            "PUPSIT_Attempts": "1",
            "drop_date": "2024-10-02",
            "version": "1",
        },
        # Junk row: attempts 0, both flows "-" -> QUARANTINE
        {
            "FIT_Cycle_Window": "2024-10-03 07:00:00 - 2024-10-03 07:12:00",
            "Cart": "A1",
            "PreIT_Flow": "-",
            "PUPSIT_Flow": "-",
            "Wetting_Time": "-",
            "PUPSIT_Wetting_Time": "-",
            "Attempts": "0",
            "PUPSIT_Attempts": "0",
            "drop_date": "2024-10-03",
            "version": "1",
        },
        # Unknown equipment -> QUARANTINE
        {
            "FIT_Cycle_Window": "2024-10-04 07:00:00 - 2024-10-04 12:00:00",
            "Cart": "MYSTERY-99",
            "PreIT_Flow": "0.7",
            "PUPSIT_Flow": "2.8",
            "Wetting_Time": "85 s",
            "PUPSIT_Wetting_Time": "80 s",
            "Attempts": "1",
            "PUPSIT_Attempts": "1",
            "drop_date": "2024-10-04",
            "version": "1",
        },
    ])

    clean_df, q_df = clean_assembly_summary(raw, cart_map)

    assert len(clean_df) == 2
    assert len(q_df) == 2

    # Reconciliation check
    assert len(raw) == len(clean_df) + len(q_df)

    # Row 0: mapped to FITC-B1, units stripped, UTC parsed
    assert clean_df.loc[0, "equipment_id"] == "FITC-B1"
    assert clean_df.loc[0, "preit_wetting_time_s"] == 88.0
    assert clean_df.loc[0, "preit_flow_not_recorded"] == False  # noqa: E712

    # Row 1: Cart A2 -> FITC-A2, "-" -> NaN, flagged
    assert clean_df.loc[1, "equipment_id"] == "FITC-A2"
    assert pd.isna(clean_df.loc[1, "preit_diff_flow_ml_min"])
    assert clean_df.loc[1, "preit_flow_not_recorded"] == True  # noqa: E712

    # Quarantine reasons
    assert list(q_df["reason"]) == ["empty assembly row", "unknown equipment: MYSTERY-99"]


def test_dedupe_after_cart_mapping_and_v2_wins():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        # Same assembly sent with "FITC_B1" on v1
        {
            "Cycle_Start_UTC": "2025-10-05T05:45:55Z",
            "Cycle_End_UTC": "2025-10-05T11:34:49Z",
            "Equipment": "FITC_B1",
            "PreIT_DiffFlow_mL_min": "0.759",
            "PUPSIT_DiffFlow_mL_min": "2.994",
            "PreIT_Wetting_Time_s": "88",
            "PUPSIT_Wetting_Time_s": "90",
            "PreIT_Attempts": "1",
            "PUPSIT_Attempts": "1",
            "drop_date": "2025-10-05",
            "version": "1",
        },
        # Resent with different cart spelling "B1" in approved v2 correction
        {
            "Cycle_Start_UTC": "2025-10-05T05:45:55Z",
            "Cycle_End_UTC": "2025-10-05T11:34:49Z",
            "Equipment": "B1",
            "PreIT_DiffFlow_mL_min": "0.800",
            "PUPSIT_DiffFlow_mL_min": "2.994",
            "PreIT_Wetting_Time_s": "88",
            "PUPSIT_Wetting_Time_s": "90",
            "PreIT_Attempts": "1",
            "PUPSIT_Attempts": "1",
            "drop_date": "2025-10-05",
            "version": "2",
        },
    ])

    clean_df, q_df = clean_assembly_summary(raw, cart_map)
    assert len(q_df) == 0

    deduped, merged = dedupe_assemblies(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "equipment_id"] == "FITC-B1"
    assert deduped.loc[0, "preit_diff_flow_ml_min"] == 0.800
    assert deduped.loc[0, "version"] == "2"


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    cart_map = load_cart_alias_map()
    clean_parts = []
    quarantine_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/historian/assembly_summary.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_assembly_summary(raw, cart_map)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            quarantine_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_quarantine = pd.concat(quarantine_parts, ignore_index=True)
    deduped, merged_dupes = dedupe_assemblies(all_clean)

    # Reconciliation gate (SILVER_DESIGN.md §11)
    assert total_read == len(deduped) + merged_dupes + len(all_quarantine)
    # Exact walkthrough counts (SILVER_DESIGN.md §12.1)
    assert total_read == 2834
    assert len(deduped) == 2776
    assert len(all_quarantine) == 27
    assert merged_dupes == 31
