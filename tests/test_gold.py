# WHAT: Unit & acceptance tests for the Gold layer (src/pipeline/gold_tables.py, src/pipeline/build_gold.py).
# WHY: Proves each business rule on small hand-made tables (batch matching, autoclave matching, post-use
#      attachment, ERP netting, seal-kit age, recent alarms, missing-stays-missing limits, product at risk,
#      "as of" available_from), the gate checks, the S3 publish/switch, and the full local counts.

import io
import json
from pathlib import Path

import pandas as pd
import pytest
from botocore.exceptions import ClientError

from src.pipeline import build_gold
from src.pipeline.gold_tables import (
    build_all_gold,
    build_gold_assemblies,
    load_spec_limits,
    match_assemblies_to_batches,
    net_filter_lots,
)


def ts(text):
    return pd.Timestamp(text, tz="UTC")


# ---------- a small, complete Silver set for Line A ----------

def make_silver():
    # Batch B1: 1 Nov 06:00 -> 2 Nov 12:00. Changeover 8 h. Batch B2: 2 Nov 20:00 -> 3 Nov 20:00.
    batches = pd.DataFrame([
        {"batch_id": "B1", "line": "LINE-A", "product": "PRD-210", "recipe": "R1", "shift_crew": "A-CREW1",
         "batch_start": ts("2025-11-01 06:00"), "batch_end": "2025-11-02T12:00:00Z", "status": "COMPLETED",
         "tubs_processed": 100, "total_good": 16000, "rejects": 10, "comment": None,
         "available_from": ts("2025-11-02 00:00")},
        {"batch_id": "B2", "line": "LINE-A", "product": "PRD-210", "recipe": "R1", "shift_crew": "A-CREW2",
         "batch_start": ts("2025-11-02 20:00"), "batch_end": "2025-11-03T20:00:00Z", "status": "COMPLETED",
         "tubs_processed": 100, "total_good": 16000, "rejects": 10, "comment": None,
         "available_from": ts("2025-11-03 00:00")},
    ])

    def assembly(cart, start, end, pupsit, preit=0.7):
        return {
            "equipment_id": cart, "cycle_start_utc": ts(start), "cycle_end_utc": ts(end),
            "preit_diff_flow_ml_min": preit, "preit_flow_not_recorded": preit is None,
            "preit_wetting_time_s": 85.0, "preit_attempts": 1,
            "pupsit_diff_flow_ml_min": pupsit, "pupsit_wetting_time_s": 90.0, "pupsit_attempts": 1,
        }

    assemblies = pd.DataFrame([
        assembly("FITC-A1", "2025-11-01 07:00", "2025-11-01 12:30", 3.0),    # start inside B1
        assembly("FITC-A2", "2025-11-01 07:05", "2025-11-01 12:35", 3.1),    # start inside B1
        assembly("FITC-A1", "2025-11-02 14:00", "2025-11-02 19:30", 4.6),    # changeover gap -> next batch B2
        assembly("FITC-A1", "2025-11-02 19:40", "2025-11-03 01:00", 3.2),    # replacement on A1 in B2
        assembly("FITC-A2", "2025-11-02 14:10", "2025-11-02 19:40", 3.0, preit=None),
    ])

    cycles = pd.DataFrame([
        {"autoclave_id": "AC-01", "cycle_id": "C1", "cycle_start_utc": ts("2025-11-01 08:00"),
         "cycle_end_utc": ts("2025-11-01 11:50"), "max_chamber_temp_c": 122.0, "hold_time_min": 31.0,
         "line": "LINE-A", "cycle_result": "COMPLETE"},
        {"autoclave_id": "AC-01", "cycle_id": "C2", "cycle_start_utc": ts("2025-11-02 15:00"),
         "cycle_end_utc": ts("2025-11-02 18:50"), "max_chamber_temp_c": 128.0, "hold_time_min": 45.0,
         "line": None, "cycle_result": "COMPLETE"},
    ])

    post_use = pd.DataFrame([
        {"equipment_id": "FITC-A1", "test_end_utc": ts("2025-11-02 11:45"),
         "post_use_diff_flow_ml_min": 3.5, "post_use_attempts": 1},
        {"equipment_id": "FITC-A1", "test_end_utc": ts("2025-11-03 19:40"),
         "post_use_diff_flow_ml_min": 4.6, "post_use_attempts": 3},
    ])

    erp = pd.DataFrame([
        {"batch_id": "B1", "material_code": "FLT-CAP-0.2PES", "vendor_lot": "VL1-1025", "quantity": 1},
        {"batch_id": "B1", "material_code": "FLT-CAP-0.2PES", "vendor_lot": None, "quantity": 1},
        {"batch_id": "B2", "material_code": "FLT-CAP-0.2PES", "vendor_lot": "VL2-0816Y2", "quantity": 1},
        {"batch_id": "B2", "material_code": "FLT-CAP-0.2PES", "vendor_lot": "VL2-0816Y2", "quantity": -1},
        {"batch_id": "B2", "material_code": "FLT-CAP-0.2PES", "vendor_lot": "VL1-1025", "quantity": 1},
        {"batch_id": "B2", "material_code": "FLT-CAP-0.2PES", "vendor_lot": "VL1-1025", "quantity": 1},
        {"batch_id": "B2", "material_code": "SYR-1ML-NEST160", "vendor_lot": "SY-1", "quantity": 100},
    ])

    qc = pd.DataFrame([{"vendor_lot": "VL1-1025", "coa_bubble_point_bar": 3.58}])

    wo_current = pd.DataFrame([
        {"wonum": "W1", "equipment_id": "FITC-A1", "status": "COMP", "worktype": "PM",
         "description": "Annual seal kit", "notes_text": "Annual seal kit rplcd per PM schedule.",
         "createdate_utc": ts("2025-10-01 08:00"), "actfinish_utc": ts("2025-10-01 10:00"),
         "available_from": ts("2025-10-02 00:00")},
    ])
    wo_history = pd.concat([
        wo_current.assign(status="WAPPR", actfinish_utc=pd.NaT, notes_text=None,
                          available_from=ts("2025-10-01 00:00")),
        wo_current,
    ], ignore_index=True)

    alarms = pd.DataFrame([
        {"equipment_id": "FITC-A1", "alarm_time_utc": ts("2025-10-28 10:00"), "alarm_code": "A-205",
         "alarm_text": "Pressure stability warning", "alarm_group": "leak_or_stability"},
        {"equipment_id": "FITC-A1", "alarm_time_utc": ts("2025-10-20 10:00"), "alarm_code": "A-101",
         "alarm_text": "Low supply air pressure (transient)", "alarm_group": "supply"},
    ])

    dev_open = {
        "deviation_id": "DEV-1", "batch_id": "B2", "status": "Open", "opened_at_utc": ts("2025-11-02 20:00"),
        "closed_at_utc": pd.NaT, "available_from": ts("2025-11-05 00:00"), "equipment_id": "FITC-A1",
        "line": "LINE-A", "category": "Filter integrity test failure",
        "initial_assessment": "Suspect filter capsule lot quality", "root_cause": None,
    }
    dev_closed = dict(dev_open, status="Closed", closed_at_utc=ts("2025-11-20 10:00"),
                      available_from=ts("2025-11-21 00:00"), root_cause="Worn inlet seal")
    qms_history = pd.DataFrame([dev_open, dev_closed])
    qms_current = pd.DataFrame([dev_closed])

    tyvek = pd.DataFrame([
        {"robot_id": "TRR-A", "line": "LINE-A", "alarm_time_utc": ts("2025-11-01 10:00"), "alarm_code": "TRR-103",
         "cleared_after_min": 2.0},
        {"robot_id": "TRR-A", "line": "LINE-A", "alarm_time_utc": ts("2025-11-01 11:00"), "alarm_code": "TRR-103",
         "cleared_after_min": 4.0},
    ])
    filling = pd.DataFrame([
        {"filler_id": "FILLER-A", "line": "LINE-A", "check_time_utc": ts("2025-11-01 10:00"), "needle": 7,
         "fill_weight_mg": 990.0, "fill_weight_missing": False, "target_mg": 1020.0},
        {"filler_id": "FILLER-A", "line": "LINE-A", "check_time_utc": ts("2025-11-01 10:30"), "needle": 7,
         "fill_weight_mg": None, "fill_weight_missing": True, "target_mg": 1020.0},
    ])
    stoppering = pd.DataFrame([
        {"vacuum_pump": "VAC-A", "station": "ST-1", "line": "LINE-A", "check_time_utc": ts("2025-11-01 10:00"),
         "vacuum_mbar_abs": 160.0, "plunger_depth_mm": 8.0},
    ])
    room = pd.DataFrame([
        {"line": "LINE-A", "timestamp_utc": ts("2025-11-01 10:00"), "temperature_c": 21.0, "rel_humidity_pct": 40.0},
        {"line": "LINE-A", "timestamp_utc": ts("2025-11-01 11:00"), "temperature_c": 23.0, "rel_humidity_pct": 42.0},
    ])

    return {
        "historian_assembly_summary": assemblies,
        "historian_post_use_tests": post_use,
        "historian_cart_alarms": alarms,
        "mes_batches": batches,
        "erp_material_movements": erp,
        "qc_incoming_inspection": qc,
        "autoclave_cycles": cycles,
        "cmms_work_orders": wo_current,
        "cmms_work_orders_history": wo_history,
        "qms_deviations": qms_current,
        "qms_deviations_history": qms_history,
        "line_tyvek_removal_alarms": tyvek,
        "line_filling_checks": filling,
        "line_stoppering_checks": stoppering,
        "environment_room_conditions": room,
    }


