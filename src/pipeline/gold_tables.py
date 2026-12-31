# WHAT: Build the 4 Gold tables from clean Silver tables (pure pandas, no S3). See docs/GOLD_DESIGN.md.
# WHY: Silver gives one clean table per source. Gold applies the business rules ACROSS sources:
#      batch matching (D-012), autoclave matching, netting ERP reversals, spec limits, seal-kit age,
#      and recent alarms. Each Gold table has one grain, so counts are never doubled by a join.
#
# TABLES:
# 1. gold_assemblies       one row per filter assembly (the main table for cart detection and the agent)
# 2. gold_batches          one row per batch (impact, lot clustering)
# 3. gold_station_daily    one row per station per day per metric (detection on the other stations)
# 4. gold_events           one row per event on a timeline (the agent's "what happened around X" tool)
#
# AS OF: Gold is built from the CURRENT Silver tables. Investigations "as of" a past time must use
#        gold_events.available_from or the Silver _history tables (D-017), not the final values here.

from pathlib import Path

import numpy as np
import pandas as pd

SPEC_LIMITS_PATH = Path("data/reference/spec_limits.yaml")
EQUIPMENT_MASTER_PATH = Path("data/reference/equipment_master.csv")

# A normal changeover between batches is 4-9 h; gaps longer than this are shutdowns (DATA_FINDINGS mes #10)
SHUTDOWN_GAP_HOURS = 24
# The post-use test ends 5-30 min BEFORE the MES batch_end (post_use_tests #3), so allow 30 min after it
POST_USE_AFTER_BATCH_END = pd.Timedelta(minutes=30)
# Look-back windows for recent cart alarms before an assembly starts
ALARM_WINDOWS_DAYS = [7, 14]
FILTER_MATERIAL = "FLT-CAP-0.2PES"


# WHAT: Read the flat "key: value" spec limits file into a dict of floats.
# WHY: Limits live in config, not code (SILVER_DESIGN). The file is simple, so no YAML library is needed.
def load_spec_limits(path=SPEC_LIMITS_PATH):
    limits = {}
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        limits[key.strip()] = float(value.strip())
    return limits


# WHAT: Map each cart equipment_id to its line (FITC-A1 -> LINE-A).
def load_cart_lines(path=EQUIPMENT_MASTER_PATH):
    master = pd.read_csv(path, dtype=str)
    return dict(zip(master["equipment_id"], master["line"]))


# WHAT: Make a stable, readable ID for one assembly: "<cart>_<start time UTC>".
def make_assembly_id(equipment_id, cycle_start_utc):
    return f"{equipment_id}_{cycle_start_utc.strftime('%Y%m%dT%H%M%SZ')}"


# WHAT: "value <= limit" that stays missing (NA) when the value is missing.
# WHY: A missing flow is "not recorded", not "in spec". Saying True would hide the gap.
def _within_max(values, limit):
    result = pd.Series(pd.NA, index=values.index, dtype="boolean")
    known = values.notna()
    result[known] = values[known] <= limit
    return result


def _within_min(values, limit):
    result = pd.Series(pd.NA, index=values.index, dtype="boolean")
    known = values.notna()
    result[known] = values[known] >= limit
    return result


# ---------------------------------------------------------------------------------------------
# Matching rules
# ---------------------------------------------------------------------------------------------

