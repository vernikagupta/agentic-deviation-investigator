# WHAT: Build all Silver tables in memory from the local drop files (data/raw/drops), without S3.
# WHY: Gold tests and local analysis need the same clean tables as production Silver, but CI and laptops
#      should not need AWS. This runs the SAME cleaners and dedupe functions the S3 runner uses, so the
#      result matches what build_silver.py writes (all files treated as version 1).
#
# FLOW:
# 1. For each table: read every daily CSV as text (like Bronze), add drop_date and version = "1".
# 2. Run the table's cleaner, then its dedupe function.
# 3. For changing tables (MES, CMMS, QMS) also build the _history table.
# 4. Return a dict {table_name: DataFrame}.

from pathlib import Path

import pandas as pd

from src.pipeline.silver_assembly_summary import (
    clean_assembly_summary,
    dedupe_assemblies,
    load_cart_alias_map,
)
from src.pipeline.silver_autoclave_cycles import clean_autoclave_cycles, dedupe_autoclave_cycles
from src.pipeline.silver_cart_alarms import clean_cart_alarms, dedupe_cart_alarms
from src.pipeline.silver_cmms_work_orders import (
    build_cmms_history,
    clean_cmms_work_orders,
    dedupe_cmms_work_orders,
)
from src.pipeline.silver_erp_movements import clean_erp_movements, dedupe_erp_movements
from src.pipeline.silver_filling_checks import clean_filling_checks, dedupe_filling_checks
from src.pipeline.silver_mes_batches import build_mes_history, clean_mes_batches, dedupe_mes_batches
from src.pipeline.silver_post_use_tests import clean_post_use_tests, dedupe_post_use_tests
from src.pipeline.silver_qc_incoming import clean_qc_incoming, dedupe_qc_incoming
from src.pipeline.silver_qms_deviations import (
    build_qms_history,
    clean_qms_deviations,
    dedupe_qms_deviations,
)
from src.pipeline.silver_room_conditions import clean_room_conditions, dedupe_room_conditions
from src.pipeline.silver_stoppering_checks import clean_stoppering_checks, dedupe_stoppering_checks
from src.pipeline.silver_tyvek_alarms import clean_tyvek_alarms, dedupe_tyvek_alarms

DROPS_DIR = Path("data/raw/drops")


# WHAT: Read every daily CSV for one source table and run cleaner + dedupe on it.
# WHY: Same steps as the S3 runner, so local results match production Silver.
def build_local_table(file_pattern, clean_fn, dedupe_fn, history_fn=None, drops_dir=DROPS_DIR):
    clean_parts = []
    for csv_path in sorted(Path(drops_dir).glob(file_pattern)):
        raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        raw["drop_date"] = csv_path.parts[-3]
        raw["version"] = "1"
        clean_df, _ = clean_fn(raw)
        if not clean_df.empty:
            clean_parts.append(clean_df)

    if not clean_parts:
        return pd.DataFrame(), pd.DataFrame()

    all_clean = pd.concat(clean_parts, ignore_index=True)
    current, _ = dedupe_fn(all_clean)
    history = pd.DataFrame()
    if history_fn is not None:
        history = history_fn(all_clean)
    return current, history


# WHAT: Build every Silver table from the local drops and return them by name.
# WHY: One call gives Gold (and notebooks) the full clean data set.
def build_local_silver(drops_dir=DROPS_DIR, include_signals=False):
    cart_map = load_cart_alias_map()
    tables = {}

    specs = [
        ("historian_assembly_summary", "*/historian/assembly_summary.csv",
         lambda df: clean_assembly_summary(df, cart_map), dedupe_assemblies, None),
        ("historian_post_use_tests", "*/historian/post_use_tests.csv",
         lambda df: clean_post_use_tests(df, cart_map), dedupe_post_use_tests, None),
        ("historian_cart_alarms", "*/historian/cart_alarms.csv",
         lambda df: clean_cart_alarms(df, cart_map), dedupe_cart_alarms, None),
        ("mes_batches", "*/mes/batches.csv", clean_mes_batches, dedupe_mes_batches, build_mes_history),
        ("erp_material_movements", "*/erp/material_movements.csv", clean_erp_movements, dedupe_erp_movements, None),
        ("qc_incoming_inspection", "*/qc/incoming_inspection.csv", clean_qc_incoming, dedupe_qc_incoming, None),
        ("autoclave_cycles", "*/autoclave/cycles.csv", clean_autoclave_cycles, dedupe_autoclave_cycles, None),
        ("cmms_work_orders", "*/cmms/work_orders.csv", clean_cmms_work_orders, dedupe_cmms_work_orders,
         build_cmms_history),
        ("qms_deviations", "*/qms/deviations.csv",
         lambda df: clean_qms_deviations(df, cart_map), dedupe_qms_deviations, build_qms_history),
        ("line_tyvek_removal_alarms", "*/line/tyvek_removal_alarms.csv", clean_tyvek_alarms, dedupe_tyvek_alarms,
         None),
        ("line_filling_checks", "*/line/filling_checks.csv", clean_filling_checks, dedupe_filling_checks, None),
        ("line_stoppering_checks", "*/line/stoppering_checks.csv", clean_stoppering_checks,
         dedupe_stoppering_checks, None),
        ("environment_room_conditions", "*/environment/room_conditions.csv", clean_room_conditions,
         dedupe_room_conditions, None),
    ]

    for table_name, pattern, clean_fn, dedupe_fn, history_fn in specs:
        current, history = build_local_table(pattern, clean_fn, dedupe_fn, history_fn, drops_dir)
        tables[table_name] = current
        if history_fn is not None:
            tables[table_name + "_history"] = history

    # The 2.1M-row signals table is slow to build and Gold does not need it yet
    if include_signals:
        from src.pipeline.silver_test_signals import clean_test_signals, dedupe_test_signals, load_signal_tag_map

        tag_map = load_signal_tag_map()
        current, _ = build_local_table(
            "*/historian/test_signals.csv",
            lambda df: clean_test_signals(df, tag_map),
            dedupe_test_signals,
            None,
            drops_dir,
        )
        tables["historian_test_signals"] = current

    return tables