@pytest.fixture
def gold():
    return build_all_gold(make_silver(), load_spec_limits())


def _row(gold_assemblies, cart, start):
    match = gold_assemblies[(gold_assemblies["equipment_id"] == cart) & (gold_assemblies["cycle_start_utc"] == ts(start))]
    assert len(match) == 1
    return match.iloc[0]


# ---------- gold_assemblies ----------

def test_one_row_per_assembly_no_fan_out(gold):
    assert len(gold["gold_assemblies"]) == 5
    assert gold["gold_assemblies"]["assembly_id"].is_unique


def test_batch_matching_rules(gold):
    a = gold["gold_assemblies"]
    first = _row(a, "FITC-A1", "2025-11-01 07:00")
    assert first["batch_id"] == "B1"
    assert first["batch_match_method"] == "start_inside"
    gap = _row(a, "FITC-A1", "2025-11-02 14:00")
    assert gap["batch_id"] == "B2"
    assert gap["batch_match_method"] == "next_after_changeover"


def test_assembly_after_a_long_shutdown_is_flagged():
    silver = make_silver()
    # Move batch B2 so the gap after B1 is 3 days (a shutdown)
    silver["mes_batches"].loc[1, "batch_start"] = ts("2025-11-05 12:00")
    silver["mes_batches"].loc[1, "batch_end"] = "2025-11-06T12:00:00Z"
    ids, methods = match_assemblies_to_batches(
        pd.DataFrame([{"line": "LINE-A", "cycle_start_utc": ts("2025-11-04 08:00"),
                       "cycle_end_utc": ts("2025-11-04 13:00")}]),
        silver["mes_batches"],
    )
    assert ids == ["B2"]
    assert methods == ["next_after_shutdown"]


