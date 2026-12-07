# Machine Learning (Phase 2)

Owner: **Machine learning** (see [TEAM.md](../TEAM.md))

**Target:** does an establishment's next *routine* inspection record a critical (`***`) violation?
**Model:** XGBoost, calibrated. Test year: ROC AUC 0.72, 47% precision in the top 20% (base rate 24%). See [MODEL_CARD.md](MODEL_CARD.md).
**Split:** by time (train before Oct 2024, validate on Oct 2024 to Oct 2025, test on Oct 2025 to Oct 2026).
**Scores:** weekly, written to BigQuery `<ML_DATASET>.ml_risk_scores` by `airflow/dags/ml_weekly_scoring.py`.

| Path | Contents |
|---|---|
| `notebooks/` | EDA and experiments (clear large outputs before committing) |
| `src/` | Feature build, training, scoring, model I/O ([src/README.md](src/README.md)) |
| `sql/` | Feature SQL run by `src/features.py` |
| `tests/` | `python -m pytest ml/tests` |
| `artifacts/` | Saved models (gitignored; layout in `artifacts/README.md`) |
| `dbt_feature_spec.md` | Feature spec handed to the warehouse team |