# WHAT: Match each assembly to one MES batch on the same line, by time (MES does not know the cart).
# WHY: D-012 + DATA_FINDINGS mes #10. Rule, in order:
#      1. start_inside: assembly start is inside the batch window
#      2. end_inside:   only the assembly end is inside the batch window
#      3. next_after_changeover: assembly is in the gap before a batch, gap <= 24 h -> the NEXT batch
#      4. next_after_shutdown:   same, but the gap is a shutdown (> 24 h) -> the next batch, flagged
#      5. unmatched
#      Checked on the full data: assemblies per batch = net ERP filter count for 1,373 / 1,373 batches.
def match_assemblies_to_batches(assemblies, batches):
    batch_ids = []
    methods = []

    batches = batches.copy()
    batches["_start"] = pd.to_datetime(batches["batch_start"], utc=True)
    batches["_end"] = pd.to_datetime(batches["batch_end"], utc=True)

    for _, row in assemblies.iterrows():
        line_batches = batches[batches["line"] == row["line"]].sort_values("_start")
        start = row["cycle_start_utc"]
        end = row["cycle_end_utc"]

        inside = line_batches[(line_batches["_start"] <= start) & (start <= line_batches["_end"])]
        if len(inside) > 0:
            batch_ids.append(inside.iloc[0]["batch_id"])
            methods.append("start_inside")
            continue

        end_inside = line_batches[(line_batches["_start"] <= end) & (end <= line_batches["_end"])]
        if len(end_inside) > 0:
            batch_ids.append(end_inside.iloc[0]["batch_id"])
            methods.append("end_inside")
            continue

        next_batch = line_batches[line_batches["_start"] > start].head(1)
        previous_batch = line_batches[line_batches["_end"] < start].tail(1)
        if len(next_batch) > 0:
            gap_hours = None
            if len(previous_batch) > 0:
                gap = next_batch.iloc[0]["_start"] - previous_batch.iloc[0]["_end"]
                gap_hours = gap.total_seconds() / 3600
            batch_ids.append(next_batch.iloc[0]["batch_id"])
            if gap_hours is not None and gap_hours <= SHUTDOWN_GAP_HOURS:
                methods.append("next_after_changeover")
            else:
                methods.append("next_after_shutdown")
            continue

        batch_ids.append(None)
        methods.append("unmatched")

    return batch_ids, methods


# WHAT: Match each assembly to the autoclave cycle that sterilised it.
# WHY: The cycle runs between Pre-IT and PUPSIT, so it lies inside the assembly window. AC-01 serves
#      Line A only; AC-02 serves Lines B and C, and 21% of cycles have a blank line (autoclave #9).
#      Rule: 1) same line and inside the window; 2) blank line, right autoclave, inside the window;
#      3) if still more than one candidate, drop cycles already used by the OTHER line; 4) else ambiguous.
#      Never guess: an ambiguous assembly gets no cycle and is labelled so.
def match_autoclave_cycles(assemblies, cycles):
    first_pass = []
    for _, row in assemblies.iterrows():
        right_autoclave = "AC-01" if row["line"] == "LINE-A" else "AC-02"
        window = cycles[
            (cycles["autoclave_id"] == right_autoclave)
            & (cycles["cycle_start_utc"] >= row["cycle_start_utc"])
            & (cycles["cycle_end_utc"] <= row["cycle_end_utc"])
        ]
        same_line = window[window["line"] == row["line"]]
        blank_line = window[window["line"].isna()]

        if len(same_line) == 1:
            first_pass.append((same_line.iloc[0]["cycle_id"], "line_and_time", []))
        elif len(same_line) > 1:
            first_pass.append((None, "ambiguous", list(same_line["cycle_id"])))
        elif len(blank_line) == 1:
            first_pass.append((blank_line.iloc[0]["cycle_id"], "time_only", []))
        elif len(blank_line) > 1:
            first_pass.append((None, "ambiguous", list(blank_line["cycle_id"])))
        else:
            first_pass.append((None, "unmatched", []))

    # Which line already uses each matched cycle
    line_of_cycle = {}
    for (cycle_id, _, _), line in zip(first_pass, assemblies["line"]):
        if cycle_id is not None:
            line_of_cycle[cycle_id] = line

    cycle_ids = []
    methods = []
    for (cycle_id, method, candidates), line in zip(first_pass, assemblies["line"]):
        if method == "ambiguous":
            remaining = []
            for candidate in candidates:
                used_by = line_of_cycle.get(candidate)
                if used_by is None or used_by == line:
                    remaining.append(candidate)
            if len(remaining) == 1:
                cycle_id = remaining[0]
                method = "time_only_after_exclusion"
        cycle_ids.append(cycle_id)
        methods.append(method)

    return cycle_ids, methods