def test_replacement_assembly_is_marked(gold):
    a = gold["gold_assemblies"]
    assert bool(_row(a, "FITC-A1", "2025-11-02 14:00")["is_replacement"]) is False
    assert bool(_row(a, "FITC-A1", "2025-11-02 19:40")["is_replacement"]) is True


def test_autoclave_match_and_out_of_spec(gold):
    a = gold["gold_assemblies"]
    first = _row(a, "FITC-A1", "2025-11-01 07:00")
    assert first["autoclave_cycle_id"] == "C1"
    assert first["autoclave_match_method"] == "line_and_time"
    assert bool(first["autoclave_in_spec"]) is True
    hot = _row(a, "FITC-A1", "2025-11-02 14:00")
    assert hot["autoclave_cycle_id"] == "C2"
    assert hot["autoclave_match_method"] == "time_only"
    assert bool(hot["autoclave_in_spec"]) is False


def test_spec_flags_and_missing_value_stays_missing(gold):
    a = gold["gold_assemblies"]
    assert bool(_row(a, "FITC-A1", "2025-11-02 14:00")["pupsit_in_spec"]) is False   # 4.6 > 4.2
    assert bool(_row(a, "FITC-A1", "2025-11-01 07:00")["pupsit_in_spec"]) is True
    assert pd.isna(_row(a, "FITC-A2", "2025-11-02 14:10")["preit_in_spec"])          # not recorded


