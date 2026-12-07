"""Issue #29: do the LLM theme features improve the team's risk model?

Reuses ml/src/train.py unchanged. It takes the same training table (ml_features), the same time split,
and the production model's family and tuned parameters (from its metadata.json). Metrics are the same
ones train.py reports. Only the feature list changes. Theme features come from
<GENAI_OUTPUT_DATASET>.historical_theme_features: one row per routine inspection, built only from
violations before that inspection's date, joined on inspection_id.

Every comparison is made on the validation year, like the experiments in train.py. The test year is
scored only with --score-test, because the model card reports it as scored once.

Run from the repo root, in the ML environment (ml requirements plus google-cloud-bigquery):

    python genai/src/theme_model_comparison.py --metadata gs://ba882-team10-inspections-landing/ml/artifacts
    python genai/src/theme_model_comparison.py --metadata ml/artifacts --mlflow
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

GENAI_SRC = Path(__file__).resolve().parent
REPO_ROOT = GENAI_SRC.parents[1]
for path in (str(GENAI_SRC), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from build_theme_features import FEATURE_SCHEMA_VERSION, MODEL_FEATURE_COLUMNS  # noqa: E402
from tag_violations import PROMPT_SHA256, PROMPT_VERSION  # noqa: E402

THEME_COLUMNS = list(MODEL_FEATURE_COLUMNS)
DEFAULT_OUTPUT = GENAI_SRC.parent / "outputs" / "theme-comparison" / "report.json"
HEADLINE = ("pr_auc", "roc_auc", "precision_at_20pct")


def read_metadata(location: str) -> dict:
    """metadata.json of the production model: a gs:// or local artifacts root (with LATEST), or a file."""
    if location.startswith("gs://"):
        from google.cloud import storage

        bucket_name, _, prefix = location[5:].partition("/")
        project = os.getenv("GCP_PROJECT_ID", "ba882-team10-inspections")
        bucket = storage.Client(project=project).bucket(bucket_name)
        prefix = prefix.rstrip("/")
        version = bucket.blob(f"{prefix}/LATEST").download_as_text().strip()
        return json.loads(bucket.blob(f"{prefix}/{version}/metadata.json").download_as_text())
    path = Path(location)
    if path.is_dir():
        path = path / (path / "LATEST").read_text(encoding="utf-8").strip() / "metadata.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_theme_features(client, output_dataset: str, version: dict):
    """One row per routine inspection: inspection_id (int64) plus the 24 theme columns as floats (NaN kept)."""
    from google.cloud import bigquery

    sql = (f"SELECT inspection_id, {', '.join(THEME_COLUMNS)} FROM `{output_dataset}.historical_theme_features` "
           "WHERE provider=@provider AND model=@model AND prompt_version=@prompt_version "
           "AND prompt_sha256=@prompt_sha256 AND feature_schema_version=@schema")
    params = [bigquery.ScalarQueryParameter(k, "STRING", v) for k, v in
              {**version, "prompt_sha256": PROMPT_SHA256, "schema": FEATURE_SCHEMA_VERSION}.items()]
    df = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).to_dataframe(
        create_bqstorage_client=False)
    return prepare_theme_frame(df)


def prepare_theme_frame(df):
    df = df.copy()
    df["inspection_id"] = df["inspection_id"].astype("int64")
    for column in THEME_COLUMNS:
        df[column] = df[column].astype("float64")  # booleans -> 0/1; missing history stays NaN for the trees
    if df["inspection_id"].duplicated().any():
        raise ValueError("Theme features have more than one row per inspection")
    return df


def join_themes(training, themes):
    """Left join on inspection_id; report how many training rows found their theme row."""
    clash = set(THEME_COLUMNS) & set(training.columns)
    if clash:
        raise ValueError(f"Training table already has theme columns: {sorted(clash)}")
    joined = training.merge(themes, on="inspection_id", how="left", validate="one_to_one", indicator=True)
    matched = int((joined.pop("_merge") == "both").sum())
    return joined, {"training_rows": len(training), "with_theme_row": matched,
                    "share": round(matched / len(training), 4) if len(training) else None}


def paired_bootstrap(y, base, other, metric, n=200, seed=882):
    """Difference other - base in a metric, with a 95% interval from resampling the same rows for both."""
    y, base, other = np.asarray(y), np.asarray(base), np.asarray(other)
    rng = np.random.default_rng(seed)
    deltas = []
    for _ in range(n):
        idx = rng.integers(0, len(y), len(y))
        if y[idx].min() == y[idx].max():
            continue
        deltas.append(metric(y[idx], other[idx]) - metric(y[idx], base[idx]))
    point = metric(y, other) - metric(y, base)
    low, high = np.percentile(deltas, [2.5, 97.5])
    return {"delta": float(point), "ci95": [float(low), float(high)], "resamples": len(deltas)}


