# WHAT: Unit & acceptance tests for src/pipeline/silver_autoclave_cycles.py.
# WHY: Proves schema validation, UTC parsing, end-before-start quarantine, float parsing,
#      load_description parsing (x2 & x1), AC-01 inference vs AC-02 missing, 129.4 C kept unchanged,
#      v2 winner rule, and full local dataset counts (1,403 / 0 / 178 missing / 112 inferred_ac01).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_autoclave_cycles import (
    clean_autoclave_cycles,
    dedupe_autoclave_cycles,
)


def _make_row(
    autoclave_id="AC-02",
    cycle_id="CYC-00500",
    cycle_start="2025-03-01T08:00:00Z",
    cycle_end="2025-03-01T12:00:00Z",
    temp="122.5",
    hold="32.0",
    load_description="Line B filter assemblies x2",
    cycle_result="COMPLETE",
    drop_date="2025-03-01",
    version="1",
):
    return {
        "autoclave_id": autoclave_id,
        "cycle_id": cycle_id,
        "cycle_start": cycle_start,
        "cycle_end": cycle_end,
        "max_chamber_temp_c": temp,
        "hold_time_min": hold,
        "load_description": load_description,
        "cycle_result": cycle_result,
        "drop_date": drop_date,
        "version": version,
    }


def test_missing_required_column_raises_value_error():
    bad_df = pd.DataFrame([{"autoclave_id": "AC-01", "cycle_id": "CYC-00001"}])
    with pytest.raises(ValueError, match="Unknown autoclave_cycles schema"):
        clean_autoclave_cycles(bad_df)


def test_normal_row_and_x1_load_parsing():
    raw = pd.DataFrame([
        _make_row(cycle_id="CYC-1", load_description="Line B filter assemblies x2"),
        _make_row(cycle_id="CYC-2", load_description="Line C filter assemblies x1"),
    ])

    clean_df, q_df = clean_autoclave_cycles(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 2

    assert clean_df.loc[0, "cycle_start_utc"] == pd.Timestamp("2025-03-01T08:00:00Z")
    assert clean_df.loc[0, "cycle_end_utc"] == pd.Timestamp("2025-03-01T12:00:00Z")
    assert clean_df.loc[0, "max_chamber_temp_c"] == 122.5
    assert clean_df.loc[0, "hold_time_min"] == 32.0
    assert clean_df.loc[0, "line"] == "LINE-B"
    assert clean_df.loc[0, "line_source"] == "load_description"
    assert clean_df.loc[0, "assemblies_in_load"] == 2

    assert clean_df.loc[1, "line"] == "LINE-C"
    assert clean_df.loc[1, "assemblies_in_load"] == 1

    # No pass/fail column in Silver
    assert "pass_fail" not in clean_df.columns
    assert "out_of_spec" not in clean_df.columns


def test_blank_load_ac01_inferred_ac02_stays_missing():
    raw = pd.DataFrame([
        _make_row(autoclave_id="AC-01", cycle_id="CYC-1", load_description=""),
        _make_row(autoclave_id="AC-02", cycle_id="CYC-2", load_description="-"),
    ])

    clean_df, q_df = clean_autoclave_cycles(raw)

    assert len(q_df) == 0
    assert clean_df.loc[0, "line"] == "LINE-A"
    assert clean_df.loc[0, "line_source"] == "inferred_ac01"
    assert pd.isna(clean_df.loc[0, "assemblies_in_load"])

    assert pd.isna(clean_df.loc[1, "line"])
    assert pd.isna(clean_df.loc[1, "line_source"])
    assert pd.isna(clean_df.loc[1, "assemblies_in_load"])


def test_overheating_cycle_129_4_is_kept_unchanged():
    raw = pd.DataFrame([
        _make_row(temp="129.4", hold="45.0", cycle_result="COMPLETE"),
    ])

    clean_df, q_df = clean_autoclave_cycles(raw)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert clean_df.loc[0, "max_chamber_temp_c"] == 129.4
    assert clean_df.loc[0, "cycle_result"] == "COMPLETE"


def test_end_before_start_and_bad_number_and_bad_load_are_quarantined():
    raw = pd.DataFrame([
        _make_row(
            cycle_id="CYC-1",
            cycle_start="2025-03-01T12:00:00Z",
            cycle_end="2025-03-01T08:00:00Z",
        ),
        _make_row(cycle_id="CYC-2", temp="hot"),
        _make_row(cycle_id="CYC-3", load_description="weird load text"),
        _make_row(cycle_id=""),
    ])

    clean_df, q_df = clean_autoclave_cycles(raw)

    assert len(clean_df) == 0
    assert len(q_df) == 4
    assert list(q_df["rule_id"]) == ["AC-PARSE-TS", "AC-PARSE-NUM", "AC-LOAD-TEXT", "AC-NO-ID"]


def test_duplicate_cycle_id_dedupes_and_version_2_wins():
    raw = pd.DataFrame([
        _make_row(cycle_id="CYC-1", temp="122.0", drop_date="2025-03-05", version="1"),
        _make_row(cycle_id="CYC-1", temp="123.5", drop_date="2025-03-01", version="2"),
    ])

    clean_df, q_df = clean_autoclave_cycles(raw)
    assert len(q_df) == 0

    deduped, merged = dedupe_autoclave_cycles(clean_df)
    assert merged == 1
    assert len(deduped) == 1
    assert deduped.loc[0, "max_chamber_temp_c"] == 123.5
    assert deduped.loc[0, "version"] == "2"


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/autoclave/cycles.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_autoclave_cycles(raw)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True) if q_parts else pd.DataFrame()
    deduped, merged = dedupe_autoclave_cycles(all_clean)

    assert total_read == len(deduped) + merged + len(all_q)
    assert len(deduped) == 1403
    assert len(all_q) == 0
    assert merged == 0

    missing_line = deduped[deduped["line"].isna()]
    assert len(missing_line) == 178
    assert set(missing_line["autoclave_id"]) == {"AC-02"}
    assert int((deduped["line_source"] == "inferred_ac01").sum()) == 112
