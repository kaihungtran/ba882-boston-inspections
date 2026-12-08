"""Integrity test for the weekly GenAI refresh DAG (runs with `astro dev pytest`).

Checks that the DAG imports without the synced genai code (it is imported inside the tasks), and that
its schedule and task wiring are what the README describes.
"""

import logging

import pendulum
import pytest
from airflow.models import DagBag

DAG_ID = "genai_weekly_refresh"


@pytest.fixture(scope="module")
def dag():
    logging.getLogger("airflow").disabled = True
    try:
        try:
            bag = DagBag(include_examples=False)
        except TypeError:  # Airflow 3.3+ removed include_examples (examples follow core.load_examples)
            bag = DagBag()
    finally:
        logging.getLogger("airflow").disabled = False
    errors = {path: err for path, err in bag.import_errors.items() if "genai_weekly_refresh" in path}
    assert not errors, f"Import errors: {errors}"
    assert DAG_ID in bag.dags, f"{DAG_ID} not found; DAGs: {sorted(bag.dags)}"
    return bag.dags[DAG_ID]


def test_schedule_and_settings(dag):
    assert dag.catchup is False
    assert dag.max_active_runs == 1
    assert dag.default_args["retries"] >= 2
    assert "genai" in set(dag.tags)
    # Mondays 9:00 New York time: after the 7:30 ingest, before ML scoring at 10:00.
    # dag.schedule is the cron string on every Airflow 3.x (timetable attributes differ between versions).
    assert dag.schedule == "0 9 * * 1"
    assert dag.start_date == pendulum.datetime(2026, 12, 7, tz="America/New_York")   # stored in UTC


def test_task_order(dag):
    order = ["tag_new_descriptions", "build_theme_features", "refresh_summaries", "check_outputs"]
    assert set(dag.task_ids) == set(order)
    for upstream, downstream in zip(order, order[1:]):
        assert dag.get_task(upstream).downstream_task_ids == {downstream}
    assert dag.get_task("check_outputs").downstream_task_ids == set()


def test_params(dag):
    assert {"as_of", "max_new_tags", "refresh_summaries"} <= set(dag.params.keys())


def test_genai_code_path_is_set_at_import():
    """The tasks import tagging_job etc. first thing, so the DAG file must put include/genai/src on sys.path
    when it is loaded. Astro runs DAG files from a bundle folder, so the path comes from AIRFLOW_HOME."""
    import importlib.util
    import os
    import sys
    from pathlib import Path

    dag_file = Path(__file__).resolve().parents[2] / "dags" / "genai_weekly_refresh.py"
    spec = importlib.util.spec_from_file_location("genai_dag_under_test", dag_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    expected = Path(os.getenv("AIRFLOW_HOME", "/usr/local/airflow")) / "include" / "genai" / "src"
    assert module.GENAI_SRC == expected
    assert str(expected) in sys.path
