# Airflow (Astronomer)

Owner: **Data ingestion** (see [TEAM.md](../TEAM.md))

## First-time setup
This folder holds our DAGs. To turn it into a full Astronomer project, run once from this folder:

```bash
brew install astro          # or see https://www.astronomer.io/docs/astro/cli/install-cli
cd airflow
astro dev init              # adds Dockerfile, packages.txt, etc. Keep our dags/ folder
astro dev start             # local Airflow at http://localhost:8080
```

Commit the generated `Dockerfile`, `packages.txt` and `requirements.txt`. Don't commit `airflow_settings.yaml` (it can hold connections and secrets).

## DAGs
| DAG | Schedule | Sources → BigQuery |
|---|---|---|
| `raw_api_ingest` | daily, 7:30 AM ET | data.boston.gov API → `gs://<bucket>/raw/<source>/load_date=.../` → `raw.food_inspections`, `raw.requests_311_legacy`, `raw.requests_311_new`, `raw.food_licenses` |
| `ml_weekly_scoring` | Mondays, 10:00 AM ET | dbt marts → `<ML_DATASET>.ml_features` / `ml_scoring_features` → `<ML_DATASET>.ml_risk_scores` (see below) |
| `genai_weekly_refresh` | Mondays, 9:00 AM ET | dbt marts → `genai.violation_theme_tags` (new descriptions only) → `genai.historical_theme_features` → `genai.restaurant_summaries` (see below) |

Each source is its own extract → load pair inside the DAG, so one failing doesn't block the others. To add a source, add a `Source(...)` entry to `SOURCES` in `dags/raw_api_ingest.py`.

Static reference data (neighborhood boundaries, Census ACS) lives in dbt seeds, not in Airflow.

For a full history reload, trigger the DAG with `full_refresh = true`.

## ML weekly scoring (`ml_weekly_scoring`)
Tasks: `build_feature_tables` → `score` → `check_scores`. The check fails the run if `ml_risk_scores` has no rows for the run's `score_date` and model, if its row count differs from what scoring wrote, or if the tier mix is off (more than 50% High, or one tier holding over 90%). `score_date` is the run's date (New York time); trigger with `score_date` / `model_version` params to override. Reruns are safe: scoring deletes that `score_date` + `model_version` first.

**Getting the ml code into the image.** Astro only ships this `airflow/` folder, so the `ml` package is copied into `include/ml/` before each start or deploy:

```bash
bash scripts/sync_ml_to_airflow.sh   # from the repo root: ml/src, ml/sql and the LATEST local model -> airflow/include/ml/
cd airflow && astro dev start        # or: astro deploy
```

`include/ml/` is gitignored (it is a build copy). The DAG adds `include/` to `sys.path` and imports `ml` inside the tasks, so the DAG still parses (and `astro dev pytest` passes) before the sync.

**Model.** In production the model comes from Cloud Storage: set `ML_MODEL_URI=gs://ba882-team10-inspections-landing/ml/artifacts` (the folder holding `LATEST` and `<version>/model.joblib`, uploaded with `ml.src.model_io.upload_bundle_to_gcs`). If `ML_MODEL_URI` is unset, the DAG uses the model the sync copied to `include/ml/artifacts/`.

**Environment variables** (Astro deployment / `.env`): `ML_MODEL_URI`, and `MARTS_DATASET`, `INTERMEDIATE_DATASET`, `ML_DATASET` (defaults in `ml/src/config.py` point at dev datasets). GCP access uses the `google_cloud_default` connection, like the ingest DAG.

**Pinned packages.** `requirements.txt` pins `scikit-learn==1.9.1`, `xgboost==3.4.1` and `joblib==1.6.0`: the versions the model is trained with (pandas is left to Airflow's constraints). A pickled pipeline must be loaded with the same scikit-learn/xgboost versions, so bump these together with a retrain.

dbt is not run by Airflow yet, so the scores use whatever the last dbt build put in `MARTS_DATASET`. The score task logs a warning when the newest inspection on file is more than 14 days older than `score_date`.

## GenAI weekly refresh (`genai_weekly_refresh`)
Tasks: `tag_new_descriptions` → `build_theme_features` → `refresh_summaries` → `check_outputs`. Runs Mondays at 9:00 AM ET: after the daily ingest, before `ml_weekly_scoring`. The check fails the run if a violation description in `marts.fct_violations` has no theme tag, or if a routine inspection before `as_of` has no theme feature row. `as_of` is the run's date (New York time); override it with the `as_of` param. Reruns are safe: every table is merged on its key.

The model is called only for descriptions that have no tag yet (normally none; `max_new_tags` caps a run), and for restaurants that already have a summary and whose recent inspections changed. New summaries stay `pending` until a person approves them (`genai/src/summary_job.py --publish-reviews`). Without `ALLOW_LIVE_LLM_CALLS=1` the summary step is skipped.

**Getting the genai code into the image.** As for ML:

```bash
bash scripts/sync_genai_to_airflow.sh   # from the repo root: genai/src and genai/prompts -> airflow/include/genai/
cd airflow && astro dev start           # or: astro deploy
```

`include/genai/` is gitignored. The genai code uses only the standard library plus `google-cloud-bigquery`, which is already in `requirements.txt`; no new packages are needed for the Gemini provider. (`LLM_PROVIDER=vertex` would also need `google-genai` and `pydantic`.)

On Astro, DAG files run from a separate bundle folder rather than from the image, so both the GenAI and ML DAGs find `include/` through `AIRFLOW_HOME` (`/usr/local/airflow`), not through a path relative to the DAG file.

**Environment variables** (Astro deployment / `.env`):
- `GENAI_MARTS`, `GENAI_OUTPUT_DATASET`: `project.dataset`; default `<GCP_PROJECT_ID>.marts` and `.genai`.
- `LLM_PROVIDER`, `LLM_MODEL`: default `gemini` / `gemini-3.1-flash-lite`, the tag version evaluated in #27.
- `GEMINI_API_KEY`: a secret; needed only when the model is called.
- `ALLOW_LIVE_LLM_CALLS=1`: explicit permission for model calls.

GCP access uses the `google_cloud_default` connection, like the other DAGs.