def test_post_use_goes_to_last_assembly_of_the_cart_in_the_batch(gold):
    a = gold["gold_assemblies"]
    assert _row(a, "FITC-A1", "2025-11-01 07:00")["post_use_diff_flow_ml_min"] == 3.5
    # In B2, cart A1 had 2 assemblies; the test belongs to the replacement (the one used for filling)
    assert pd.isna(_row(a, "FITC-A1", "2025-11-02 14:00")["post_use_diff_flow_ml_min"])
    last = _row(a, "FITC-A1", "2025-11-02 19:40")
    assert last["post_use_diff_flow_ml_min"] == 4.6
    assert bool(last["post_use_in_spec"]) is False


def test_seal_kit_age_and_recent_alarms(gold):
    first = _row(gold["gold_assemblies"], "FITC-A1", "2025-11-01 07:00")
    assert first["days_since_seal_kit"] == pytest.approx(30.875)
    assert first["assemblies_since_seal_kit"] == 1
    assert first["cart_alarms_14d"] == 2
    assert first["leak_stability_alarms_7d"] == 1
    # Cart A2 has no seal kit in the data: age unknown, not zero
    assert pd.isna(_row(gold["gold_assemblies"], "FITC-A2", "2025-11-01 07:05")["days_since_seal_kit"])


def test_net_filter_lots_removes_reversed_lot_and_counts_unknown():
    lots = net_filter_lots(make_silver()["erp_material_movements"]).set_index("batch_id")
    assert lots.loc["B1", "filter_lots"] == "VL1-1025"
    assert lots.loc["B1", "n_filters_lot_unknown"] == 1
    assert lots.loc["B2", "filter_lots"] == "VL1-1025"   # the reversed VL2-0816Y2 is gone
    assert lots.loc["B2", "n_filters_net"] == 2


# ---------- gold_batches ----------

def test_batches_summary_and_product_at_risk(gold):
    b = gold["gold_batches"].set_index("batch_id")
    assert len(b) == 2
    assert b.loc["B1", "n_assemblies"] == 2
    assert bool(b.loc["B1", "product_at_risk"]) is False
    assert b.loc["B2", "n_replacement_assemblies"] == 1
    assert bool(b.loc["B2", "post_use_failed"]) is True
    assert b.loc["B2", "deviation_ids"] == "DEV-1"
    assert bool(b.loc["B2", "product_at_risk"]) is True
    assert b.loc["B2", "min_lot_bubble_point_bar"] == 3.58


def test_cancelled_batch_is_never_product_at_risk():
    silver = make_silver()
    silver["mes_batches"].loc[1, "status"] = "CANCELLED"
    gold = build_all_gold(silver, load_spec_limits())
    assert bool(gold["gold_batches"].set_index("batch_id").loc["B2", "product_at_risk"]) is False


# ---------- gold_station_daily ----------

def test_station_daily_metrics(gold):
    d = gold["gold_station_daily"].set_index(["station_id", "metric"])["value"]
    assert d[("TRR-A", "alarms_TRR-103")] == 2
    assert d[("TRR-A", "mean_cleared_after_min")] == 3.0
    assert d[("FILLER-A-N7", "n_fill_out_of_tolerance")] == 1        # 990 vs 1020 = -2.9%
    assert d[("FILLER-A-N7", "n_fill_weight_missing")] == 1
    assert d[("VAC-A-ST-1", "n_vacuum_over_limit")] == 1
    assert d[("ROOM-LINE-A", "max_temperature_c")] == 23.0
    assert d[("ROOM-LINE-A", "hours_recorded")] == 2


# ---------- gold_events ----------

def test_events_keep_both_deviation_versions_with_available_from(gold):
    e = gold["gold_events"]
    opened = e[e["event_type"] == "deviation_opened"].iloc[0]
    closed = e[e["event_type"] == "deviation_closed"].iloc[0]
    assert opened["text"] == "Suspect filter capsule lot quality"
    assert closed["text"] == "Worn inlet seal"
    # "As of" 10 Nov: the opened version is known, the root cause is not
    as_of = ts("2025-11-10 00:00")
    known = e[e["available_from"] <= as_of]
    assert "deviation_opened" in set(known["event_type"])
    assert "deviation_closed" not in set(known["event_type"])