def log_mlflow(report: dict) -> str:
    """One run per experiment in ml/mlruns/mlflow.db (the store train.py uses), experiment 'theme-features-29'."""
    import mlflow

    store = REPO_ROOT / "ml" / "mlruns"
    store.mkdir(parents=True, exist_ok=True)
    mlflow.set_tracking_uri(f"sqlite:///{(store / 'mlflow.db').as_posix()}")
    mlflow.set_experiment("theme-features-29")
    for experiment in report["experiments"]:
        with mlflow.start_run(run_name=experiment["name"]):
            mlflow.log_params({"base_model_version": report["base_model"]["model_version"],
                               "family": report["base_model"]["family"], "n_features": experiment["n_features"],
                               "uses_theme_features": experiment["uses_themes"],
                               "theme_version": json.dumps(report["theme_version"], sort_keys=True)})
            mlflow.log_metrics({f"valid_{k}": v for k, v in experiment["valid"].items()
                                if isinstance(v, (int, float)) and np.isfinite(v)})
    return str(store / "mlflow.db")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--metadata", required=True, help="Production model: gs:// or local artifacts root, or metadata.json")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--bootstrap", type=int, default=200)
    parser.add_argument("--mlflow", action="store_true", help="Also log one MLflow run per experiment")
    parser.add_argument("--score-test", action="store_true", help="Also score the test year (see module doc)")
    args = parser.parse_args(argv)

    from google.cloud import bigquery
    from sklearn.metrics import average_precision_score, roc_auc_score

    from ml.src.config import BQ, TARGET
    from ml.src.evaluate import ranking_metrics
    from ml.src.features import FEATURE_COLUMNS, HISTORY_FEATURES
    from ml.src.train import describe_splits, load_data, refit, split_by_time

    meta = read_metadata(args.metadata)
    kind, params = meta["model_family"], meta["params"]
    if list(meta["feature_columns"]) != list(FEATURE_COLUMNS):
        raise ValueError("The model's feature columns differ from ml/src/features.py; compare against matching code")
    version = {"provider": os.getenv("LLM_PROVIDER", "gemini"), "model": os.getenv("LLM_MODEL", "gemini-3.1-flash-lite"),
               "prompt_version": PROMPT_VERSION}
    output_dataset = os.environ.get("GENAI_OUTPUT_DATASET", f"{BQ.project}.genai")

    training = load_data()
    themes = load_theme_features(bigquery.Client(project=BQ.project), output_dataset, version)
    df, coverage = join_themes(training, themes)
    splits = split_by_time(df)
    train, valid = splits["train"], splits["valid"]

    plan = [("all features (production set)", list(FEATURE_COLUMNS), False),
            ("all features + themes", list(FEATURE_COLUMNS) + THEME_COLUMNS, True),
            ("history only", list(HISTORY_FEATURES), False),
            ("history + themes", list(HISTORY_FEATURES) + THEME_COLUMNS, True)]
    experiments, scores = [], {}
    for name, features, uses_themes in plan:
        pipe = refit(kind, params, features, train)
        scores[name] = pipe.predict_proba(valid[features])[:, 1]
        entry = {"name": name, "n_features": len(features), "uses_themes": uses_themes,
                 "valid": ranking_metrics(valid[TARGET], scores[name])}
        if args.score_test:
            entry["test"] = ranking_metrics(splits["test"][TARGET], pipe.predict_proba(splits["test"][features])[:, 1])
        experiments.append(entry)
        print(f"{name:<32} " + "  ".join(f"{k} {entry['valid'][k]:.4f}" for k in HEADLINE))

    deltas = {}
    for base, other in (("all features (production set)", "all features + themes"), ("history only", "history + themes")):
        deltas[f"{other} vs {base}"] = {
            "pr_auc": paired_bootstrap(valid[TARGET], scores[base], scores[other], average_precision_score, args.bootstrap),
            "roc_auc": paired_bootstrap(valid[TARGET], scores[base], scores[other], roc_auc_score, args.bootstrap),
        }
    report = {
        "question": "Issue #29: do LLM theme features improve the risk model? Judged on the validation year.",
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "base_model": {"model_version": meta.get("model_version"), "family": kind, "params": params},
        "theme_version": {**version, "prompt_sha256": PROMPT_SHA256[:8], "feature_schema_version": FEATURE_SCHEMA_VERSION,
                          "table": f"{output_dataset}.historical_theme_features"},
        "join": coverage, "splits": describe_splits(splits), "experiments": experiments,
        "deltas_valid_paired_bootstrap": deltas, "test_scored": bool(args.score_test),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps({"join": coverage, "deltas": deltas}, indent=2))
    if args.mlflow:
        print(f"MLflow runs logged to {log_mlflow(report)}")
    print(f"Report: {args.output}")
    return report


if __name__ == "__main__":
    main()