# WHAT: Attach each post-use test to the assembly it tested.
# WHY: The post-use test is done on the filter that was used for filling: the LAST assembly of that cart
#      in that batch. The test belongs to the batch on the same line whose window
#      [batch_start, batch_end + 30 min] contains the test end (post_use_tests #3).
def match_post_use_tests(gold, post_use, batches):
    batches = batches.copy()
    batches["_start"] = pd.to_datetime(batches["batch_start"], utc=True)
    batches["_end"] = pd.to_datetime(batches["batch_end"], utc=True)

    cart_lines = load_cart_lines()
    flow_by_assembly = {}
    attempts_by_assembly = {}
    time_by_assembly = {}

    for _, test in post_use.iterrows():
        line = cart_lines.get(test["equipment_id"])
        test_end = test["test_end_utc"]
        window = batches[
            (batches["line"] == line)
            & (batches["_start"] <= test_end)
            & (test_end <= batches["_end"] + POST_USE_AFTER_BATCH_END)
        ]
        if len(window) == 0:
            continue
        batch_id = window.iloc[0]["batch_id"]

        cart_assemblies = gold[(gold["batch_id"] == batch_id) & (gold["equipment_id"] == test["equipment_id"])]
        if len(cart_assemblies) == 0:
            continue
        last_assembly = cart_assemblies.sort_values("cycle_start_utc").iloc[-1]
        assembly_id = last_assembly["assembly_id"]
        flow_by_assembly[assembly_id] = test["post_use_diff_flow_ml_min"]
        attempts_by_assembly[assembly_id] = test["post_use_attempts"]
        time_by_assembly[assembly_id] = test_end

    return flow_by_assembly, attempts_by_assembly, time_by_assembly


# WHAT: Net ERP filter postings (261 issue minus 262 reversal) per batch and lot.
# WHY: Wrong-lot postings are reversed later (erp #7); only lots with a net quantity > 0 were used.
#      Blank lots (43% of filter issues, erp #6) are counted as "unknown filters", never guessed.
def net_filter_lots(erp):
    filters = erp[erp["material_code"] == FILTER_MATERIAL].copy()
    filters["vendor_lot"] = filters["vendor_lot"].fillna("UNKNOWN")

    net = filters.groupby(["batch_id", "vendor_lot"], as_index=False)["quantity"].sum()
    net = net[net["quantity"] > 0]

    rows = []
    for batch_id, group in net.groupby("batch_id"):
        known = group[group["vendor_lot"] != "UNKNOWN"]
        unknown_count = int(group.loc[group["vendor_lot"] == "UNKNOWN", "quantity"].sum())
        lots = sorted(known["vendor_lot"])
        rows.append({
            "batch_id": batch_id,
            "filter_lots": ";".join(lots) if lots else None,
            "n_filters_net": int(group["quantity"].sum()),
            "n_filters_lot_unknown": unknown_count,
        })
    return pd.DataFrame(rows)


# WHAT: For each assembly, the time since its cart's last seal kit replacement.
# WHY: Flows rise as cart seals wear and reset after a seal kit (data README "Statistics"; cart B2 story).
#      Seal kit work orders = completed CMMS work orders on a cart whose text mentions a seal kit.
#      Before the first seal kit in the data the age is unknown (missing), not zero.
def add_seal_kit_age(gold, work_orders):
    carts = work_orders[
        work_orders["equipment_id"].astype(str).str.startswith("FITC")
        & (work_orders["status"] == "COMP")
    ].copy()
    text = (carts["description"].fillna("") + " " + carts["notes_text"].fillna("")).str.lower()
    seal_kits = carts[text.str.contains("seal kit")].copy()
    seal_kits = seal_kits.dropna(subset=["actfinish_utc"])

    last_kit = []
    for _, row in gold.iterrows():
        earlier = seal_kits[
            (seal_kits["equipment_id"] == row["equipment_id"])
            & (seal_kits["actfinish_utc"] <= row["cycle_start_utc"])
        ]
        if len(earlier) == 0:
            last_kit.append(pd.NaT)
        else:
            last_kit.append(earlier["actfinish_utc"].max())

    gold = gold.copy()
    gold["last_seal_kit_utc"] = pd.to_datetime(pd.Series(last_kit, index=gold.index), utc=True)
    gold["days_since_seal_kit"] = (gold["cycle_start_utc"] - gold["last_seal_kit_utc"]).dt.total_seconds() / 86400

    # Count assemblies on the same cart since that seal kit (this one included)
    counts = []
    for _, row in gold.iterrows():
        if pd.isna(row["last_seal_kit_utc"]):
            counts.append(pd.NA)
            continue
        same_cart = gold[
            (gold["equipment_id"] == row["equipment_id"])
            & (gold["cycle_start_utc"] > row["last_seal_kit_utc"])
            & (gold["cycle_start_utc"] <= row["cycle_start_utc"])
        ]
        counts.append(len(same_cart))
    gold["assemblies_since_seal_kit"] = pd.Series(counts, index=gold.index, dtype="Int64")
    return gold


