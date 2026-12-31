# WHAT: Unit & acceptance tests for src/pipeline/silver_cart_alarms.py.
# WHY: Proves schema validation, 4 cart spellings, alarm_group mapping, unknown code warning,
#      quarantine rules, dedupe after mapping, v2 winner rule, and full local counts (845 / 0 / 0).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_assembly_summary import load_cart_alias_map
from src.pipeline.silver_cart_alarms import (
    clean_cart_alarms,
    dedupe_cart_alarms,
)


def _make_row(
    alarm_time="2025-03-01T10:00:00Z",
    equipment="B1",
    alarm_code="A-101",
    alarm_text="Low supply air pressure (transient)",
    drop_date="2025-03-01",
    version="1",
):
    return {
        "alarm_time": alarm_time,
        "equipment": equipment,
        "alarm_code": alarm_code,
        "alarm_text": alarm_text,
        "drop_date": drop_date,
        "version": version,
    }


def test_missing_required_column_raises_value_error():
    bad_df = pd.DataFrame([{"alarm_time": "2025-03-01T10:00:00Z", "equipment": "B1"}])
    with pytest.raises(ValueError, match="Unknown cart_alarms schema"):
        clean_cart_alarms(bad_df)


def test_all_four_cart_spellings_map_to_same_equipment_id():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row(alarm_time="2025-03-01T10:00:00Z", equipment="B1"),
        _make_row(alarm_time="2025-03-01T11:00:00Z", equipment="FITC_B1"),
        _make_row(alarm_time="2025-03-01T12:00:00Z", equipment="FITC-B1"),
        _make_row(alarm_time="2025-03-01T13:00:00Z", equipment="Cart B1"),
    ])

    clean_df, q_df = clean_cart_alarms(raw, cart_map)

    assert len(q_df) == 0
    assert len(clean_df) == 4
    assert set(clean_df["equipment_id"]) == {"FITC-B1"}


def test_alarm_group_mapping_supply_and_leak_or_stability():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row(alarm_code="A-101", alarm_text="Low supply air pressure (transient)"),
        _make_row(alarm_code="A-210", alarm_text="Pressure decay high during stabilization"),
    ])

    clean_df, q_df = clean_cart_alarms(raw, cart_map)

    assert len(q_df) == 0
    assert list(clean_df["alarm_group"]) == ["supply", "leak_or_stability"]


def test_unknown_alarm_code_is_kept_with_unknown_group_and_warning(caplog):
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row(alarm_code="A-999", alarm_text="Future alarm"),
    ])

    with caplog.at_level("WARNING", logger="silver_cart_alarms"):
        clean_df, q_df = clean_cart_alarms(raw, cart_map)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "alarm_code"] == "A-999"
    assert clean_df.loc[0, "alarm_group"] == "unknown"
    assert "new alarm code" in caplog.text


def test_unknown_cart_and_bad_timestamp_and_missing_code_are_quarantined():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row(equipment="MYSTERY-99"),
        _make_row(alarm_time="not-a-timestamp"),
        _make_row(alarm_code="-"),
    ])

    clean_df, q_df = clean_cart_alarms(raw, cart_map)

    assert len(clean_df) == 0
    assert len(q_df) == 3
    assert list(q_df["rule_id"]) == ["CAL-EQ-UNKNOWN", "CAL-PARSE-TS", "CAL-NO-CODE"]


def test_same_alarm_twice_different_spellings_dedupes_and_v2_wins():
    cart_map = load_cart_alias_map()
    raw = pd.DataFrame([
        _make_row(
            alarm_time="2025-03-01T10:00:00Z",
            equipment="FITC_B1",
            alarm_code="A-101",
            alarm_text="old text",
            drop_date="2025-03-05",
            version="1",
        ),
        _make_row(
            alarm_time="2025-03-01T10:00:00Z",
            equipment="Cart B1",
            alarm_code="A-101",
            alarm_text="updated text",
            drop_date="2025-03-01",
            version="2",
        ),
    ])

    clean_df, q_df = clean_cart_alarms(raw, cart_map)
    assert len(q_df) == 0

    deduped, merged = dedupe_cart_alarms(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "equipment_id"] == "FITC-B1"
    assert deduped.loc[0, "alarm_text"] == "updated text"
    assert deduped.loc[0, "version"] == "2"


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    cart_map = load_cart_alias_map()
    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/historian/cart_alarms.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_cart_alarms(raw, cart_map)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True) if q_parts else pd.DataFrame()
    deduped, merged = dedupe_cart_alarms(all_clean)

    assert total_read == len(deduped) + merged + len(all_q)
    assert len(deduped) == 845
    assert len(all_q) == 0
    assert merged == 0
