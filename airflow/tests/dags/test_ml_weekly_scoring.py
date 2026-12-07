"""Integrity test for the weekly ML scoring DAG (runs with `astro dev pytest`).

Checks that the DAG imports without the synced ml package (it is imported inside the tasks), and that
its schedule and task wiring are what the README describes.
"""

import logging

import pytest
from airflow.models import DagBag

DAG_ID = "ml_weekly_scoring"


@pytest.fixture(scope="module")
def dag():
    logging.getLogger("airflow").disabled = True
    try:
        bag = DagBag(include_examples=False)
    finally:
        logging.getLogger("airflow").disabled = False
    errors = {path: err for path, err in bag.import_errors.items() if "ml_weekly_scoring" in path}
    assert not errors, f"Import errors: {errors}"
    assert DAG_ID in bag.dags, f"{DAG_ID} not found; DAGs: {sorted(bag.dags)}"
    return bag.dags[DAG_ID]


def test_schedule_and_settings(dag):
    assert dag.catchup is False
    assert dag.max_active_runs == 1
    assert dag.default_args["retries"] >= 2
    assert {"ml", "scoring"} <= set(dag.tags)
    assert dag.timetable.summary == "0 10 * * 1"   # weekly, Mondays, after the 7:30 daily ingest


def test_task_order(dag):
    assert set(dag.task_ids) == {"build_feature_tables", "score", "check_scores"}
    assert dag.get_task("build_feature_tables").downstream_task_ids == {"score"}
    assert dag.get_task("score").downstream_task_ids == {"check_scores"}
    assert dag.get_task("check_scores").downstream_task_ids == set()


def test_params(dag):
    assert {"score_date", "model_version"} <= set(dag.params.keys())
