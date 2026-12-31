# WHAT: Unit & acceptance tests for the 3 line tables and the environment table:
#       silver_tyvek_alarms, silver_filling_checks, silver_stoppering_checks, silver_room_conditions.
# WHY: Proves the line letter -> MES form, code/text split, blank fill weights kept, Fahrenheit -> Celsius,
#      quarantine rules, dedupe winners, and full local counts with nothing lost.

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_filling_checks import clean_filling_checks, dedupe_filling_checks
from src.pipeline.silver_room_conditions import clean_room_conditions, dedupe_room_conditions
from src.pipeline.silver_stoppering_checks import clean_stoppering_checks, dedupe_stoppering_checks
from src.pipeline.silver_tyvek_alarms import clean_tyvek_alarms, dedupe_tyvek_alarms


# ---------- Tyvek removal alarms ----------

def _tyvek_row(alarm_time="2024-10-01T13:37:02Z", line="B", robot_id="TRR-B", tub_id="TUB-593427-1488",
               alarm_code="TRR-101 LID_NOT_REMOVED", cleared="1.4", drop_date="2024-10-01", version="1"):
    return {
        "alarm_time": alarm_time, "line": line, "robot_id": robot_id, "batch_id": "B593427",
        "tub_id": tub_id, "alarm_code": alarm_code, "cleared_after_min": cleared,
        "drop_date": drop_date, "version": version,
    }


def test_tyvek_code_is_split_and_line_uses_mes_form():
    clean_df, q_df = clean_tyvek_alarms(pd.DataFrame([_tyvek_row()]))
    assert len(q_df) == 0
    assert clean_df.loc[0, "alarm_code"] == "TRR-101"
    assert clean_df.loc[0, "alarm_text"] == "LID_NOT_REMOVED"
    assert clean_df.loc[0, "line"] == "LINE-B"
    assert clean_df.loc[0, "cleared_after_min"] == 1.4


def test_tyvek_robot_on_wrong_line_and_bad_values_are_quarantined():
    raw = pd.DataFrame([
        _tyvek_row(robot_id="TRR-A"),
        _tyvek_row(line="Z"),
        _tyvek_row(alarm_time="bad"),
        _tyvek_row(cleared="x"),
    ])
    clean_df, q_df = clean_tyvek_alarms(raw)
    assert len(clean_df) == 0
    assert list(q_df["rule_id"]) == ["TRR-LINE-ROBOT", "TRR-LINE", "TRR-PARSE-TS", "TRR-PARSE-NUM"]


def test_tyvek_two_tubs_in_same_second_are_both_kept_and_resend_is_merged():
    raw = pd.DataFrame([
        _tyvek_row(tub_id="TUB-1"),
        _tyvek_row(tub_id="TUB-2"),
        _tyvek_row(tub_id="TUB-2", cleared="2.0", version="2"),
    ])
    clean_df, _ = clean_tyvek_alarms(raw)
    deduped, merged = dedupe_tyvek_alarms(clean_df)
    assert merged == 1
    assert len(deduped) == 2
    assert deduped.loc[deduped["tub_id"] == "TUB-2", "cleared_after_min"].iloc[0] == 2.0


# ---------- Filling checks ----------

def _fill_row(check_time="2024-10-01T13:30:42Z", line="A", filler_id="FILLER-A", needle="1",
              weight="1019.3", target="1020.0", drop_date="2024-10-01", version="1"):
    return {
        "check_time": check_time, "line": line, "filler_id": filler_id, "batch_id": "B934425",
        "needle": needle, "fill_weight_mg": weight, "target_mg": target,
        "drop_date": drop_date, "version": version,
    }


def test_filling_blank_weight_is_kept_and_flagged():
    raw = pd.DataFrame([_fill_row(needle="1"), _fill_row(needle="2", weight="")])
    clean_df, q_df = clean_filling_checks(raw)
    assert len(q_df) == 0
    assert len(clean_df) == 2
    assert list(clean_df["fill_weight_missing"]) == [False, True]
    assert clean_df.loc[0, "line"] == "LINE-A"
    assert clean_df.loc[0, "needle"] == 1


def test_filling_bad_rows_are_quarantined():
    raw = pd.DataFrame([
        _fill_row(filler_id="FILLER-B"),
        _fill_row(needle="11"),
        _fill_row(weight="abc"),
        _fill_row(check_time="bad"),
    ])
    clean_df, q_df = clean_filling_checks(raw)
    assert len(clean_df) == 0
    assert list(q_df["rule_id"]) == ["FIL-LINE", "FIL-NEEDLE", "FIL-PARSE-NUM", "FIL-PARSE-TS"]


def test_filling_version_2_wins():
    raw = pd.DataFrame([_fill_row(weight="1000.0", version="1"), _fill_row(weight="1019.0", version="2")])
    clean_df, _ = clean_filling_checks(raw)
    deduped, merged = dedupe_filling_checks(clean_df)
    assert merged == 1
    assert deduped.loc[0, "fill_weight_mg"] == 1019.0


# ---------- Stoppering checks ----------

