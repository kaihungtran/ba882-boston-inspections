"""Compare fixed logistic models with and without historical theme features.

Labels and point-in-time features must be supplied by the caller. This module
does not infer labels, generate tags, query a warehouse or promote a model.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import warnings
from pathlib import Path
from typing import Any, Iterable

from build_theme_features import MODEL_FEATURE_COLUMNS
from contracts import as_text_id, parse_date

SCHEMA_VERSION = "ml_theme_comparison_v1"
MODEL_SPEC_VERSION = "fixed_logistic_theme_comparison_v1"
DEFAULT_TARGET_DEFINITION = (
    "critical_violation: supplied target is 1 when the target inspection "
    "records at least one *** violation, otherwise 0"
)
MODEL_PARAMETERS = {
    "C": 1.0, "solver": "lbfgs", "max_iter": 2000, "random_state": 882,
}
METRIC_NAMES = (
    "roc_auc", "average_precision", "brier", "precision_at_top_k",
    "recall_at_top_k", "lift_at_top_k",
)
_NON_FEATURE_FIELDS = {
    "target", "prediction_id", "license_number", "inspection_id",
    "inspection_date", "feature_as_of", "uses_fixture_tags", "tag_version",
    "feature_schema_version", "history_quality", "window_quality",
}


def _numeric(value: Any, field: str) -> float | None:
    if value is None:
        return None
    # Historical latest_inspection indicators are booleans: encode as 0/1.
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number, boolean or null")
    return float(value)


def _prepare_rows(
    rows: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    if isinstance(rows, (str, bytes, dict)) or rows is None:
        raise ValueError("rows must be an iterable of comparison objects")
    try:
        sources = iter(rows)
    except TypeError as exc:
        raise ValueError("rows must be an iterable of comparison objects") from exc
    prepared = []
    seen_ids: set[str] = set()
    baseline_columns: list[str] | None = None
    ignored_theme_fields: set[str] = set()
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("Every comparison row must be an object")
        prediction_id = as_text_id(source.get("prediction_id"), "prediction_id")
        if prediction_id in seen_ids:
            raise ValueError(f"Duplicate prediction_id: {prediction_id}")
        seen_ids.add(prediction_id)
        target = source.get("target")
        if isinstance(target, bool) or not isinstance(target, int) or target not in (0, 1):
            raise ValueError("Every row must have a supplied integer target of 0 or 1")
        baseline = source.get("baseline_features")
        themes = source.get("theme_features")
        if not isinstance(baseline, dict) or not baseline:
            raise ValueError("baseline_features must be a non-empty object")
        if not isinstance(themes, dict):
            raise ValueError("theme_features must be an object")
        if not all(isinstance(key, str) and key.strip() for key in baseline):
            raise ValueError("baseline_features keys must be non-empty strings")
        forbidden = set(baseline) & (_NON_FEATURE_FIELDS | set(MODEL_FEATURE_COLUMNS))
        if forbidden:
            raise ValueError(f"Unsupported baseline feature fields: {sorted(forbidden)}")
        columns = sorted(baseline)
        if baseline_columns is None:
            baseline_columns = columns
        elif columns != baseline_columns:
            raise ValueError("baseline_features must have the same keys in every row")
        missing = set(MODEL_FEATURE_COLUMNS) - set(themes)
        if missing:
            raise ValueError(f"Missing historical theme feature columns: {sorted(missing)}")
        if not all(isinstance(key, str) for key in themes):
            raise ValueError("theme_features keys must be strings")
        ignored_theme_fields.update(set(themes) - set(MODEL_FEATURE_COLUMNS))
        prepared.append({
            "prediction_id": prediction_id,
            "license_number": as_text_id(source.get("license_number"), "license_number"),
            "inspection_date": parse_date(
                source.get("inspection_date"), "inspection_date"
            ).isoformat(),
            "target": target,
            "baseline_features": {
                key: _numeric(baseline[key], f"baseline_features.{key}")
                for key in columns
            },
            "theme_features": {
                key: _numeric(themes[key], f"theme_features.{key}")
                for key in MODEL_FEATURE_COLUMNS
            },
        })
    if not prepared:
        raise ValueError("No labeled comparison rows were supplied")
    prepared.sort(key=lambda row: (row["inspection_date"], row["prediction_id"]))
    return prepared, baseline_columns or [], sorted(ignored_theme_fields)


def _split_metadata(rows: list[dict[str, Any]]) -> dict[str, Any]:
    positives = sum(row["target"] for row in rows)
    return {
        "n_cases": len(rows), "positives": positives,
        "base_rate": positives / len(rows) if rows else None,
        "min_date": rows[0]["inspection_date"] if rows else None,
        "max_date": rows[-1]["inspection_date"] if rows else None,
        "prediction_ids": [row["prediction_id"] for row in rows],
    }


def _metrics(
    rows: list[dict[str, Any]], probabilities: Any, top_fraction: float,
    sklearn_metrics: Any,
) -> dict[str, Any]:
    result = _split_metadata(rows)
    result.pop("prediction_ids")
    result.update({"top_k": math.ceil(len(rows) * top_fraction), "warnings": []})
    if len({row["target"] for row in rows}) < 2:
        result.update({name: None for name in METRIC_NAMES})
        result["warnings"].append(
            "This split contains only one target class. Comparison metrics are "
            "withheld by policy; use an evaluation window with both classes."
        )
        return result
    y = [row["target"] for row in rows]
    # Deterministic ties: prediction ID, rather than source input order.
    ranked = sorted(
        range(len(rows)),
        key=lambda index: (-float(probabilities[index]), rows[index]["prediction_id"]),
    )
    hits = sum(y[index] for index in ranked[:result["top_k"]])
    precision = hits / result["top_k"]
    result.update({
        "roc_auc": float(sklearn_metrics.roc_auc_score(y, probabilities)),
        "average_precision": float(sklearn_metrics.average_precision_score(y, probabilities)),
        "brier": float(sklearn_metrics.brier_score_loss(y, probabilities)),
        "precision_at_top_k": precision,
        "recall_at_top_k": hits / result["positives"],
        "lift_at_top_k": precision / result["base_rate"],
    })
    return result


def compare_models(
    rows: Iterable[dict[str, Any]],
    train_end: str,
    validation_end: str,
    top_fraction: float = 0.2,
    *,
    target_definition: str = DEFAULT_TARGET_DEFINITION,
) -> dict[str, Any]:
    """Train two fixed models on identical cases and report later time windows.

    Boundaries are exclusive: train date < train_end; validation train_end <=
    date < validation_end; test date >= validation_end. All three splits must
    be non-empty and training must contain both classes. Missing feature values
    are imputed using training data only, so neither model drops labeled rows.

    Theme columns are an explicit allowlist. Additional theme metadata is
    recorded by name but never enters a model. Tag authenticity, feature cutoff
    correctness and dataset eligibility must already have been checked upstream.
    """
    train_end = parse_date(train_end, "train_end").isoformat()
    validation_end = parse_date(validation_end, "validation_end").isoformat()
    if train_end >= validation_end:
        raise ValueError("train_end must be earlier than validation_end")
    if (isinstance(top_fraction, bool) or not isinstance(top_fraction, (int, float))
            or not math.isfinite(top_fraction) or not 0 < top_fraction <= 1):
        raise ValueError("top_fraction must be greater than 0 and at most 1")
    if not isinstance(target_definition, str) or not target_definition.strip():
        raise ValueError("target_definition must be a non-empty string")
    prepared, baseline_columns, ignored_fields = _prepare_rows(rows)
    splits = {
        "train": [row for row in prepared if row["inspection_date"] < train_end],
        "validation": [row for row in prepared
                       if train_end <= row["inspection_date"] < validation_end],
        "test": [row for row in prepared if row["inspection_date"] >= validation_end],
    }
    for name, split in splits.items():
        if not split:
            raise ValueError(f"The {name} split is empty; provide labeled cases in all time windows")
    if len({row["target"] for row in splits["train"]}) != 2:
        raise ValueError("The training split must contain both target classes")

    try:
        import numpy as np
        import sklearn
        from sklearn import metrics as sklearn_metrics
        from sklearn.exceptions import ConvergenceWarning
        from sklearn.impute import SimpleImputer
        from sklearn.linear_model import LogisticRegression
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import StandardScaler
    except ImportError as exc:
        raise RuntimeError(
            "ML comparison requires numpy and scikit-learn (>=1.5); install the project's ML dependencies"
        ) from exc

    theme_columns = list(MODEL_FEATURE_COLUMNS)
    feature_sets = {
        "baseline": baseline_columns,
        "baseline_plus_themes": baseline_columns + theme_columns,
    }

    def matrix(split: list[dict[str, Any]], columns: list[str]) -> Any:
        values = []
        for row in split:
            combined = {**row["baseline_features"], **row["theme_features"]}
            values.append([np.nan if combined[key] is None else combined[key] for key in columns])
        return np.asarray(values, dtype=float)

    models = {}
    for name, columns in feature_sets.items():
        pipeline = Pipeline([
            ("imputer", SimpleImputer(
                strategy="median", add_indicator=True, keep_empty_features=True,
            )),
            ("scaler", StandardScaler()),
            ("classifier", LogisticRegression(**MODEL_PARAMETERS)),
        ])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ConvergenceWarning)
            pipeline.fit(matrix(splits["train"], columns),
                         [row["target"] for row in splits["train"]])
        models[name] = {
            "algorithm": "SimpleImputer + StandardScaler + LogisticRegression",
            "parameters": dict(MODEL_PARAMETERS),
            "feature_columns": list(columns),
            "fit_warnings": [str(item.message) for item in caught],
            "metrics": {
                split_name: _metrics(
                    splits[split_name],
                    pipeline.predict_proba(matrix(splits[split_name], columns))[:, 1],
                    float(top_fraction), sklearn_metrics,
                )
                for split_name in ("validation", "test")
            },
        }
    serialized = json.dumps(
        prepared, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "completed",
        "target_definition": target_definition.strip(),
        "dataset": {
            "rows": len(prepared),
            "establishments": len({row["license_number"] for row in prepared}),
            "min_date": prepared[0]["inspection_date"],
            "max_date": prepared[-1]["inspection_date"],
            "sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
        },
        "split_policy": {
            "train_end": train_end, "validation_end": validation_end,
            "description": "train: date < train_end; validation: train_end <= date < validation_end; test: date >= validation_end",
            "top_fraction": float(top_fraction),
            "top_k_rule": "ceil(n_cases * top_fraction); score ties break by prediction_id",
            "same_cases_for_both_models": True,
        },
        "splits": {name: _split_metadata(split) for name, split in splits.items()},
        "features": {
            **feature_sets, "theme": theme_columns,
            "ignored_theme_metadata_fields": ignored_fields,
        },
        "models": models,
        "versions": {
            "python": platform.python_version(), "numpy": np.__version__,
            "scikit_learn": sklearn.__version__, "model_spec": MODEL_SPEC_VERSION,
        },
        "notes": [
            "Targets were supplied by the caller; no labels or tags were generated.",
            "Both models and preprocessing are fitted on training cases only; parameters are fixed.",
            "Validation and test are reported without selecting parameters from either window.",
            "A comparison result is not an automatic claim of improvement or a deployment decision.",
            "Brier is lower-is-better; other reported comparison metrics are higher-is-better.",
            "Tag authenticity, fixture exclusion and point-in-time correctness are upstream responsibilities.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--train-end", required=True)
    parser.add_argument("--validation-end", required=True)
    parser.add_argument("--top-fraction", type=float, default=0.2)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        rows = payload.get("rows") if isinstance(payload, dict) else payload
        kwargs = {}
        if isinstance(payload, dict) and "target_definition" in payload:
            kwargs["target_definition"] = payload["target_definition"]
        result = compare_models(
            rows, args.train_end, args.validation_end, args.top_fraction, **kwargs,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    except (ValueError, RuntimeError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
