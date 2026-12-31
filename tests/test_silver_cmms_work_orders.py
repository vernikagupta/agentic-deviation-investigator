# WHAT: Unit & acceptance tests for src/pipeline/silver_cmms_work_orders.py.
# WHY: Proves IST->UTC conversion for both formats, day-first parsing, truncated statusdate handling,
#      legacy cart location mapping, HTML stripping, optional failurecode, current vs history tables,
#      and full local dataset counts (267 current, 533 history, 0 quarantined, 9 truncated statusdates).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_cmms_work_orders import (
    build_cmms_history,
    clean_cmms_work_orders,
    dedupe_cmms_work_orders,
    load_cmms_location_map,
)


def _make_row(
    wonum="WO-100",
    location="PLT1-LB-FITC2",
    worktype="CM",
    createdate="2025-11-15 01:37:00",
    status="COMP",
    actfinish="2025-11-15 03:00:00",
    statusdate="2025-11-15 03:00:00",
    longdescription="<div><p>Cal vs ref std.</p></div>",
    failurecode="LEAK",
    drop_date="2025-11-15",
    version="1",
    include_failurecode=True,
):
    row = {
        "wonum": wonum,
        "location": location,
        "worktype": worktype,
        "createdate": createdate,
        "description": "Inlet seal leak",
        "siteid": "PLT1",
        "status": status,
        "actfinish": actfinish,
        "statusdate": statusdate,
        "longdescription": longdescription,
        "drop_date": drop_date,
        "version": version,
    }
    if include_failurecode:
        row["failurecode"] = failurecode
    return row


def test_both_date_formats_convert_ist_to_utc_and_day_first():
    loc_map = load_cmms_location_map()
    raw = pd.DataFrame([
        _make_row(wonum="WO-1", createdate="2025-11-15 01:37:00"),
        _make_row(wonum="WO-2", createdate="15/11/2025 01:37 AM"),
        _make_row(wonum="WO-3", createdate="22/10/2024 08:47 PM"),
    ])

    clean_df, q_df = clean_cmms_work_orders(raw, loc_map)

    assert len(q_df) == 0
    expected_nov = pd.Timestamp("2025-11-14T20:07:00Z")
    assert clean_df.loc[0, "createdate_utc"] == expected_nov
    assert clean_df.loc[1, "createdate_utc"] == expected_nov
    # 22 Oct 2024 20:47 IST - 5:30 = 22 Oct 2024 15:17 UTC
    assert clean_df.loc[2, "createdate_utc"] == pd.Timestamp("2024-10-22T15:17:00Z")


def test_truncated_statusdate_kept_with_flag():
    loc_map = load_cmms_location_map()
    raw = pd.DataFrame([_make_row(statusdate="11:33.0")])

    clean_df, q_df = clean_cmms_work_orders(raw, loc_map)

    assert len(q_df) == 0
    assert len(clean_df) == 1
    assert pd.isna(clean_df.loc[0, "statusdate_utc"])
    assert clean_df.loc[0, "statusdate_truncated"] == True  # noqa: E712


def test_legacy_location_html_strip_and_optional_failurecode():
    loc_map = load_cmms_location_map()
    raw = pd.DataFrame([
        _make_row(
            location="PLT1-LB-FITC-02",
            longdescription="<div><p>Cal vs ref std.</p></div>",
            include_failurecode=False,
        ),
    ])

    clean_df, q_df = clean_cmms_work_orders(raw, loc_map)

    assert len(q_df) == 0
    assert clean_df.loc[0, "equipment_id"] == "FITC-B2"
    assert clean_df.loc[0, "location_raw"] == "PLT1-LB-FITC-02"
    assert clean_df.loc[0, "notes_text"] == "Cal vs ref std."
    assert clean_df.loc[0, "longdescription"] == "<div><p>Cal vs ref std.</p></div>"
    assert clean_df.loc[0, "failurecode"] is None


def test_wappr_then_comp_current_has_comp_and_history_has_both():
    loc_map = load_cmms_location_map()
    raw = pd.DataFrame([
        _make_row(wonum="WO-1", status="WAPPR", actfinish="", statusdate="2025-11-15 01:37:00", longdescription="", drop_date="2025-11-15"),
        _make_row(wonum="WO-1", status="COMP", actfinish="2025-11-16 01:37:00", statusdate="2025-11-16 01:37:00", drop_date="2025-11-16"),
    ])

    clean_df, q_df = clean_cmms_work_orders(raw, loc_map)
    assert len(q_df) == 0

    current_df, merged = dedupe_cmms_work_orders(clean_df)
    assert merged == 1
    assert len(current_df) == 1
    assert current_df.loc[0, "status"] == "COMP"

    history_df = build_cmms_history(clean_df)
    assert len(history_df) == 2
    assert list(history_df["status"]) == ["WAPPR", "COMP"]


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    loc_map = load_cmms_location_map()
    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/cmms/work_orders.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_cmms_work_orders(raw, loc_map)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True) if q_parts else pd.DataFrame()
    current_df, merged = dedupe_cmms_work_orders(all_clean)
    history_df = build_cmms_history(all_clean)

    assert total_read == len(current_df) + merged + len(all_q)
    assert len(current_df) == 267
    assert len(history_df) == 533
    assert len(all_q) == 0
    assert int(all_clean["statusdate_truncated"].sum()) == 9