# WHAT: Count the cart's alarms in the 7 and 14 days before each assembly starts.
# WHY: A burst of A-205 warnings came 2 weeks before cart B2's failure (cart_alarms #8). Summary counts
#      keep one row per assembly instead of joining every alarm row (no fan-out).
def add_recent_alarm_counts(gold, alarms):
    gold = gold.copy()
    for days in ALARM_WINDOWS_DAYS:
        all_counts = []
        leak_counts = []
        for _, row in gold.iterrows():
            start = row["cycle_start_utc"]
            window = alarms[
                (alarms["equipment_id"] == row["equipment_id"])
                & (alarms["alarm_time_utc"] < start)
                & (alarms["alarm_time_utc"] >= start - pd.Timedelta(days=days))
            ]
            all_counts.append(len(window))
            leak_counts.append(int((window["alarm_group"] == "leak_or_stability").sum()))
        gold[f"cart_alarms_{days}d"] = all_counts
        gold[f"leak_stability_alarms_{days}d"] = leak_counts
    return gold


# ---------------------------------------------------------------------------------------------
# Gold tables
# ---------------------------------------------------------------------------------------------

# WHAT: Build gold_assemblies: one row per filter assembly with everything an investigation needs.
def build_gold_assemblies(silver, limits=None):
    if limits is None:
        limits = load_spec_limits()

    assemblies = silver["historian_assembly_summary"].copy()
    batches = silver["mes_batches"].copy()
    cycles = silver["autoclave_cycles"].copy()

    cart_lines = load_cart_lines()
    assemblies["line"] = assemblies["equipment_id"].map(cart_lines)
    assemblies = assemblies.sort_values(["equipment_id", "cycle_start_utc"]).reset_index(drop=True)

    gold = pd.DataFrame({
        "assembly_id": [make_assembly_id(e, s) for e, s in zip(assemblies["equipment_id"], assemblies["cycle_start_utc"])],
        "equipment_id": assemblies["equipment_id"],
        "line": assemblies["line"],
        "cycle_start_utc": assemblies["cycle_start_utc"],
        "cycle_end_utc": assemblies["cycle_end_utc"],
        "preit_diff_flow_ml_min": assemblies["preit_diff_flow_ml_min"],
        "preit_flow_not_recorded": assemblies["preit_flow_not_recorded"],
        "preit_wetting_time_s": assemblies["preit_wetting_time_s"],
        "preit_attempts": assemblies["preit_attempts"],
        "pupsit_diff_flow_ml_min": assemblies["pupsit_diff_flow_ml_min"],
        "pupsit_wetting_time_s": assemblies["pupsit_wetting_time_s"],
        "pupsit_attempts": assemblies["pupsit_attempts"],
    })

    # Spec limits (missing value -> missing result, never "in spec")
    gold["preit_in_spec"] = _within_max(gold["preit_diff_flow_ml_min"], limits["pre_it_max_ml_min"])
    gold["pupsit_in_spec"] = _within_max(gold["pupsit_diff_flow_ml_min"], limits["pupsit_max_ml_min"])
    gold["preit_wetting_ok"] = _within_min(gold["preit_wetting_time_s"], limits["wetting_min_s"])
    gold["pupsit_wetting_ok"] = _within_min(gold["pupsit_wetting_time_s"], limits["wetting_min_s"])

    # Batch (D-012)
    batch_ids, batch_methods = match_assemblies_to_batches(gold, batches)
    gold["batch_id"] = batch_ids
    gold["batch_match_method"] = batch_methods
    batch_info = batches.set_index("batch_id")
    gold["batch_status"] = gold["batch_id"].map(batch_info["status"])
    gold["product"] = gold["batch_id"].map(batch_info["product"])
    gold["shift_crew"] = gold["batch_id"].map(batch_info["shift_crew"])

    # Replacement assembly = not the first assembly of this cart in this batch
    gold["assembly_seq_on_cart_in_batch"] = gold.groupby(["batch_id", "equipment_id"]).cumcount() + 1
    gold["is_replacement"] = gold["assembly_seq_on_cart_in_batch"] > 1

    # Autoclave cycle
    cycle_ids, cycle_methods = match_autoclave_cycles(gold, cycles)
    gold["autoclave_cycle_id"] = cycle_ids
    gold["autoclave_match_method"] = cycle_methods
    cycle_info = cycles.set_index("cycle_id")
    gold["autoclave_id"] = gold["autoclave_cycle_id"].map(cycle_info["autoclave_id"])
    gold["autoclave_max_temp_c"] = gold["autoclave_cycle_id"].map(cycle_info["max_chamber_temp_c"])
    gold["autoclave_hold_min"] = gold["autoclave_cycle_id"].map(cycle_info["hold_time_min"])
    temp_ok = _within_max(gold["autoclave_max_temp_c"], limits["autoclave_temp_max_c"]) & _within_min(
        gold["autoclave_max_temp_c"], limits["autoclave_temp_min_c"]
    )
    # Hold must be at least 30 min (DOMAIN_NOTES); the spec file has no hold key, so 30 is the documented minimum
    hold_ok = _within_min(gold["autoclave_hold_min"], 30.0)
    gold["autoclave_in_spec"] = temp_ok & hold_ok

    # Post-use test (only on the assembly used for filling)
    flows, attempts, times = match_post_use_tests(gold, silver["historian_post_use_tests"], batches)
    gold["post_use_diff_flow_ml_min"] = gold["assembly_id"].map(flows)
    gold["post_use_attempts"] = gold["assembly_id"].map(attempts)
    gold["post_use_test_end_utc"] = pd.to_datetime(gold["assembly_id"].map(times), utc=True)
    gold["post_use_in_spec"] = _within_max(gold["post_use_diff_flow_ml_min"], limits["post_use_max_ml_min"])

    # Filter lots of the batch (ERP does not say which cart got which lot, erp #10)
    lots = net_filter_lots(silver["erp_material_movements"]).set_index("batch_id")
    gold["batch_filter_lots"] = gold["batch_id"].map(lots["filter_lots"])
    gold["batch_filters_lot_unknown"] = gold["batch_id"].map(lots["n_filters_lot_unknown"])

    # Cart age and recent alarms
    gold = add_seal_kit_age(gold, silver["cmms_work_orders"])
    gold = add_recent_alarm_counts(gold, silver["historian_cart_alarms"])

    return gold.reset_index(drop=True)