def test_events_include_failures_autoclave_and_maintenance(gold):
    types = set(gold["gold_events"]["event_type"])
    assert {"pupsit_out_of_spec", "post_use_out_of_spec", "autoclave_out_of_spec",
            "work_order_created", "work_order_completed", "cart_alarm"} <= types
    assert gold["gold_events"]["event_id"].is_unique


# ---------- gates and S3 publish ----------

def test_gate_catches_duplicate_keys_and_fan_out():
    silver = make_silver()
    gold = build_all_gold(silver, load_spec_limits())
    doubled = pd.concat([gold["gold_assemblies"], gold["gold_assemblies"].head(1)], ignore_index=True)
    failures = build_gold.run_gold_gate_checks("gold_assemblies", doubled, silver)
    assert any("duplicate keys" in f for f in failures)
    assert any("expected 5" in f for f in failures)


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType=None, IfNoneMatch=None):
        if IfNoneMatch == "*" and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed", "Message": "exists"}}, "PutObject")
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)


def _seed_silver(s3, silver):
    for name, df in silver.items():
        buf = io.BytesIO()
        df.to_parquet(buf, index=False, engine="pyarrow")
        s3.objects[f"silver/{name}/run=1/part.parquet"] = buf.getvalue()
        s3.objects[f"silver/{name}/_current.json"] = json.dumps({"path": "run=1"}).encode("utf-8")


def test_run_gold_publishes_switches_and_releases_lock():
    s3 = FakeS3()
    _seed_silver(s3, make_silver())
    summary = build_gold.run_gold(s3, bucket="test")
    assert summary["switched"] is True
    assert summary["gate_failures"] == []
    assert len(build_gold.read_gold_table(s3, "test", "gold_assemblies")) == 5
    assert build_gold.GOLD_LOCK_KEY not in s3.objects
    assert any(k.startswith("gold/_runs/") for k in s3.objects)


def test_run_gold_stops_when_a_silver_table_is_missing():
    s3 = FakeS3()
    silver = make_silver()
    del silver["qms_deviations"]
    _seed_silver(s3, silver)
    with pytest.raises(RuntimeError, match="qms_deviations"):
        build_gold.run_gold(s3, bucket="test")
    assert build_gold.GOLD_LOCK_KEY not in s3.objects   # lock released even on failure


def test_run_gold_skips_when_locked():
    s3 = FakeS3()
    s3.objects[build_gold.GOLD_LOCK_KEY] = b"{}"
    assert build_gold.run_gold(s3, bucket="test")["status"] == "skipped_locked"


# ---------- full local data (skipped in CI) ----------

def test_full_local_dataset_gold_counts():
    if not Path("data/raw/drops").exists():
        pytest.skip("data/raw/drops not generated in this environment (CI)")
    from src.pipeline.local_silver import build_local_silver

    silver = build_local_silver()
    gold = build_all_gold(silver, load_spec_limits())
    a = gold["gold_assemblies"]
    b = gold["gold_batches"]

    assert len(a) == 2776
    assert len(b) == 1373
    assert a["batch_id"].notna().all()
    # Independent check: assemblies per batch = net filters issued in ERP, for every batch
    lots = net_filter_lots(silver["erp_material_movements"]).set_index("batch_id")
    per_batch = a.groupby("batch_id").size()
    assert (per_batch.reindex(lots.index) == lots["n_filters_net"]).all()
    assert a["post_use_diff_flow_ml_min"].notna().sum() == 2720
    assert (a["post_use_in_spec"] == False).sum() == 2  # noqa: E712
    assert (a["autoclave_match_method"] == "ambiguous").sum() == 10
    for name, key in build_gold.GOLD_KEYS.items():
        assert not gold[name].duplicated(subset=key).any()


def test_run_gold_takes_over_a_stale_lock():
    from datetime import datetime, timedelta, timezone

    s3 = FakeS3()
    _seed_silver(s3, make_silver())
    old = datetime.now(timezone.utc) - timedelta(hours=3)
    s3.objects[build_gold.GOLD_LOCK_KEY] = json.dumps({"run_id": "dead", "started_at": old.isoformat()}).encode()
    summary = build_gold.run_gold(s3, bucket="test")
    assert summary["switched"] is True
    assert build_gold.GOLD_LOCK_KEY not in s3.objects
