"""Weekly ML scoring: feature tables -> risk scores -> sanity check.

Scores every active food establishment for the risk that its next routine inspection records a
critical (***) violation, and appends the result to BigQuery <ML_DATASET>.ml_risk_scores
(read by the Streamlit app). One run per week, Monday morning, after the daily raw ingest.

  build_feature_tables   ml.src.features.build_feature_tables(score_date)  -> ml_features, ml_scoring_features
  score                  ml.src.score.run_scoring(score_date, skip_build=True) -> ml_risk_scores
  check_scores           ml_risk_scores has rows for this score_date + model, and the tier mix is sane

score_date is the run's date in New York time (override with the score_date param).
Scoring deletes earlier rows for the same score_date + model_version before appending, so reruns are safe.

The ml package is not part of this folder: scripts/sync_ml_to_airflow.sh copies it into include/ml/
before `astro dev start` / `astro deploy`. It is imported inside the tasks, so this file parses without it.
The model comes from ML_MODEL_URI (gs://.../ml/artifacts, reads LATEST there); if unset, from the
synced include/ml/artifacts/. BigQuery datasets come from MARTS_DATASET, INTERMEDIATE_DATASET, ML_DATASET.
"""
import json
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path

import pendulum
from airflow.sdk import Param, dag, get_current_context, task

log = logging.getLogger(__name__)

# ---- Settings ----
PROJECT = os.getenv("GCP_PROJECT_ID", "ba882-team10-inspections")
# The synced ml/ package lives in <AIRFLOW_HOME>/include. On Astro, DAG files run from a separate bundle
# folder, so a path relative to this file misses it; fall back to that only when AIRFLOW_HOME is unset (tests).
INCLUDE_DIR = Path(os.getenv("AIRFLOW_HOME") or Path(__file__).resolve().parents[1]) / "include"
# ------------------

LOCAL_TZ = pendulum.timezone("America/New_York")

if str(INCLUDE_DIR) not in sys.path:
    sys.path.insert(0, str(INCLUDE_DIR))


# ---------- Google Cloud ----------

def _credentials():
    """The Airflow Google connection if usable, else default credentials."""
    try:
        from airflow.providers.google.common.hooks.base_google import GoogleBaseHook

        return GoogleBaseHook(gcp_conn_id="google_cloud_default").get_credentials_and_project_id()[0]
    except Exception as exc:
        import google.auth

        log.info("Airflow connection google_cloud_default not usable (%s); using default credentials", exc)
        return google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0]


def _bigquery():
    from google.cloud import bigquery

    return bigquery.Client(project=PROJECT, credentials=_credentials())


def _storage():
    from google.cloud import storage

    return storage.Client(project=PROJECT, credentials=_credentials())


def _score_date() -> str:
    ctx = get_current_context()
    override = (ctx["params"].get("score_date") or "").strip()
    if override:
        return pendulum.parse(override).to_date_string()
    when = ctx.get("data_interval_end") or ctx.get("logical_date") or ctx["dag_run"].run_after
    return pendulum.instance(when).in_timezone(LOCAL_TZ).to_date_string()


# ---------- DAG ----------

@dag(
    dag_id="ml_weekly_scoring",
    schedule="0 10 * * 1",                    # Mondays 10:00 AM New York time (daily ingest runs at 7:30)
    start_date=pendulum.datetime(2026, 11, 30, tz=LOCAL_TZ),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=5)},
    params={
        "score_date": Param(None, type=["null", "string"], description="YYYY-MM-DD; empty = the run's date"),  # optional: manual runs leave it empty
        "model_version": Param(None, type=["null", "string"], description="Model version; empty = LATEST"),  # optional: manual runs leave it empty
    },
    tags=["ml", "scoring", "boston"],
)
def ml_weekly_scoring():

    @task
    def build_feature_tables() -> dict:
        from ml.src.features import build_feature_tables as build

        score_date = _score_date()
        result = build(score_date=score_date, client=_bigquery())
        print(f"Feature tables built for {score_date}: {result}")
        result = json.loads(json.dumps(result, default=str))  # XCom-safe
        result.setdefault("score_date", score_date)
        return result

    @task
    def score(built: dict) -> dict:
        from ml.src.score import run_scoring

        model_uri = os.getenv("ML_MODEL_URI") or None
        version = (get_current_context()["params"].get("model_version") or "").strip() or None
        summary = run_scoring(
            score_date=built["score_date"], model_version=version, skip_build=True, client=_bigquery(),
            model_uri=model_uri, storage_client=_storage() if model_uri and model_uri.startswith("gs://") else None,
        )
        print(f"Scored: {summary}")
        return summary

    @task
    def check_scores(summary: dict) -> dict:
        from ml.src.score import check_tier_mix, fetch_tier_counts

        counts = fetch_tier_counts(_bigquery(), summary["score_date"], summary["model_version"])
        problems = check_tier_mix(counts)
        if sum(counts.values()) != summary["rows"]:
            problems.append(f"table has {sum(counts.values())} rows, scoring wrote {summary['rows']}")
        print(f"{summary['score_date']} / {summary['model_version']}: tier counts {counts}")
        if summary.get("data_lag_days") is not None and summary["data_lag_days"] > 14:
            log.warning("Scores use stale data: last inspection on file is %s (%s days old)",
                        summary["data_through"], summary["data_lag_days"])
        if problems:
            raise ValueError("ml_risk_scores check failed: " + "; ".join(problems))
        return counts

    check_scores(score(build_feature_tables()))


ml_weekly_scoring()