# WHAT: Build gold_batches: one row per batch.
def build_gold_batches(silver, gold_assemblies, limits=None):
    if limits is None:
        limits = load_spec_limits()

    batches = silver["mes_batches"].copy()
    lots = net_filter_lots(silver["erp_material_movements"])
    qc = silver["qc_incoming_inspection"].set_index("vendor_lot")
    deviations = silver["qms_deviations"]

    rows = []
    for _, batch in batches.iterrows():
        batch_id = batch["batch_id"]
        its_assemblies = gold_assemblies[gold_assemblies["batch_id"] == batch_id]
        its_lots = lots[lots["batch_id"] == batch_id]
        its_deviations = deviations[deviations["batch_id"] == batch_id]

        lot_text = None
        unknown_filters = 0
        min_bubble_point = np.nan
        if len(its_lots) > 0:
            lot_text = its_lots.iloc[0]["filter_lots"]
            if not isinstance(lot_text, str) or lot_text == "":
                lot_text = None
            unknown_filters = int(its_lots.iloc[0]["n_filters_lot_unknown"])
            if lot_text is not None:
                points = []
                for lot in lot_text.split(";"):
                    if lot in qc.index:
                        points.append(qc.loc[lot, "coa_bubble_point_bar"])
                if points:
                    min_bubble_point = min(points)

        post_use = its_assemblies["post_use_diff_flow_ml_min"].dropna()
        post_use_failed = bool((its_assemblies["post_use_in_spec"] == False).any())  # noqa: E712
        has_deviation = len(its_deviations) > 0

        rows.append({
            "batch_id": batch_id,
            "line": batch["line"],
            "product": batch["product"],
            "recipe": batch["recipe"],
            "shift_crew": batch["shift_crew"],
            "batch_start": batch["batch_start"],
            "batch_end": batch["batch_end"],
            "status": batch["status"],
            "tubs_processed": batch["tubs_processed"],
            "total_good": batch["total_good"],
            "rejects": batch["rejects"],
            "comment": batch["comment"],
            "n_assemblies": len(its_assemblies),
            "n_replacement_assemblies": int(its_assemblies["is_replacement"].sum()),
            "any_pupsit_out_of_spec": bool((its_assemblies["pupsit_in_spec"] == False).any()),  # noqa: E712
            "any_autoclave_out_of_spec": bool((its_assemblies["autoclave_in_spec"] == False).any()),  # noqa: E712
            "max_post_use_flow_ml_min": post_use.max() if len(post_use) > 0 else np.nan,
            "post_use_failed": post_use_failed,
            "filter_lots": lot_text,
            "n_filters_lot_unknown": unknown_filters,
            "min_lot_bubble_point_bar": min_bubble_point,
            "deviation_ids": ";".join(sorted(its_deviations["deviation_id"])) if has_deviation else None,
            # D-012: product impact only for COMPLETED batches (cancelled batches made no product)
            "product_at_risk": batch["status"] == "COMPLETED" and (post_use_failed or has_deviation),
        })

    return pd.DataFrame(rows)


