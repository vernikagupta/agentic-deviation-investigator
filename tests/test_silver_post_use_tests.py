# WHAT: Unit & acceptance tests for src/pipeline/silver_post_use_tests.py.
# WHY: Proves schema validation, all 4 cart spellings, quarantine rules/reasons, late rows kept,
#      dedupe after cart mapping, v2 winner rule, and full local dataset counts (2,720 / 0 / 0).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_assembly_summary import load_cart_alias_map
from src.pipeline.silver_post_use_tests import (
    clean_post_use_tests,
    dedupe_post_use_tests,
)


def _make_row(ts, equipment, flow="3.1", attempts="1", drop_date="2024-10-02", version="1"):
    return {
        "Test_End_UTC": ts,
        "Equipment": equipment,
        "PostUse_DiffFlow_mL_min": flow,
        "Attempts": attempts,
        "drop_date": drop_date,
        "version": version,
    }


def test_missing_required_column_raises_value_error():
    bad_df = pd.DataFrame([{"Test_End_UTC": "2024-10-02T11:35:52Z", "Equipment": "A1"}])
    with pytest.raises(ValueError, match="Unknown post_use_tests schema"):
        clean_post_use_tests(bad_df)


def test_all_four_cart_spellings_map_to_same_equipment_id():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row("2024-10-02T10:00:00Z", "A1"),
        _make_row("2024-10-02T11:00:00Z", "FITC_A1"),
        _make_row("2024-10-02T12:00:00Z", "FITC-A1"),
        _make_row("2024-10-02T13:00:00Z", "Cart A1"),
    ])

    clean_df, q_df = clean_post_use_tests(raw, cart_map)

    assert len(q_df) == 0
    assert len(clean_df) == 4
    assert set(clean_df["equipment_id"]) == {"FITC-A1"}
    # No pass/fail column in Silver (4.5 mL/min limit is a Gold rule)
    assert "pass_fail" not in clean_df.columns
    assert "passed" not in clean_df.columns


def test_unknown_cart_is_quarantined_with_reason():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row("2024-10-02T10:00:00Z", "MYSTERY-99"),
    ])

    clean_df, q_df = clean_post_use_tests(raw, cart_map)

    assert len(clean_df) == 0
    assert len(q_df) == 1
    assert q_df.loc[0, "reason"] == "unknown equipment: MYSTERY-99"
    assert q_df.loc[0, "rule_id"] == "PUT-EQ-UNKNOWN"
    assert q_df.loc[0, "row_number"] == 0
    assert q_df.loc[0, "Equipment"] == "MYSTERY-99"


def test_bad_timestamp_and_bad_number_are_quarantined():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row("not-a-timestamp", "A1", flow="3.1", attempts="1"),
        _make_row("2024-10-02T10:00:00Z", "A1", flow="abc", attempts="1"),
        _make_row("2024-10-02T11:00:00Z", "A1", flow="3.1", attempts="two"),
        # Missing values written as "-" and "" are valid missing (NOT quarantined)
        _make_row("2024-10-02T12:00:00Z", "A1", flow="-", attempts=""),
    ])

    clean_df, q_df = clean_post_use_tests(raw, cart_map)

    assert len(clean_df) == 1
    assert pd.isna(clean_df.loc[0, "post_use_diff_flow_ml_min"])
    assert pd.isna(clean_df.loc[0, "post_use_attempts"])

    assert len(q_df) == 3
    assert list(q_df["rule_id"]) == ["PUT-PARSE-TS", "PUT-PARSE-NUM", "PUT-PARSE-NUM"]
    assert list(q_df["reason"]) == [
        "cannot parse timestamp",
        "cannot parse numeric field",
        "cannot parse numeric field",
    ]


def test_late_row_is_kept():
    cart_map = load_cart_alias_map()
    # Test happened on 2025-07-28, delivered late on 2025-08-01
    raw = pd.DataFrame([
        _make_row("2025-07-28T09:15:00Z", "A1", flow="3.2", attempts="1", drop_date="2025-08-01"),
    ])

    clean_df, q_df = clean_post_use_tests(raw, cart_map)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "test_end_utc"] == pd.Timestamp("2025-07-28T09:15:00Z")
    assert clean_df.loc[0, "drop_date"] == "2025-08-01"


def test_duplicate_test_with_different_cart_spellings_ends_as_one_row():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row("2024-10-02T10:00:00Z", "FITC_B1", flow="3.1", drop_date="2024-10-02", version="1"),
        _make_row("2024-10-02T10:00:00Z", "Cart B1", flow="3.1", drop_date="2024-10-03", version="1"),
    ])

    clean_df, q_df = clean_post_use_tests(raw, cart_map)
    assert len(q_df) == 0

    deduped, merged = dedupe_post_use_tests(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "equipment_id"] == "FITC-B1"
    assert deduped.loc[0, "drop_date"] == "2024-10-03"


def test_version_2_wins_over_version_1():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row("2024-10-02T10:00:00Z", "B1", flow="3.1", drop_date="2024-10-05", version="1"),
        _make_row("2024-10-02T10:00:00Z", "B1", flow="3.9", drop_date="2024-10-02", version="2"),
    ])

    clean_df, q_df = clean_post_use_tests(raw, cart_map)
    assert len(q_df) == 0

    deduped, merged = dedupe_post_use_tests(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "post_use_diff_flow_ml_min"] == 3.9
    assert deduped.loc[0, "version"] == "2"


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    cart_map = load_cart_alias_map()
    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/historian/post_use_tests.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_post_use_tests(raw, cart_map)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True) if q_parts else pd.DataFrame()
    deduped, merged = dedupe_post_use_tests(all_clean)

    assert total_read == len(deduped) + merged + len(all_q)
    assert len(deduped) == 2720
    assert len(all_q) == 0
    assert merged == 0