def _stop_row(check_time="2024-10-01T13:30:42Z", line="A", station="ST-1", pump="VAC-A",
              vacuum="96.0", depth="8.009", version="1"):
    return {
        "check_time": check_time, "line": line, "station": station, "vacuum_pump": pump,
        "batch_id": "B934425", "vacuum_mbar_abs": vacuum, "plunger_depth_mm": depth,
        "drop_date": "2024-10-01", "version": version,
    }


def test_stoppering_normal_row_and_bad_rows():
    raw = pd.DataFrame([
        _stop_row(),
        _stop_row(pump="VAC-B"),
        _stop_row(station="ST-9"),
        _stop_row(vacuum="x"),
    ])
    clean_df, q_df = clean_stoppering_checks(raw)
    assert len(clean_df) == 1
    assert clean_df.loc[0, "vacuum_mbar_abs"] == 96.0
    assert clean_df.loc[0, "line"] == "LINE-A"
    assert list(q_df["rule_id"]) == ["STP-LINE", "STP-LINE", "STP-PARSE-NUM"]


def test_stoppering_out_of_spec_vacuum_is_kept_unchanged():
    clean_df, q_df = clean_stoppering_checks(pd.DataFrame([_stop_row(vacuum="188.0")]))
    assert len(q_df) == 0
    assert clean_df.loc[0, "vacuum_mbar_abs"] == 188.0


def test_stoppering_version_2_wins():
    raw = pd.DataFrame([_stop_row(vacuum="90.0", version="1"), _stop_row(vacuum="91.0", version="2")])
    clean_df, _ = clean_stoppering_checks(raw)
    deduped, merged = dedupe_stoppering_checks(clean_df)
    assert merged == 1
    assert deduped.loc[0, "vacuum_mbar_abs"] == 91.0


# ---------- Room conditions ----------

def _env_row(timestamp="2024-10-01T06:00:00Z", line="LINE-A", temp="21.99", unit="C", rh="40.8", version="1"):
    return {
        "timestamp": timestamp, "line": line, "temperature": temp, "temperature_unit": unit,
        "rel_humidity_pct": rh, "drop_date": "2024-10-01", "version": version,
    }


def test_room_fahrenheit_is_converted_to_celsius_and_raw_kept():
    raw = pd.DataFrame([_env_row(), _env_row(line="LINE-C", temp="71.2", unit="F")])
    clean_df, q_df = clean_room_conditions(raw)
    assert len(q_df) == 0
    assert clean_df.loc[0, "temperature_c"] == 21.99
    assert clean_df.loc[1, "temperature_c"] == 21.78
    assert clean_df.loc[1, "temperature_raw"] == 71.2
    assert clean_df.loc[1, "temperature_unit_raw"] == "F"


def test_room_bad_rows_are_quarantined():
    raw = pd.DataFrame([
        _env_row(unit="K"),
        _env_row(line="LINE-Z"),
        _env_row(rh="140"),
        _env_row(timestamp="bad"),
    ])
    clean_df, q_df = clean_room_conditions(raw)
    assert len(clean_df) == 0
    assert list(q_df["rule_id"]) == ["ENV-UNIT", "ENV-LINE", "ENV-PARSE-NUM", "ENV-PARSE-TS"]


def test_room_version_2_wins():
    raw = pd.DataFrame([_env_row(temp="21.0", version="1"), _env_row(temp="22.0", version="2")])
    clean_df, _ = clean_room_conditions(raw)
    deduped, merged = dedupe_room_conditions(clean_df)
    assert merged == 1
    assert deduped.loc[0, "temperature_c"] == 22.0


# ---------- Full local data (skipped in CI) ----------

def _run_full(pattern, clean_fn, dedupe_fn):
    drops_dir = Path("data/raw/drops")
    clean_parts = []
    q_total = 0
    total_read = 0
    for csv_path in sorted(drops_dir.glob(pattern)):
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = csv_path.parts[-3]
        raw["version"] = "1"
        total_read += len(raw)
        c_df, q_df = clean_fn(raw)
        clean_parts.append(c_df)
        q_total += len(q_df)
    all_clean = pd.concat(clean_parts, ignore_index=True)
    deduped, merged = dedupe_fn(all_clean)
    assert total_read == len(deduped) + merged + q_total
    return deduped, merged, q_total


@pytest.mark.parametrize(
    "pattern, clean_fn, dedupe_fn, expected_rows",
    [
        ("*/line/tyvek_removal_alarms.csv", clean_tyvek_alarms, dedupe_tyvek_alarms, 13419),
        ("*/line/filling_checks.csv", clean_filling_checks, dedupe_filling_checks, 629950),
        ("*/line/stoppering_checks.csv", clean_stoppering_checks, dedupe_stoppering_checks, 125990),
        ("*/environment/room_conditions.csv", clean_room_conditions, dedupe_room_conditions, 52016),
    ],
)
def test_full_local_dataset_matches_expected_counts(pattern, clean_fn, dedupe_fn, expected_rows):
    if not Path("data/raw/drops").exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")
    deduped, merged, q_total = _run_full(pattern, clean_fn, dedupe_fn)
    assert len(deduped) == expected_rows
    assert merged == 0
    assert q_total == 0
