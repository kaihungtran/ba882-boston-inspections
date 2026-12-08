# App & Dashboard

Owner: **BI & app** (see [TEAM.md](../TEAM.md))

- Phase 1: inspection-trends dashboard (Streamlit, this folder)
- Phase 3: Streamlit app to look up a restaurant's risk score and LLM summary, deployed on Cloud Run

## Pages

| Page | Data |
|---|---|
| Pass/fail trends | `fct_inspections` (one row per inspection; routine vs follow-up) |
| Results by neighborhood (map + table) | `fct_inspections` + `dim_establishment` (neighborhood per license) + `stg_neighborhoods` boundaries |
| Restaurant risk scores (map, ranked list, lookup) | `ml_risk_scores` in `BQ_ML_DATASET`: the latest weekly run of the ML model (see `ml/MODEL_CARD.md`). The lookup also shows the establishment's inspection summary from `restaurant_summaries` in `BQ_GENAI_DATASET`, only if a person approved it, with the quotes each sentence cites and the latest inspection from `fct_inspections` |
| Top violations | `fct_violations` (one row per violation; edited comments deduplicated) |
| Food-safety 311 (map + monthly) | `stg_311_requests` where `is_food_safety`, split by `signal_group`, + `stg_neighborhoods` |
| Data freshness | When each source was last updated, row counts and date coverage. For inspections that's the last dbt build of `fct_inspections`, shown next to the staging feed it's built from |

Every page shows a banner when the oldest source is past dbt's source freshness thresholds
(behind after 2 days, stale after 4; see `config.py` and `dbt/models/staging/_sources.yml`).
The marts are tables, so they only move when dbt runs; the banner follows them, not the raw load.

If the dataset you point at has no `stg_food_inspections` yet, set `USE_STUB_INSPECTIONS=true`
and the inspection pages use randomly generated rows in the same shape (see `stub_data.py`),
with a **STUB DATA** notice on every such page.

The app has a light and a dark theme. Viewers switch (or follow their system setting) from the
⋮ menu → Settings.

## Run locally

From the repo root:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r app/requirements.txt

gcloud auth application-default login     # BigQuery access; no key files
cp .env.example .env                      # never commit .env
streamlit run app/app.py                  # http://localhost:8501
```

Set these in `.env`:

| Variable | Example | Notes |
|---|---|---|
| `GCP_PROJECT_ID` | `ba882-team10-inspections` | |
| `BQ_STAGING_DATASET` | `staging` | Where the `stg_*` views are. `staging` is the shared prod build; use `dev_<you>_staging` to read your own dbt build |
| `BQ_MARTS_DATASET` | `marts` | Where the `fct_*` / `dim_*` tables are. Optional: defaults to the staging dataset's `_marts` sibling |
| `USE_STUB_INSPECTIONS` | `false` | `true` only if your dataset has no `stg_food_inspections` |
| `BQ_ML_DATASET` | `dev_bruce_ml` | Where `ml_risk_scores` is. Optional: defaults to `dev_bruce_ml` until a shared ML dataset exists |
| `BQ_GENAI_DATASET` | `genai` | Where `restaurant_summaries` is. Optional: defaults to `genai`. If it can't be read, the lookup simply shows no summary |

Run from the repo root so Streamlit picks up `.streamlit/config.toml` (the theme). Query results
are cached for an hour (`st.cache_data`), so clicking around doesn't rescan BigQuery. **Clear
cache** in the sidebar forces a refresh.

## Deploy to Streamlit Community Cloud

The hosted copy can't use anyone's personal Google login, so it authenticates with a
service-account key stored in the app's secrets. Nothing secret goes in the repo.

1. **Service account** (needs IAM rights on the GCP project; ask the project lead if you
   don't have them):
   ```bash
   P=ba882-team10-inspections
   gcloud iam service-accounts create streamlit-dashboard --project $P --display-name "Streamlit dashboard"
   SA=streamlit-dashboard@$P.iam.gserviceaccount.com
   gcloud projects add-iam-policy-binding $P --member serviceAccount:$SA --role roles/bigquery.jobUser
   gcloud projects add-iam-policy-binding $P --member serviceAccount:$SA --role roles/bigquery.dataViewer
   gcloud iam service-accounts keys create ~/streamlit-dashboard-key.json --iam-account $SA
   ```
   `dataViewer` at project level reads every dataset. Narrow it to the staging dataset with
   `bq add-iam-policy-binding` if you prefer.
2. **Push the branch** and open https://share.streamlit.io → *Create app* → this repo, the
   branch, main file path `app/app.py`. Under *Advanced settings* pick **Python 3.11**.
   The repo belongs to `kaihungtran`, so GitHub may ask the repo owner to approve the
   Streamlit GitHub app the first time.
3. **Secrets**: in the app's *Settings → Secrets*, paste
   [.streamlit/secrets.toml.example](../.streamlit/secrets.toml.example) with the values
   filled in from the key file. Then delete the key file from your laptop.
4. Deploy. The app's URL is `https://<name>.streamlit.app`. Anyone with the link can open it.

Dependencies come from the root `requirements.txt`, which points at `app/requirements.txt`.

## Layout

| File | What it does |
|---|---|
| `app.py` | Entry point, sidebar and page navigation |
| `views/` | One file per page |
| `queries.py` | All SQL. Table names come from settings; no dataset names are hardcoded |
| `data.py` | Picks BigQuery or stub data for each page |
| `bq.py` | BigQuery client (secrets key or application default credentials) and cached query runner |
| `stub_data.py` | STUB inspection rows + pandas versions of the inspection queries |
| `charts.py` | Chart palettes, Altair theme, line/bar helpers, the neighborhood choropleth (pydeck) |
| `ui.py` | Page furniture: global CSS, page headers, stat tiles, notices, sidebar |
| `config.py` | Reads settings from `.env` or Streamlit secrets and validates them |
| `../.streamlit/config.toml` | Streamlit theme, light and dark. Lives in the repo root because Streamlit reads it from the working directory |
| `../.streamlit/secrets.toml.example` | Template for the deployed app's secrets |

The inspection queries read the marts from PR #44. If a mart's columns change, `queries.py` is the
only place to update.
