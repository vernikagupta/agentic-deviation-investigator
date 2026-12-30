# WHAT: Unit & acceptance tests for src/pipeline/silver_mes_batches.py (SILVER_DESIGN.md §12.2, D-017).

from pathlib import Path

import pandas as pd
import pytest

from src.pipeline.silver_mes_batches import (
    build_mes_history,
    clean_mes_batches,
    dedupe_mes_batches,
    find_line_overlaps,
)


def _sample_mes_df():
    return pd.DataFrame([
        # Batch B556224 IN_PROGRESS arriving LATE (drop_date 2025-11-06 > 2025-11-04!)
        {
            "batch_id": "B556224",
            "line": "LINE-B",
            "product": "PRD-320",
            "recipe": "RCP-320-v1",
            "shift_crew": "B-CREW1",
            "batch_start": "2025-11-03T06:30:00Z",
            "batch_end": "",
            "status": "IN_PROGRESS",
            "tubs_processed": "",
            "total_good": "",
            "rejects": "",
            "comment": "",
            "record_updated_at": "2025-11-03T06:30:00Z",
            "drop_date": "2025-11-06",
            "version": "1",
        },
        # Same batch COMPLETED (earlier drop_date 2025-11-04, NEWER record_updated_at!)
        {
            "batch_id": "B556224",
            "line": "LINE-B",
            "product": "PRD-320",
            "recipe": "RCP-320-v1",
            "shift_crew": "B-CREW1",
            "batch_start": "2025-11-03T06:30:00Z",
            "batch_end": "2025-11-04T09:51:00Z",
            "status": "COMPLETED",
            "tubs_processed": "2000",
            "total_good": "320000",
            "rejects": "1000",
            "comment": "",
            "record_updated_at": "2025-11-04T09:51:00Z",
            "drop_date": "2025-11-04",
            "version": "1",
        },
        # Test batch -> QUARANTINE
        {
            "batch_id": "B000000",
            "line": "LINE-B",
            "product": "PRD-320",
            "recipe": "RCP-320-v1",
            "shift_crew": "B-CREW1",
            "batch_start": "2025-11-01T08:00:00Z",
            "batch_end": "",
            "status": "TEST",
            "tubs_processed": "",
            "total_good": "",
            "rejects": "",
            "comment": "",
            "record_updated_at": "2025-11-01T08:00:00Z",
            "drop_date": "2025-11-01",
            "version": "1",
        },
        # Placeholder -> QUARANTINE
        {
            "batch_id": "NA-PENDING",
            "line": "LINE-B",
            "product": "",
            "recipe": "",
            "shift_crew": "",
            "batch_start": "2025-11-02T08:00:00Z",
            "batch_end": "",
            "status": "",
            "tubs_processed": "",
            "total_good": "",
            "rejects": "",
            "comment": "",
            "record_updated_at": "2025-11-02T08:00:00Z",
            "drop_date": "2025-11-02",
            "version": "1",
        },
    ])


def test_late_in_progress_never_overwrites_completed_and_history_keeps_both():
    raw = _sample_mes_df()
    clean_df, q_df = clean_mes_batches(raw)

    assert len(clean_df) == 2
    assert len(q_df) == 2
    assert list(q_df["reason"]) == ["test batch", "pending ID"]

    # Current table: COMPLETED MUST win because record_updated_at (Nov 4) > (Nov 3)
    current_df, merged = dedupe_mes_batches(clean_df)
    assert merged == 1
    assert len(current_df) == 1
    assert current_df.loc[0, "status"] == "COMPLETED"
    assert current_df.loc[0, "tubs_processed"] == 2000

    # History table (D-017): BOTH IN_PROGRESS and COMPLETED preserved for "as of" queries
    # available_from uses ARRIVAL time (drop_date/ingested_at), NOT record_updated_at!
    # So late IN_PROGRESS (written Nov 3, arrived drop_date Nov 6) is NOT visible on Nov 5 — only COMPLETED (arrived Nov 4)!
    history_df = build_mes_history(clean_df)
    assert len(history_df) == 2

    as_of_nov_5 = pd.Timestamp("2025-11-05T12:00:00Z")
    visible_nov_5 = history_df[history_df["available_from"] <= as_of_nov_5]
    assert len(visible_nov_5) == 1
    assert visible_nov_5.iloc[0]["status"] == "COMPLETED"

    as_of_nov_7 = pd.Timestamp("2025-11-07T00:00:00Z")
    visible_nov_7 = history_df[history_df["available_from"] <= as_of_nov_7]
    assert len(visible_nov_7) == 2


def test_find_line_overlaps_detects_overlap():
    df = pd.DataFrame([
        {
            "batch_id": "B1",
            "line": "LINE-A",
            "batch_start": pd.Timestamp("2025-01-01T00:00:00Z"),
            "batch_end": pd.Timestamp("2025-01-02T10:00:00Z"),
        },
        {
            "batch_id": "B2",
            "line": "LINE-A",
            "batch_start": pd.Timestamp("2025-01-02T08:00:00Z"),
            "batch_end": pd.Timestamp("2025-01-03T10:00:00Z"),
        },
    ])
    overlaps = find_line_overlaps(df)
    assert overlaps == [("LINE-A", "B1", "B2")]


def test_full_local_dataset_matches_expected_counts():
    drops_dir = Path("data/raw/drops")
    if not drops_dir.exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")

    clean_parts = []
    q_parts = []
    total_read = 0

    for csv_path in sorted(drops_dir.glob("*/mes/batches.csv")):
        drop_date = csv_path.parts[-3]
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = drop_date
        raw["version"] = "1"
        total_read += len(raw)

        c_df, q_df = clean_mes_batches(raw)
        if not c_df.empty:
            clean_parts.append(c_df)
        if not q_df.empty:
            q_parts.append(q_df)

    all_clean = pd.concat(clean_parts, ignore_index=True)
    all_q = pd.concat(q_parts, ignore_index=True)
    current_df, merged = dedupe_mes_batches(all_clean)

    # Exact walkthrough counts (SILVER_DESIGN.md §12.2)
    assert total_read == len(current_df) + merged + len(all_q)
    assert total_read == 2749
    assert len(current_df) == 1373
    assert len(all_q) == 3
    assert int((current_df["status"] == "COMPLETED").sum()) == 1360
    assert int((current_df["status"] == "CANCELLED").sum()) == 13
    assert find_line_overlaps(current_df) == []
