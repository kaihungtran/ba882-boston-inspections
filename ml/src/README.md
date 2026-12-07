# ml/src

Run every module from the repo root (`python -m ml.src.<module>`). Settings (datasets, table names) live in `config.py`.

## Features

`features.py` builds both feature tables in `<ML_DATASET>` from one query ([`../sql/ml_feature_base.sql`](../sql/ml_feature_base.sql)):
real inspections plus one synthetic "scoring" row per active license, so training and scoring share every definition.

```bash
python -m ml.src.features                         # score_date = today (Boston time)
python -m ml.src.features --score-date 2026-10-20 # score_date must be after the last inspection on file
```

| Table | Grain |
|---|---|
| `ml_features` | one row per routine inspection: `target` + 30 features (training) |
| `ml_scoring_features` | one row per active license as of `score_date` (same features) |

## Training

`train.py` tunes three model families on the validation year, runs the experiments, calibrates the chosen model,
scores the test year once, and saves the production bundle. Results and choices: [`../MODEL_CARD.md`](../MODEL_CARD.md).

```bash
python -m ml.src.train                   # full run (~8 min): tuning grids + everything below
python -m ml.src.train --reuse-tuning    # reuse ml/artifacts/_work/tuning.json (~2 min)
python -m ml.src.train --no-bq           # don't write metrics to BigQuery
python -m ml.src.train --refresh-data    # re-read ml_features from BigQuery instead of data/ml_features.parquet
```

Outputs:
- `ml/artifacts/<model_version>/` (`model.joblib`, `metadata.json`, `metrics.json`) and `ml/artifacts/LATEST`.
- `<ML_DATASET>.ml_model_metrics`: one row per model × split × metric. A rerun replaces the rows for its version.
- `reports/figures/phase2_fig*.png`.
- MLflow (best effort): needs a full `mlflow` install with SQLAlchemy and logs to `ml/mlruns/`. It is skipped with a warning otherwise.

Split dates come from `ML_VALID_START` / `ML_TEST_START` (defaults 2024-10-20 / 2025-10-20). Move them forward when retraining on fresher data.

## Scoring

`score.py` scores every active license for the risk that its next routine inspection records a critical (`***`) violation, and appends the result to `` `<GCP_PROJECT_ID>.<ML_DATASET>.ml_risk_scores` ``. Airflow runs it weekly (`airflow/dags/ml_weekly_scoring.py`).

```bash
python -m ml.src.score                                # build features for today, score with LATEST, write to BigQuery
python -m ml.src.score --score-date 2026-12-07        # a specific date
python -m ml.src.score --skip-build --dry-run         # reuse ml_scoring_features; write data/ml_risk_scores_<date>_<version>.csv
python -m ml.src.score --model-version v1 --dry-run --out /tmp/scores.csv
```

- **Model:** `ML_MODEL_URI` if set (a `gs://` or local artifacts root holding `LATEST`, or a direct `model.joblib` URI), else `ml/artifacts/<--model-version or LATEST>/model.joblib`. Save models with `model_io.save_bundle(bundle, version)`; publish to GCS with `model_io.upload_bundle_to_gcs(version, "gs://<bucket>/ml/artifacts")`. Layout in `ml/artifacts/README.md`.
- **Idempotent:** each run deletes rows with the same `score_date` + `model_version` before appending.
- **`--dry-run`** writes no scores to BigQuery but still reads it, and without `--skip-build` it still rebuilds the feature tables.
- **Staleness:** a warning is logged if `score_date` is more than 14 days after `data_through` (the newest inspection in the warehouse).

### Output: `ml_risk_scores`
Partitioned by `score_date`, clustered by `license_number`. One row per active license per `score_date` and `model_version`.

| Column | Type | Meaning |
|---|---|---|
| `score_date` | DATE | Date the scores are for |
| `license_number` | STRING | Establishment key |
| `business_name`, `address` | STRING | From `dim_establishment` (null if not found there) |
| `license_category`, `neighborhood` | STRING | From the scoring features, else `dim_establishment` |
| `latitude`, `longitude` | FLOAT64 | From `dim_establishment` |
| `risk_score` | FLOAT64 | Calibrated probability of a critical violation at the next routine inspection |
| `risk_rank` | INT64 | 1 = riskiest; ties broken by `license_number` |
| `risk_percentile` | FLOAT64 | 0–100, 100 = riskiest |
| `risk_tier` | STRING | `High` (≥ model's `high` cutoff), `Medium` (≥ `medium`), `Low` |
| `top_reasons` | STRING | Up to 3 plain-English reasons, `; `-separated |
| `data_through` | DATE | Newest inspection in the warehouse when the features were built |
| `model_version` | STRING | Model that produced the score |
| `scored_at` | TIMESTAMP | When the row was written (UTC) |

Latest scores for the app: `where score_date = (select max(score_date) from ...)`, filtered to one `model_version` if several were scored.

### Reasons
`score.reasons_for_row(row)` applies fixed rules to the feature values, most important first, and keeps at most 3 (thresholds are constants at the top of `score.py`):

1. Critical violation at the last routine inspection (or at each of the last two)
2. Prior enforcement action (hearing, closure)
3. Critical violations at ≥ 50% of past inspections (at least 2 inspections)
4. ≥ 3 critical violations, or ≥ 30 violations of any kind, in the past year
5. ≥ 5 rodent/pest 311 complaints within 250 m in 90 days; nearby critical rate ≥ 40%
6. Overdue (no routine inspection in over 365 days); no inspection history

If none applies: "No major risk flags in inspection history". These describe the establishment's record; they are not the model's own attributions.

Tests: `python -m pytest ml/tests`.
