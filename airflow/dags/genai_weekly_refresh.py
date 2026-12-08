"""Weekly GenAI refresh (#27, #28): theme tags -> theme features -> restaurant summaries -> check.

Reads the dbt marts and writes to the GenAI dataset (default <project>.genai):

  tag_new_descriptions   tagging_job.tag_pending          -> violation_theme_tags (new descriptions only)
  build_theme_features   tagging_job.build_features       -> historical_theme_features (every routine inspection)
  refresh_summaries      summary_job.refresh_existing     -> restaurant_summaries (restaurants already summarized)
  check_outputs          weekly_refresh.check_outputs     fails the run if a description has no tag or a
                                                          routine inspection has no feature row

Mondays 9:00 AM New York time: after the 7:30 daily ingest, before ml_weekly_scoring at 10:00.
as_of is the run's date in New York time (override with the as_of param).

The model is called only for descriptions that have no tag yet (normally none) and for summarized
restaurants whose recent inspections changed. New summaries stay 'pending' until a person approves
them (summary_job.py --publish-reviews). Without ALLOW_LIVE_LLM_CALLS=1 the summary step is skipped.

The genai code is not part of this folder: scripts/sync_genai_to_airflow.sh copies genai/src and
genai/prompts into include/genai/ before `astro dev start` / `astro deploy`. It is imported inside the
tasks, so this file parses without it.

Environment (Astro deployment / .env):
  GENAI_MARTS, GENAI_OUTPUT_DATASET   project.dataset; default <GCP_PROJECT_ID>.marts / .genai
  LLM_PROVIDER, LLM_MODEL             default gemini / gemini-3.1-flash-lite, the version evaluated in #27
  GEMINI_API_KEY                      secret; needed only when the model is called
  ALLOW_LIVE_LLM_CALLS=1              explicit permission for model calls
"""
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
# Astro runs DAG files from a bundle folder, not from the image, so include/ is found through AIRFLOW_HOME.
GENAI_SRC = Path(os.getenv("AIRFLOW_HOME", "/usr/local/airflow")) / "include" / "genai" / "src"   # synced genai/src
DEFAULTS = {
    "GENAI_MARTS": f"{PROJECT}.marts",
    "GENAI_OUTPUT_DATASET": f"{PROJECT}.genai",
    "LLM_PROVIDER": "gemini",
    "LLM_MODEL": "gemini-3.1-flash-lite",
}
# ------------------

LOCAL_TZ = pendulum.timezone("America/New_York")

# The tasks import the genai modules (tagging_job, summary_job, weekly_refresh) first thing,
# so their folder must be on sys.path before any task runs.
if str(GENAI_SRC) not in sys.path:
    sys.path.insert(0, str(GENAI_SRC))


def _genai():
    """Make the synced genai modules importable and fill in default settings."""
    if str(GENAI_SRC) not in sys.path:
        sys.path.insert(0, str(GENAI_SRC))
    os.environ.setdefault("GCP_PROJECT_ID", PROJECT)
    for name, value in DEFAULTS.items():
        os.environ.setdefault(name, value)


def _credentials():
    """The Airflow Google connection if usable, else default credentials."""
    try:
        from airflow.providers.google.common.hooks.base_google import GoogleBaseHook

        return GoogleBaseHook(gcp_conn_id="google_cloud_default").get_credentials_and_project_id()[0]
    except Exception as exc:
        import google.auth

        log.info("Airflow connection google_cloud_default not usable (%s); using default credentials", exc)
        return google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0]


def _warehouse():
    _genai()
    from google.cloud import bigquery
    from warehouse import Warehouse

    client = bigquery.Client(project=PROJECT, credentials=_credentials(), location=os.getenv("BQ_LOCATION", "US"))
    return Warehouse(client=client)


def _llm(task_name: str):
    _genai()
    from llm_client import configured_client

    return configured_client(task_name)


def _as_of():
    ctx = get_current_context()
    override = (ctx["params"].get("as_of") or "").strip()
    when = pendulum.parse(override) if override else (
        ctx.get("data_interval_end") or ctx.get("logical_date") or ctx["dag_run"].run_after)
    return pendulum.instance(when).in_timezone(LOCAL_TZ).date()


# ---------- DAG ----------

@dag(
    dag_id="genai_weekly_refresh",
    schedule="0 9 * * 1",                     # Mondays 9:00 AM New York time (ingest 7:30, ML scoring 10:00)
    start_date=pendulum.datetime(2026, 12, 7, tz=LOCAL_TZ),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=5)},
    params={
        "as_of": Param(None, type=["null", "string"], description="YYYY-MM-DD; empty = the run's date"),
        "max_new_tags": Param(100, type="integer", minimum=0, maximum=500,
                              description="Most new descriptions to send to the model in one run"),
        "refresh_summaries": Param(True, type="boolean", description="Re-check stored restaurant summaries"),
    },
    tags=["genai", "boston"],
)
def genai_weekly_refresh():

    @task
    def tag_new_descriptions() -> dict:
        from tagging_job import tag_pending

        limit = int(get_current_context()["params"]["max_new_tags"])
        result = tag_pending(_warehouse(), _llm("tagging"), limit)
        print(f"Theme tags: {result}")
        if result["pending"]:
            log.warning("%s descriptions still have no tag; raise max_new_tags or rerun", result["pending"])
        return result

    @task
    def build_theme_features(tags: dict) -> dict:
        from tagging_job import build_features

        as_of = _as_of()
        rows = build_features(_warehouse(), _llm("tagging"), as_of)
        print(f"Theme features as of {as_of}: {rows} rows")
        return {"as_of": as_of.isoformat(), "feature_rows": rows}

    @task
    def refresh_summaries(features: dict) -> dict:
        from summary_job import refresh_existing

        if not get_current_context()["params"]["refresh_summaries"]:
            return {**features, "summaries": "skipped by param"}
        client = _llm("summary")
        if not client.live_enabled:
            log.warning("Live model calls are not enabled (ALLOW_LIVE_LLM_CALLS, key); summaries not re-checked")
            return {**features, "summaries": "skipped: live model calls not enabled"}
        counts = refresh_existing(_warehouse(), client, pendulum.parse(features["as_of"]).date())
        print(f"Summaries by review status after the refresh: {counts}")
        return {**features, "summaries": counts}

    @task
    def check_outputs(result: dict) -> dict:
        from weekly_refresh import check_outputs as check

        report = check(_warehouse(), _llm("tagging"), pendulum.parse(result["as_of"]).date())
        print(f"GenAI outputs: {report}")
        if report["problems"]:
            raise ValueError("GenAI refresh incomplete: " + "; ".join(report["problems"]))
        return report

    check_outputs(refresh_summaries(build_theme_features(tag_new_descriptions())))


genai_weekly_refresh()