# WHAT: Build gold_station_daily: one row per (date, station, metric) for the non-cart stations.
# WHY: Detection on the other stations works on daily summaries. A long format (metric, value) keeps one
#      grain for 4 very different stations instead of a wide table full of empty columns.
def build_gold_station_daily(silver, limits=None):
    if limits is None:
        limits = load_spec_limits()

    parts = []

    # Tyvek removal robots: alarm counts per code, and mean minutes to clear
    tyvek = silver["line_tyvek_removal_alarms"].copy()
    tyvek["date"] = tyvek["alarm_time_utc"].dt.strftime("%Y-%m-%d")
    counts = tyvek.groupby(["date", "robot_id", "line", "alarm_code"]).size().reset_index(name="value")
    counts["metric"] = "alarms_" + counts["alarm_code"]
    counts = counts.rename(columns={"robot_id": "station_id"})
    counts["station_type"] = "tyvek_robot"
    parts.append(counts[["date", "station_type", "station_id", "line", "metric", "value"]])

    cleared = tyvek.groupby(["date", "robot_id", "line"])["cleared_after_min"].mean().reset_index(name="value")
    cleared["metric"] = "mean_cleared_after_min"
    cleared = cleared.rename(columns={"robot_id": "station_id"})
    cleared["station_type"] = "tyvek_robot"
    parts.append(cleared[["date", "station_type", "station_id", "line", "metric", "value"]])

    # Fillers: per needle, mean deviation from target (%), count out of tolerance, count missing weights
    fill = silver["line_filling_checks"].copy()
    fill["date"] = fill["check_time_utc"].dt.strftime("%Y-%m-%d")
    fill["station_id"] = fill["filler_id"] + "-N" + fill["needle"].astype(str)
    fill["dev_pct"] = (fill["fill_weight_mg"] - fill["target_mg"]) / fill["target_mg"] * 100
    fill["out_of_tol"] = fill["dev_pct"].abs() > limits["fill_weight_tolerance_pct"]
    grouped = fill.groupby(["date", "station_id", "line"])
    fill_metrics = {
        "mean_fill_dev_pct": grouped["dev_pct"].mean(),
        "n_fill_out_of_tolerance": grouped["out_of_tol"].sum(),
        "n_fill_weight_missing": grouped["fill_weight_missing"].sum(),
        "n_fill_checks": grouped.size(),
    }
    for metric, series in fill_metrics.items():
        part = series.reset_index(name="value")
        part["metric"] = metric
        part["station_type"] = "filler_needle"
        parts.append(part[["date", "station_type", "station_id", "line", "metric", "value"]])

    # Stoppering stations: mean and max vacuum, counts outside limits
    stop = silver["line_stoppering_checks"].copy()
    stop["date"] = stop["check_time_utc"].dt.strftime("%Y-%m-%d")
    stop["station_id"] = stop["vacuum_pump"] + "-" + stop["station"]
    stop["vac_over"] = stop["vacuum_mbar_abs"] > limits["stopper_vacuum_max_mbar_abs"]
    stop["depth_out"] = (stop["plunger_depth_mm"] < limits["plunger_depth_min_mm"]) | (
        stop["plunger_depth_mm"] > limits["plunger_depth_max_mm"]
    )
    grouped = stop.groupby(["date", "station_id", "line"])
    stop_metrics = {
        "mean_vacuum_mbar_abs": grouped["vacuum_mbar_abs"].mean(),
        "max_vacuum_mbar_abs": grouped["vacuum_mbar_abs"].max(),
        "n_vacuum_over_limit": grouped["vac_over"].sum(),
        "n_plunger_depth_out": grouped["depth_out"].sum(),
    }
    for metric, series in stop_metrics.items():
        part = series.reset_index(name="value")
        part["metric"] = metric
        part["station_type"] = "stoppering_station"
        parts.append(part[["date", "station_type", "station_id", "line", "metric", "value"]])

    # Rooms: mean and max temperature (C), mean humidity, hours recorded (missing hours = 24 - this)
    room = silver["environment_room_conditions"].copy()
    room["date"] = room["timestamp_utc"].dt.strftime("%Y-%m-%d")
    room["station_id"] = "ROOM-" + room["line"]
    grouped = room.groupby(["date", "station_id", "line"])
    room_metrics = {
        "mean_temperature_c": grouped["temperature_c"].mean(),
        "max_temperature_c": grouped["temperature_c"].max(),
        "mean_rel_humidity_pct": grouped["rel_humidity_pct"].mean(),
        "hours_recorded": grouped.size(),
    }
    for metric, series in room_metrics.items():
        part = series.reset_index(name="value")
        part["metric"] = metric
        part["station_type"] = "room"
        parts.append(part[["date", "station_type", "station_id", "line", "metric", "value"]])

    daily = pd.concat(parts, ignore_index=True)
    daily["value"] = daily["value"].astype(float)
    return daily.sort_values(["station_type", "station_id", "date", "metric"]).reset_index(drop=True)


