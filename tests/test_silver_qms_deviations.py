# WHAT: Unit & acceptance tests for src/pipeline/silver_qms_deviations.py.
# WHY: Proves schema check, UTC parsing, optional equipment/batch, cart mapping, quarantine rules,
#      Closed-over-Open winner, the _history table (D-017), and full local counts (49 current / 96 history).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_assembly_summary import load_cart_alias_map
from src.pipeline.silver_qms_deviations import (
    build_qms_history,
    clean_qms_deviations,
    dedupe_qms_deviations,
)


def _make_row(
    deviation_id="DEV-2025-0100",
    opened_at="2025-11-13T06:08:30Z",
    line="LINE-B",
    batch_id="B896442",
    equipment="B2",
    status="Open",
    initial_assessment="Suspect filter capsule lot quality; recent lot change.",
    root_cause="",
    closed_at="",
    record_updated_at="2025-11-14T21:20:10Z",
    drop_date="2025-11-14",
    version="1",
):
    return {
        "deviation_id": deviation_id,
        "opened_at": opened_at,
        "line": line,
        "batch_id": batch_id,
        "equipment": equipment,
        "category": "Filter integrity test failure",
        "short_description": "PUPSIT failed all attempts on filter assembly",
        "initial_assessment": initial_assessment,
        "status": status,
        "root_cause": root_cause,
        "closed_at": closed_at,
        "record_updated_at": record_updated_at,
        "drop_date": drop_date,
        "version": version,
    }


def test_missing_required_column_raises_value_error():
    bad_df = pd.DataFrame([{"deviation_id": "DEV-1", "opened_at": "2025-11-13T06:08:30Z"}])
    with pytest.raises(ValueError, match="Unknown qms_deviations schema"):
        clean_qms_deviations(bad_df)


def test_open_row_is_kept_with_utc_times_and_mapped_cart():
    clean_df, q_df = clean_qms_deviations(pd.DataFrame([_make_row()]), load_cart_alias_map())
    assert len(q_df) == 0
    assert clean_df.loc[0, "equipment_id"] == "FITC-B2"
    assert clean_df.loc[0, "opened_at_utc"] == pd.Timestamp("2025-11-13T06:08:30Z")
    assert pd.isna(clean_df.loc[0, "closed_at_utc"])
    assert clean_df.loc[0, "root_cause"] is None


def test_blank_equipment_and_batch_are_kept_as_missing():
    clean_df, q_df = clean_qms_deviations(pd.DataFrame([_make_row(equipment="", batch_id="")]), load_cart_alias_map())
    assert len(q_df) == 0
    assert clean_df.loc[0, "equipment_id"] is None
    assert clean_df.loc[0, "batch_id"] is None


def test_all_cart_spellings_map_to_same_equipment_id():
    raw = pd.DataFrame([
        _make_row(deviation_id="D1", equipment="B1"),
        _make_row(deviation_id="D2", equipment="FITC_B1"),
        _make_row(deviation_id="D3", equipment="FITC-B1"),
        _make_row(deviation_id="D4", equipment="Cart B1"),
    ])
    clean_df, _ = clean_qms_deviations(raw, load_cart_alias_map())
    assert set(clean_df["equipment_id"]) == {"FITC-B1"}


def test_unknown_cart_line_bad_time_and_close_before_open_are_quarantined():
    raw = pd.DataFrame([
        _make_row(deviation_id="D1", equipment="ZZ9"),
        _make_row(deviation_id="D2", line="LINE-Z"),
        _make_row(deviation_id="D3", opened_at="not a time"),
        _make_row(deviation_id="D4", status="Closed", closed_at="2025-11-01T00:00:00Z"),
        _make_row(deviation_id=""),
    ])
    clean_df, q_df = clean_qms_deviations(raw, load_cart_alias_map())
    assert len(clean_df) == 0
    assert list(q_df["rule_id"]) == [
        "QMS-EQ-UNKNOWN",
        "QMS-LINE",
        "QMS-PARSE-TS",
        "QMS-CLOSED-BEFORE-OPEN",
        "QMS-NO-ID",
    ]


def test_closed_wins_in_current_table_and_history_keeps_both():
    raw = pd.DataFrame([
        _make_row(status="Open", drop_date="2025-11-14"),
        _make_row(
            status="Closed",
            root_cause="Gas leak at cart inlet manifold due to worn inlet seal.",
            closed_at="2025-11-20T10:00:00Z",
            record_updated_at="2025-11-20T10:00:00Z",
            drop_date="2025-11-20",
        ),
    ])
    clean_df, _ = clean_qms_deviations(raw, load_cart_alias_map())
    current, merged = dedupe_qms_deviations(clean_df)
    history = build_qms_history(clean_df)

    assert merged == 1
    assert len(current) == 1
    assert current.loc[0, "status"] == "Closed"
    assert current.loc[0, "root_cause"].startswith("Gas leak")
    assert len(history) == 2
    assert list(history["status"]) == ["Open", "Closed"]
    # The Open version keeps the (wrong) first assessment, so "as of" queries see what was known then
    assert history.loc[0, "initial_assessment"].startswith("Suspect filter capsule lot")


def test_version_2_wins_over_version_1():
    raw = pd.DataFrame([
        _make_row(status="Closed", closed_at="2025-11-20T10:00:00Z", root_cause="old", version="1"),
        _make_row(status="Closed", closed_at="2025-11-20T10:00:00Z", root_cause="corrected", version="2"),
    ])
    clean_df, _ = clean_qms_deviations(raw, load_cart_alias_map())
    current, _ = dedupe_qms_deviations(clean_df)
    assert current.loc[0, "root_cause"] == "corrected"


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    cart_map = load_cart_alias_map()
    clean_parts = []
    q_parts = []
    total_read = 0
    for csv_path in sorted(drops_dir.glob("*/qms/deviations.csv")):
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = csv_path.parts[-3]
        raw["version"] = "1"
        total_read += len(raw)
        c_df, q_df = clean_qms_deviations(raw, cart_map)
        clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    current, merged = dedupe_qms_deviations(all_clean)
    history = build_qms_history(all_clean)

    assert total_read == len(current) + merged + sum(len(q) for q in q_parts)
    assert len(current) == 49
    assert len(history) == 96
    assert len(q_parts) == 0
    assert (current["status"] == "Closed").sum() == 47
