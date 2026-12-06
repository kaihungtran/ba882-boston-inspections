"""Shared settings for the ML pipeline (features -> train -> score).

Every module reads its BigQuery locations and table names from here, so pointing the pipeline at a different
dbt build (e.g. production `marts` / `intermediate` once it exists) is a matter of environment variables.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ML_DIR = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = Path(os.getenv("ML_ARTIFACT_DIR", ML_DIR / "artifacts"))
# Where scoring loads the model from in production: a gs:// artifacts root (with LATEST) or a model.joblib URI.
# Unset -> the local ARTIFACT_DIR.
MODEL_URI = os.getenv("ML_MODEL_URI") or None


@dataclass(frozen=True)
class BQConfig:
    project: str = os.getenv("GCP_PROJECT_ID", "ba882-team10-inspections")
    location: str = os.getenv("GCP_REGION", "US")
    # Inputs: the latest dbt build. Switch to "marts" / "intermediate" once the production run exists.
    marts: str = os.getenv("MARTS_DATASET", "dev_granthan_marts")
    intermediate: str = os.getenv("INTERMEDIATE_DATASET", "dev_granthan_intermediate")
    # Outputs: ML-owned dataset (feature tables, risk scores, metrics).
    ml: str = os.getenv("ML_DATASET", "dev_bruce_ml")

    def table(self, dataset: str, name: str) -> str:
        return f"`{self.project}.{dataset}.{name}`"


BQ = BQConfig()

# Output tables in BQ.ml
TRAINING_TABLE = "ml_features"  # one row per routine inspection, features + target
SCORING_TABLE = "ml_scoring_features"  # one row per active license as of score_date, same features
SCORES_TABLE = "ml_risk_scores"  # appended each scoring run, keyed on (score_date, license_number)
METRICS_TABLE = "ml_model_metrics"  # one row per (model_version, split, metric)

# Keys and labels: never features.
ID_COLUMNS = ["inspection_id", "license_number", "inspection_date"]
TARGET = "target"  # 1 if the routine inspection recorded any *** violation
NON_FEATURE_COLUMNS = ID_COLUMNS + [TARGET, "result_fail", "n_major", "n_critical", "score_date", "is_scoring_row"]

# Time-based split on inspection_date (data currently ends 2026-10-19). Overridable for reruns on fresher data.
VALID_START = os.getenv("ML_VALID_START", "2024-10-20")
TEST_START = os.getenv("ML_TEST_START", "2025-10-20")