# WHAT: Build gold_events: one row per event on a single timeline.
# WHY: The agent's "what happened to cart B2 around 9 Nov?" tool reads one table instead of five.
#      available_from = when the record became known (arrival for CMMS/QMS versions); "as of" queries
#      must filter on it so the agent never sees the future (e.g. the closed root cause).
def build_gold_events(silver, gold_assemblies, limits=None):
    if limits is None:
        limits = load_spec_limits()

    parts = []

    # Cart alarms
    alarms = silver["historian_cart_alarms"]
    parts.append(pd.DataFrame({
        "event_time_utc": alarms["alarm_time_utc"],
        "available_from": alarms["alarm_time_utc"],
        "equipment_id": alarms["equipment_id"],
        "line": alarms["equipment_id"].map(load_cart_lines()),
        "source": "historian",
        "event_type": "cart_alarm",
        "code": alarms["alarm_code"],
        "text": alarms["alarm_text"],
        "ref_id": None,
    }))

    # Failed or out-of-spec tests on assemblies
    tests = [
        ("pupsit_in_spec", "pupsit_out_of_spec", "cycle_end_utc", "pupsit_diff_flow_ml_min"),
        ("preit_in_spec", "preit_out_of_spec", "cycle_start_utc", "preit_diff_flow_ml_min"),
        ("post_use_in_spec", "post_use_out_of_spec", "post_use_test_end_utc", "post_use_diff_flow_ml_min"),
    ]
    for flag_col, event_type, time_col, flow_col in tests:
        bad = gold_assemblies[gold_assemblies[flag_col] == False]  # noqa: E712
        parts.append(pd.DataFrame({
            "event_time_utc": bad[time_col],
            "available_from": bad[time_col],
            "equipment_id": bad["equipment_id"],
            "line": bad["line"],
            "source": "historian",
            "event_type": event_type,
            "code": None,
            "text": "flow " + bad[flow_col].round(3).astype(str) + " mL/min",
            "ref_id": bad["assembly_id"],
        }))

    # Autoclave cycles out of spec
    cycles = silver["autoclave_cycles"]
    temp = cycles["max_chamber_temp_c"]
    out = cycles[(temp > limits["autoclave_temp_max_c"]) | (temp < limits["autoclave_temp_min_c"])
                 | (cycles["hold_time_min"] < 30.0)]
    parts.append(pd.DataFrame({
        "event_time_utc": out["cycle_end_utc"],
        "available_from": out["cycle_end_utc"],
        "equipment_id": out["autoclave_id"],
        "line": out["line"],
        "source": "autoclave",
        "event_type": "autoclave_out_of_spec",
        "code": out["cycle_result"],
        "text": "max " + out["max_chamber_temp_c"].astype(str) + " C, hold " + out["hold_time_min"].astype(str) + " min",
        "ref_id": out["cycle_id"],
    }))

    # Maintenance: one event per work order version (created, completed)
    wo = silver["cmms_work_orders_history"]
    created = wo[wo["status"] == "WAPPR"]
    parts.append(pd.DataFrame({
        "event_time_utc": created["createdate_utc"],
        "available_from": created["available_from"],
        "equipment_id": created["equipment_id"],
        "line": None,
        "source": "cmms",
        "event_type": "work_order_created",
        "code": created["worktype"],
        "text": created["description"],
        "ref_id": created["wonum"],
    }))
    done = wo[wo["status"] == "COMP"]
    parts.append(pd.DataFrame({
        "event_time_utc": done["actfinish_utc"],
        "available_from": done["available_from"],
        "equipment_id": done["equipment_id"],
        "line": None,
        "source": "cmms",
        "event_type": "work_order_completed",
        "code": done["worktype"],
        "text": done["description"].fillna("") + " | " + done["notes_text"].fillna(""),
        "ref_id": done["wonum"],
    }))

    # Deviations: one event per version (opened with first assessment, closed with root cause)
    dev = silver["qms_deviations_history"]
    opened = dev[dev["status"] == "Open"]
    parts.append(pd.DataFrame({
        "event_time_utc": opened["opened_at_utc"],
        "available_from": opened["available_from"],
        "equipment_id": opened["equipment_id"],
        "line": opened["line"],
        "source": "qms",
        "event_type": "deviation_opened",
        "code": opened["category"],
        "text": opened["initial_assessment"],
        "ref_id": opened["deviation_id"],
    }))
    closed = dev[dev["status"] == "Closed"]
    parts.append(pd.DataFrame({
        "event_time_utc": closed["closed_at_utc"],
        "available_from": closed["available_from"],
        "equipment_id": closed["equipment_id"],
        "line": closed["line"],
        "source": "qms",
        "event_type": "deviation_closed",
        "code": closed["category"],
        "text": closed["root_cause"],
        "ref_id": closed["deviation_id"],
    }))

    # Cancelled batches
    batches = silver["mes_batches"]
    cancelled = batches[batches["status"] == "CANCELLED"]
    cancel_end = pd.to_datetime(cancelled["batch_end"], utc=True)
    parts.append(pd.DataFrame({
        "event_time_utc": cancel_end,
        "available_from": cancelled["available_from"],
        "equipment_id": None,
        "line": cancelled["line"],
        "source": "mes",
        "event_type": "batch_cancelled",
        "code": cancelled["status"],
        "text": cancelled["comment"],
        "ref_id": cancelled["batch_id"],
    }))

    events = pd.concat([p for p in parts if not p.empty], ignore_index=True)
    events["event_time_utc"] = pd.to_datetime(events["event_time_utc"], utc=True)
    events["available_from"] = pd.to_datetime(events["available_from"], utc=True)
    # The record cannot be known before the event happened
    events["available_from"] = events[["event_time_utc", "available_from"]].max(axis=1)
    events = events.sort_values(["event_time_utc", "source", "event_type"]).reset_index(drop=True)
    events.insert(0, "event_id", ["EV-" + str(i + 1).zfill(6) for i in range(len(events))])
    return events


# WHAT: Build all 4 Gold tables from a dict of Silver tables.
def build_all_gold(silver, limits=None):
    if limits is None:
        limits = load_spec_limits()
    assemblies = build_gold_assemblies(silver, limits)
    return {
        "gold_assemblies": assemblies,
        "gold_batches": build_gold_batches(silver, assemblies, limits),
        "gold_station_daily": build_gold_station_daily(silver, limits),
        "gold_events": build_gold_events(silver, assemblies, limits),
    }
