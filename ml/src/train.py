"""Train, evaluate and save the critical-violation risk model.

    python -m ml.src.train                    # full run: tune, experiments, final model, figures, BQ metrics
    python -m ml.src.train --reuse-tuning     # skip the GBM/LR grids, reuse ml/artifacts/_work/tuning.json
    python -m ml.src.train --no-bq            # don't append metrics to BigQuery
    python -m ml.src.train --refresh-data     # reload ml_features from BigQuery instead of data/ml_features.parquet

Time split on inspection_date (ml.src.config): train < VALID_START <= valid < TEST_START <= test.
Every choice (hyperparameters, model family, calibration method) is made on valid; test is scored once at the
end for the chosen model and the rule-of-thumb baselines. The production model is then refit on everything
before TEST_START and calibrated on the test year (the most recent era); see ml/MODEL_CARD.md.
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import sklearn
import xgboost
from sklearn.calibration import CalibratedClassifierCV
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.frozen import FrozenEstimator
from sklearn.impute import SimpleImputer
from sklearn.inspection import permutation_importance
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder, StandardScaler
from xgboost import XGBClassifier

from ml.src.config import (
    ARTIFACT_DIR,
    BQ,
    METRICS_TABLE,
    TARGET,
    TEST_START,
    VALID_START,
)
from ml.src.evaluate import ranking_metrics, reliability_table
from ml.src.features import (
    AREA_FEATURES,
    CATEGORICAL_FEATURES,
    FEATURE_COLUMNS,
    HISTORY_FEATURES,
    TRAINING_PARQUET,
)
from ml.src.model_io import load_bundle, save_bundle

log = logging.getLogger(__name__)

SEED = 42
WORK_DIR = ARTIFACT_DIR / "_work"  # intermediate JSON (tuning results), gitignored with the artifacts
RULES = ["last_routine_n_critical", "critical_past_365d"]  # rules of thumb: rank by one history column
HIGH_TIER_SHARE, MEDIUM_TIER_SHARE = 0.10, 0.30  # top 10% High, next 20% Medium


# ---------- Data ----------

def load_data(refresh: bool = False) -> pd.DataFrame:
    """The training table: the local parquet copy if present, else BigQuery."""
    if TRAINING_PARQUET.exists() and not refresh:
        df = pd.read_parquet(TRAINING_PARQUET)
    else:
        from ml.src.features import load_training_frame
        df = load_training_frame()
        TRAINING_PARQUET.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(TRAINING_PARQUET, index=False)
    df["inspection_date"] = pd.to_datetime(df["inspection_date"])
    return df.sort_values(["inspection_date", "inspection_id"], ignore_index=True)


def split_by_time(df: pd.DataFrame) -> dict[str, pd.DataFrame]:
    d = df["inspection_date"]
    valid_start, test_start = pd.Timestamp(VALID_START), pd.Timestamp(TEST_START)
    return {
        "train": df[d < valid_start],
        "valid": df[(d >= valid_start) & (d < test_start)],
        "test": df[d >= test_start],
    }


def describe_splits(splits: dict[str, pd.DataFrame]) -> dict[str, dict[str, Any]]:
    return {name: {"rows": len(s), "base_rate": round(float(s[TARGET].mean()), 4),
                   "from": s["inspection_date"].min().date().isoformat(),
                   "to": s["inspection_date"].max().date().isoformat()}
            for name, s in splits.items()}


# ---------- Model pipelines (all preprocessing inside, so scoring passes raw feature columns) ----------

def _split_columns(features: list[str]) -> tuple[list[str], list[str]]:
    return [c for c in features if c not in CATEGORICAL_FEATURES], [c for c in features if c in CATEGORICAL_FEATURES]


def _onehot() -> Pipeline:
    # Rare neighborhoods are pooled so a handful of rows can't get their own coefficient / split.
    return make_pipeline(SimpleImputer(strategy="constant", fill_value="Unknown"),
                         OneHotEncoder(handle_unknown="infrequent_if_exist", min_frequency=50, sparse_output=False))


def lr_preprocessor(features: list[str]) -> ColumnTransformer:
    num, cat = _split_columns(features)
    # Median impute + a missing flag: "no 311 data yet" and "first inspection" are signals in themselves.
    numeric = make_pipeline(SimpleImputer(strategy="median", add_indicator=True), StandardScaler())
    return ColumnTransformer([("num", numeric, num), ("cat", _onehot(), cat)])


def tree_preprocessor(features: list[str], onehot: bool) -> ColumnTransformer:
    """Numeric columns pass through with NaN (trees handle missing natively); categoricals encoded."""
    num, cat = _split_columns(features)
    if onehot:
        cat_step = _onehot()
    else:
        cat_step = OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=np.nan)
    ct = ColumnTransformer([("num", "passthrough", num), ("cat", cat_step, cat)], verbose_feature_names_out=False)
    return ct.set_output(transform="pandas")


def make_lr(features: list[str], C: float = 0.1) -> Pipeline:
    return Pipeline([("prep", lr_preprocessor(features)),
                     ("model", LogisticRegression(C=C, max_iter=3000, random_state=SEED))])


def make_hgb(features: list[str], **params) -> Pipeline:
    _, cat = _split_columns(features)
    model = HistGradientBoostingClassifier(categorical_features=cat or None, early_stopping=False,
                                           random_state=SEED, **params)
    return Pipeline([("prep", tree_preprocessor(features, onehot=False)), ("model", model)])


def make_xgb(features: list[str], **params) -> Pipeline:
    model = XGBClassifier(tree_method="hist", eval_metric="aucpr", n_jobs=-1, random_state=SEED, **params)
    return Pipeline([("prep", tree_preprocessor(features, onehot=True)), ("model", model)])


MAKERS = {"logistic_regression": make_lr, "hist_gradient_boosting": make_hgb, "xgboost": make_xgb}


def fit_predict(kind: str, params: dict, features: list[str], train: pd.DataFrame,
                score_on: pd.DataFrame, target: str = TARGET) -> tuple[Pipeline, np.ndarray]:
    pipe = MAKERS[kind](features, **params)
    pipe.fit(train[features], train[target])
    return pipe, pipe.predict_proba(score_on[features])[:, 1]


# ---------- Tuning (on valid only) ----------

LR_GRID = [{"C": c} for c in (0.01, 0.1, 1.0)]
HGB_GRID = [  # 12 configs; the number of boosting rounds is picked per config from staged valid PR AUC
    {"learning_rate": 0.05, "max_leaf_nodes": leaves, "min_samples_leaf": leaf, "l2_regularization": l2}
    for leaves, leaf, l2 in itertools.product((15, 31, 63), (50, 200), (0.0, 1.0))
]
XGB_GRID = [  # 12 configs; rounds chosen by early stopping on valid PR AUC
    {"learning_rate": 0.05, "max_depth": depth, "min_child_weight": mcw, "reg_lambda": lam,
     "subsample": 0.8, "colsample_bytree": 0.8}
    for depth, mcw, lam in itertools.product((3, 5, 7), (1, 20), (1.0, 10.0))
]
HGB_MAX_ITER, XGB_MAX_ROUNDS, STAGE_STEP = 600, 1500, 10


def tune_lr(train: pd.DataFrame, valid: pd.DataFrame, features: list[str]) -> list[dict]:
    results = []
    for params in LR_GRID:
        _, p = fit_predict("logistic_regression", params, features, train, valid)
        results.append({"params": params, "valid_pr_auc": average_precision_score(valid[TARGET], p)})
        log.info("LR %s -> valid PR AUC %.4f", params, results[-1]["valid_pr_auc"])
    return results


def best_hgb_rounds(pipe: Pipeline, valid: pd.DataFrame, features: list[str]) -> tuple[int, float]:
    """Boosting rounds with the best valid PR AUC (checked every STAGE_STEP rounds)."""
    best = (0, -1.0)
    for i, proba in enumerate(pipe["model"].staged_predict_proba(pipe["prep"].transform(valid[features])), 1):
        if i % STAGE_STEP == 0:
            ap = average_precision_score(valid[TARGET], proba[:, 1])
            if ap > best[1]:
                best = (i, ap)
    return best


def tune_hgb(train: pd.DataFrame, valid: pd.DataFrame, features: list[str]) -> list[dict]:
    results = []
    for params in HGB_GRID:
        t0 = time.time()
        pipe, _ = fit_predict("hist_gradient_boosting", {**params, "max_iter": HGB_MAX_ITER}, features, train, valid)
        rounds, ap = best_hgb_rounds(pipe, valid, features)
        results.append({"params": {**params, "max_iter": rounds}, "valid_pr_auc": ap})
        log.info("HGB %s -> %d rounds, valid PR AUC %.4f (%.0fs)", params, rounds, ap, time.time() - t0)
    return results


def fit_xgb_early_stopping(params: dict, features: list[str], train: pd.DataFrame,
                           valid: pd.DataFrame, target: str = TARGET) -> Pipeline:
    """Fit preprocessing on train, then boost with early stopping on the (preprocessed) valid set."""
    pipe = make_xgb(features, n_estimators=XGB_MAX_ROUNDS, early_stopping_rounds=50, **params)
    prep = pipe["prep"].fit(train[features])
    pipe["model"].fit(prep.transform(train[features]), train[target],
                      eval_set=[(prep.transform(valid[features]), valid[target])], verbose=False)
    return pipe


def tune_xgb(train: pd.DataFrame, valid: pd.DataFrame, features: list[str]) -> list[dict]:
    results = []
    for params in XGB_GRID:
        t0 = time.time()
        pipe = fit_xgb_early_stopping(params, features, train, valid)
        p = pipe.predict_proba(valid[features])[:, 1]
        rounds = int(pipe["model"].best_iteration) + 1
        results.append({"params": {**params, "n_estimators": rounds},
                        "valid_pr_auc": average_precision_score(valid[TARGET], p)})
        log.info("XGB %s -> %d rounds, valid PR AUC %.4f (%.0fs)", params, rounds,
                 results[-1]["valid_pr_auc"], time.time() - t0)
    return results


def tune_all(train: pd.DataFrame, valid: pd.DataFrame, reuse: bool) -> dict[str, dict]:
    """Best params per family, cached in WORK_DIR/tuning.json so a rerun can skip the grids."""
    path = WORK_DIR / "tuning.json"
    if reuse and path.exists():
        log.info("Reusing tuning results from %s", path)
        return json.loads(path.read_text(encoding="utf-8"))
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    tuning = {}
    for kind, tuner in [("logistic_regression", tune_lr), ("hist_gradient_boosting", tune_hgb),
                        ("xgboost", tune_xgb)]:
        results = tuner(train, valid, FEATURE_COLUMNS)
        best = max(results, key=lambda r: r["valid_pr_auc"])
        tuning[kind] = {"best_params": best["params"], "best_valid_pr_auc": best["valid_pr_auc"], "all": results}
        path.write_text(json.dumps(tuning, indent=2), encoding="utf-8")  # save as we go
    return tuning


def refit(kind: str, params: dict, features: list[str], train: pd.DataFrame, target: str = TARGET) -> Pipeline:
    """Fit a family with fixed (already tuned) params: rounds come from tuning, so no early stopping here."""
    pipe = MAKERS[kind](features, **params)
    return pipe.fit(train[features], train[target])


# ---------- Baselines, family comparison and experiments (all judged on valid) ----------

def rule_scores(df: pd.DataFrame, column: str) -> np.ndarray:
    """A rule of thumb ranks by one history column; unknown history ranks at the bottom."""
    return df[column].fillna(-1).to_numpy(dtype=float)


def compare_families(splits: dict, tuning: dict) -> tuple[dict, dict]:
    """Each family with its tuned params, fit on train, scored on valid. Returns metrics and fitted pipelines."""
    results, fitted = {}, {}
    train, valid = splits["train"], splits["valid"]
    for rule in RULES:
        results[(f"rule: {rule}", "valid")] = ranking_metrics(valid[TARGET], rule_scores(valid, rule))
    for kind, t in tuning.items():
        pipe = refit(kind, t["best_params"], FEATURE_COLUMNS, train)
        fitted[kind] = pipe
        results[(kind, "valid")] = ranking_metrics(valid[TARGET], pipe.predict_proba(valid[FEATURE_COLUMNS])[:, 1])
        log.info("%s valid: PR AUC %.4f, ROC AUC %.4f", kind, results[(kind, "valid")]["pr_auc"],
                 results[(kind, "valid")]["roc_auc"])
    return results, fitted


def run_experiments(splits: dict, kind: str, params: dict) -> dict[str, list[dict]]:
    """Questions for the presentation, each answered with the chosen family on valid."""
    train, valid = splits["train"], splits["valid"]

    def score(name: str, features: list[str], tr: pd.DataFrame, target: str = TARGET,
              va: pd.DataFrame = valid) -> dict:
        p = refit(kind, params, features, tr, target).predict_proba(va[features])[:, 1]
        m = ranking_metrics(va[target], p)
        log.info("experiment %-45s PR AUC %.4f  P@20%% %.3f", name, m["pr_auc"], m["precision_at_20pct"])
        return {"experiment": name, "train_rows": len(tr), "n_features": len(features), **m}

    window = [score("all years (2006+), era flag", FEATURE_COLUMNS, train)]
    for start in ("2015-01-01", "2020-01-01"):
        window.append(score(f"since {start[:4]}", FEATURE_COLUMNS, train[train["inspection_date"] >= start]))

    history_cat = HISTORY_FEATURES + CATEGORICAL_FEATURES
    ablation = [
        score("history only", HISTORY_FEATURES, train),
        score("history + category/neighborhood", history_cat, train),
        score("history + area (311, nearby inspections)", HISTORY_FEATURES + AREA_FEATURES, train),
        score("all features", FEATURE_COLUMNS, train),
    ]

    # Alternative label: any ** or *** violation. Reported for comparison only; the official target is unchanged.
    alt = {s: d.assign(major_or_critical=((d["n_major"] + d["n_critical"]) > 0).astype(int))
           for s, d in splits.items()}
    alt_target = [score("target = any ** or ***", FEATURE_COLUMNS, alt["train"], "major_or_critical",
                        alt["valid"])]
    return {"window": window, "ablation": ablation, "alt_target": alt_target}


def choose_family(results: dict) -> str:
    """Highest valid PR AUC; a simpler family wins if it is within 0.002 (noise between nearby configs)."""
    order = ["logistic_regression", "hist_gradient_boosting", "xgboost"]  # simplest first
    best = max(results[(k, "valid")]["pr_auc"] for k in order)
    return next(k for k in order if results[(k, "valid")]["pr_auc"] >= best - 0.002)


# ---------- Calibration ----------

def calibrate(pipe: Pipeline, method: str, cal: pd.DataFrame, features: list[str]) -> CalibratedClassifierCV:
    """Map a fitted model's scores to probabilities on a later, held-out period (the model itself is frozen)."""
    return CalibratedClassifierCV(FrozenEstimator(pipe), method=method).fit(cal[features], cal[TARGET])


def choose_calibration(pipe: Pipeline, valid: pd.DataFrame, features: list[str]) -> tuple[str, dict]:
    """Fit each method on the first half of valid and compare Brier on the second half (in time order)."""
    half = len(valid) // 2
    first, second = valid.iloc[:half], valid.iloc[half:]
    briers = {"uncalibrated": brier_score_loss(second[TARGET], pipe.predict_proba(second[features])[:, 1])}
    for method in ("sigmoid", "isotonic"):
        cal = calibrate(pipe, method, first, features)
        briers[method] = brier_score_loss(second[TARGET], cal.predict_proba(second[features])[:, 1])
    log.info("calibration Brier on late valid: %s", {k: round(v, 5) for k, v in briers.items()})
    # Sigmoid keeps the model's ranking exactly; isotonic is a step function that ties many scores, which
    # blurs the ranked list inspectors use. So isotonic must clearly win (Brier better by > 0.001) to be chosen.
    method = "isotonic" if briers["isotonic"] < briers["sigmoid"] - 0.001 else "sigmoid"
    return method, briers


# ---------- Figures (reports/figures/phase2_*.png) ----------

FIG_DIR = Path(__file__).resolve().parents[2] / "reports" / "figures"
BLUE, ORANGE, GREY, INK, INK2, GRID = "#257de0", "#f47230", "#9c9c9c", "#191919", "#666666", "#e7e7e7"
READABLE = {  # feature -> slide label
    "last_routine_n_critical": "Critical violations at last routine visit",
    "prior_violations_total": "Violations, all prior visits",
    "days_since_first_insp": "Days since first inspection",
    "days_since_prev": "Days since previous visit",
    "prev_n_violations": "Violations at previous visit",
    "days_since_last_routine": "Days since last routine visit",
    "violations_past_365d": "Violations, past year",
    "prior_critical_rate": "Share of past visits with a critical",
    "prev_n_critical": "Critical violations at previous visit",
    "critical_past_365d": "Critical violations, past year",
    "n_prior_insp": "Number of prior inspections",
    "prev_result_fail": "Failed previous visit",
    "prior_critical_total": "Critical violations, all prior visits",
    "prev_n_major": "Major (**) violations at previous visit",
    "major_past_365d": "Major (**) violations, past year",
    "last_routine_had_critical": "Any critical at last routine visit",
    "prev2_routine_target": "Any critical two routine visits ago",
    "prior_enforcement_count": "Prior enforcement actions",
    "had_followup_since_last_routine": "Follow-up since last routine visit",
    "fda_code_era": "FDA Food Code era (2020+)",
    "month": "Month of inspection",
    "license_category": "License category",
    "neighborhood": "Neighborhood",
    "has_location": "Has a known location",
    "pest_311_250m_90d": "Rodent/pest 311 calls within 250 m, 90 days",
    "pest_311_250m_365d": "Rodent/pest 311 calls within 250 m, 1 year",
    "food_safety_311_250m_90d": "Other food-safety 311 calls within 250 m, 90 days",
    "nearby_routine_inspections_250m_365d": "Inspections of neighbors within 250 m, 1 year",
    "nearby_critical_rate_250m_365d": "Neighbors' critical rate within 250 m, 1 year",
    "nearby_pest_inspections_250m_365d": "Neighbors with pest findings within 250 m, 1 year",
}
FAMILY_LABEL = {"logistic_regression": "Logistic regression", "hist_gradient_boosting": "Gradient boosting (sklearn)",
                "xgboost": "XGBoost"}


def _style(ax, grid_axis: str = "y") -> None:
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#c2c2c2")
    ax.tick_params(colors=INK2, labelsize=10)
    ax.grid(axis=grid_axis, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def _hbars(ax, labels, values, highlight=None, fmt="{:.3f}") -> None:
    """Horizontal bars, value labelled at the end; the highlighted bar is blue, the rest grey."""
    colors = [BLUE if (highlight is not None and i == highlight) else GREY for i in range(len(values))]
    y = np.arange(len(values))[::-1]
    ax.barh(y, values, color=colors, height=0.62, edgecolor="white", linewidth=2)
    ax.set_yticks(y, labels)
    for yi, v in zip(y, values):
        ax.text(v, yi, " " + fmt.format(v), va="center", color=INK, fontsize=10)
    ax.set_xlim(0, max(values) * 1.18)
    _style(ax, "x")


def make_figures(fig_data: dict) -> list[Path]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from ml.src.evaluate import gains_curve

    plt.rcParams.update({"font.size": 11, "axes.titlesize": 13, "axes.titleweight": "bold",
                         "axes.titlecolor": INK, "axes.labelcolor": INK2})
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    paths = []

    # 1. Gains: share of critical violations caught vs share of inspections made, test year
    y, p_model, p_rule, rule = fig_data["y_test"], fig_data["p_test"], fig_data["p_rule"], fig_data["rule"]
    fig, ax = plt.subplots(figsize=(7.5, 5))
    for scores, color, label in [(p_model, BLUE, "Risk model"), (p_rule, ORANGE, f"Rule: {READABLE[rule].lower()}")]:
        x, c = gains_curve(y, scores)
        ax.plot(x * 100, c * 100, color=color, linewidth=2.2, label=label)
        at20 = c[int(round(0.2 * len(y)))] * 100
        ax.plot([20], [at20], "o", color=color, markersize=8, markeredgecolor="white", markeredgewidth=2)
        ax.annotate(f"{at20:.0f}%", (20, at20), xytext=(8, -4 if color == ORANGE else 4),
                    textcoords="offset points", color=INK, fontsize=11, fontweight="bold")
    ax.plot([0, 100], [0, 100], color=GREY, linestyle="--", linewidth=1.5, label="Random order")
    ax.axvline(20, color="#c2c2c2", linewidth=1)
    ax.set(xlim=(0, 100), ylim=(0, 100), xlabel="Share of routine inspections, riskiest first (%)",
           ylabel="Share of all critical violations found (%)")
    ax.set_title("Visiting the top 20% by model score finds far more critical violations", loc="left")
    ax.legend(frameon=False, loc="lower right", labelcolor=INK)
    _style(ax, "both")
    paths.append(_save(fig, "phase2_fig1_gains.png"))

    # 2. Calibration: predicted vs observed by decile, test year
    rel = fig_data["reliability"]
    fig, ax = plt.subplots(figsize=(6, 5))
    lim = float(max(rel["mean_predicted"].max(), rel["observed_rate"].max()) * 105)
    ax.plot([0, lim], [0, lim], color=GREY, linestyle="--", linewidth=1.5, label="Perfect calibration")
    ax.plot(rel["mean_predicted"] * 100, rel["observed_rate"] * 100, "-o", color=BLUE, linewidth=2,
            markersize=8, markeredgecolor="white", markeredgewidth=2, label="Risk model (deciles)")
    ax.set(xlim=(0, lim), ylim=(0, lim), xlabel="Predicted chance of a critical violation (%)",
           ylabel="Observed rate (%)")
    ax.set_title("Higher predicted risk, higher observed rate\n(test year ran ~4 points above the predictions)",
                 loc="left")
    ax.legend(frameon=False, loc="upper left", labelcolor=INK)
    _style(ax, "both")
    paths.append(_save(fig, "phase2_fig2_calibration.png"))

    # 3. Permutation importance (top 15), valid year
    imp = fig_data["importance"].head(15)
    fig, ax = plt.subplots(figsize=(8, 6))
    _hbars(ax, [READABLE.get(f, f) for f in imp.index], imp.to_numpy(), highlight=None, fmt="{:.4f}")
    ax.set_xlabel("Drop in PR AUC when the feature is shuffled")
    ax.xaxis.set_major_locator(plt.MaxNLocator(5))
    ax.set_title("Own inspection history and neighbors' records drive the predictions", loc="left")
    paths.append(_save(fig, "phase2_fig3_importance.png"))

    # 4. Model comparison on the test year: two metrics -> two panels, same model order
    comp = fig_data["comparison"]  # index = model label, columns = pr_auc, precision_at_20pct
    best = list(comp.index).index(fig_data["final_label"])
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.2), sharey=True)
    _hbars(axes[0], comp.index, comp["pr_auc"].to_numpy(), best)
    axes[0].set_title("PR AUC", loc="left")
    _hbars(axes[1], comp.index, comp["precision_at_20pct"].to_numpy() * 100, best, fmt="{:.1f}%")
    axes[1].set_title("Precision in the top 20% (%)", loc="left")
    fig.suptitle("Test year (Oct 2025 - Oct 2026): every model beats the rules of thumb", x=0.01, ha="left",
                 fontsize=13, fontweight="bold", color=INK)
    paths.append(_save(fig, "phase2_fig4_model_comparison.png"))

    # 5. Experiments on the validation year: training window and feature groups
    exp = fig_data["experiments"]
    fig, axes = plt.subplots(1, 2, figsize=(12, 3.8))
    for ax, key, title in [(axes[0], "window", "Training window"), (axes[1], "ablation", "Feature groups")]:
        rows = exp[key]
        vals = np.array([r["pr_auc"] for r in rows])
        _hbars(ax, [r["experiment"] for r in rows], vals, int(np.argmax(vals)))
        ax.set_xlim(vals.min() * 0.9, vals.max() * 1.03)
        ax.set_title(title + " (validation PR AUC)", loc="left")
    fig.suptitle("Training on all years and adding area signals (311 calls, nearby inspections) each improve the model",
                 x=0.01, ha="left", fontsize=13, fontweight="bold", color=INK)
    paths.append(_save(fig, "phase2_fig5_experiments.png"))
    plt.close("all")
    return paths


def _save(fig, name: str) -> Path:
    path = FIG_DIR / name
    fig.tight_layout()
    fig.savefig(path, dpi=200, facecolor="white", bbox_inches="tight")
    return path


# ---------- Outputs: BigQuery metrics, MLflow ----------

def write_metrics_to_bq(model_version: str, results: dict) -> int:
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    from ml.src.features import get_client
    now = datetime.now(UTC)
    rows = [{"model_version": model_version, "split": split, "model_name": model, "metric": k, "value": float(v),
             "created_at": now} for (model, split), m in results.items() for k, v in m.items()
            if v is not None and np.isfinite(v)]
    schema = [bigquery.SchemaField("model_version", "STRING"), bigquery.SchemaField("split", "STRING"),
              bigquery.SchemaField("model_name", "STRING"), bigquery.SchemaField("metric", "STRING"),
              bigquery.SchemaField("value", "FLOAT64"), bigquery.SchemaField("created_at", "TIMESTAMP")]
    client = get_client()
    table_id = f"{BQ.project}.{BQ.ml}.{METRICS_TABLE}"
    # Rerunning the same model version replaces its rows instead of duplicating them.
    try:
        client.query(f"delete from `{table_id}` where model_version = @v", job_config=bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter("v", "STRING", model_version)])).result()
    except NotFound:
        pass  # first run: the load below creates the table
    job = client.load_table_from_dataframe(
        pd.DataFrame(rows), table_id,
        job_config=bigquery.LoadJobConfig(schema=schema, write_disposition="WRITE_APPEND"))
    job.result()
    return len(rows)


def log_mlflow(model_version: str, params: dict, test_metrics: dict, artifacts: list[Path]) -> None:
    """Local MLflow tracking in SQLite (ml/mlruns/mlflow.db, gitignored). Skipped if mlflow isn't installed."""
    try:
        import mlflow
    except ImportError:
        log.info("mlflow not installed; skipping experiment logging")
        return
    store = Path(__file__).resolve().parents[1] / "mlruns"
    store.mkdir(exist_ok=True)
    try:  # best effort: metrics.json and the BigQuery metrics table are the record of truth
        mlflow.set_tracking_uri(f"sqlite:///{(store / 'mlflow.db').as_posix()}")
        mlflow.set_experiment("critical-violation-risk")
        with mlflow.start_run(run_name=model_version):
            mlflow.log_params({k: str(v) for k, v in params.items()})
            mlflow.log_metrics({f"test_{k}": float(v) for k, v in test_metrics.items()})
            for path in artifacts:
                mlflow.log_artifact(str(path))
    except Exception as exc:  # e.g. mlflow-skinny without SQLAlchemy
        log.warning("MLflow logging skipped: %s", exc)


# ---------- Main ----------

def main(argv: list[str] | None = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reuse-tuning", action="store_true")
    parser.add_argument("--no-bq", action="store_true")
    parser.add_argument("--refresh-data", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    df = load_data(refresh=args.refresh_data)
    splits = split_by_time(df)
    split_info = describe_splits(splits)
    log.info("splits: %s", split_info)
    train, valid, test = splits["train"], splits["valid"], splits["test"]

    # 1. Tune each family and compare on valid
    tuning = tune_all(train, valid, reuse=args.reuse_tuning)
    results, fitted = compare_families(splits, tuning)
    kind = choose_family(results)
    params = tuning[kind]["best_params"]
    log.info("chosen family: %s %s", kind, params)

    # 2. Experiments with the chosen family (valid only)
    experiments = run_experiments(splits, kind, params)

    # 3. Calibrate the train-fit model on valid (method chosen on a valid split, in time order)
    model = fitted[kind]
    method, cal_briers = choose_calibration(model, valid, FEATURE_COLUMNS)
    calibrated = calibrate(model, method, valid, FEATURE_COLUMNS)

    # 4. Test year, scored once: the calibrated final model, the other families and the rules
    final_label = f"{FAMILY_LABEL[kind]}, calibrated (final)"
    p_test = calibrated.predict_proba(test[FEATURE_COLUMNS])[:, 1]
    results[(final_label, "test")] = ranking_metrics(test[TARGET], p_test)
    results[(final_label, "valid")] = ranking_metrics(valid[TARGET], calibrated.predict_proba(valid[FEATURE_COLUMNS])[:, 1])
    for other, pipe in fitted.items():
        if other != kind:
            results[(other, "test")] = ranking_metrics(test[TARGET], pipe.predict_proba(test[FEATURE_COLUMNS])[:, 1])
    for rule in RULES:
        results[(f"rule: {rule}", "test")] = ranking_metrics(test[TARGET], rule_scores(test, rule))
    test_metrics = results[(final_label, "test")]
    log.info("TEST (final): %s", {k: round(v, 4) for k, v in test_metrics.items()})

    # 5. Permutation importance on valid (drop in PR AUC)
    perm = permutation_importance(model, valid[FEATURE_COLUMNS], valid[TARGET], scoring="average_precision",
                                  n_repeats=5, random_state=SEED, n_jobs=-1)
    importance = pd.Series(perm.importances_mean, index=FEATURE_COLUMNS).sort_values(ascending=False)

    # 6. Production model: same config refit on everything before the test year, calibrated on the test year
    #    (the most recent labelled data). Reported test metrics above come from the train-fit model.
    production = calibrate(refit(kind, params, FEATURE_COLUMNS, pd.concat([train, valid])), method, test,
                           FEATURE_COLUMNS)
    p_prod_test = production.predict_proba(test[FEATURE_COLUMNS])[:, 1]
    tier_cutoffs = {"high": float(np.quantile(p_prod_test, 1 - HIGH_TIER_SHARE)),
                    "medium": float(np.quantile(p_prod_test, 1 - MEDIUM_TIER_SHARE))}

    model_version = f"risk-v1-{datetime.now(UTC):%Y%m%d}"
    bundle = {
        "pipeline": production,
        "feature_columns": list(FEATURE_COLUMNS),
        "model_version": model_version,
        "trained_through": df["inspection_date"].max().date().isoformat(),
        "target": "target: routine inspection records any *** (critical) violation",
        "tier_cutoffs": tier_cutoffs,
        "metrics": test_metrics,
        # The production pipeline was calibrated on the test year, so it has no held-out score of its own.
        "metrics_source": "test year, scored by the train-fit / valid-calibrated model before the production refit",
        # Scoring warns about category values the model never saw (the encoder would accept them silently).
        "training_categories": {c: sorted(df[c].dropna().astype(str).unique().tolist()) for c in CATEGORICAL_FEATURES},
        "model_family": kind,
        "params": params,
        "calibration_method": method,
        "calibration_brier_late_valid": cal_briers,
        "split": {"valid_start": VALID_START, "test_start": TEST_START, **split_info},
        "production_fit": "refit on all rows before test_start; calibrated on the test year",
        "feature_importance": importance.round(5).to_dict(),
        "sklearn_version": sklearn.__version__,
        "xgboost_version": xgboost.__version__,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    out_dir = save_bundle(bundle, model_version, set_latest=True)
    check = load_bundle()["pipeline"].predict_proba(df[FEATURE_COLUMNS].head(5))[:, 1]
    log.info("saved %s to %s; reload check %s", model_version, out_dir, np.round(check, 3))

    # 7. Report: metrics JSON next to the artifact, figures, BigQuery, MLflow
    report = {
        "model_version": model_version, "family": kind, "params": params, "calibration": method,
        "calibration_brier_late_valid": cal_briers, "tier_cutoffs": tier_cutoffs, "splits": split_info,
        "metrics": {f"{m} | {s}": v for (m, s), v in results.items()},
        "experiments": experiments, "importance_top15": importance.head(15).round(5).to_dict(),
        "tuning_best": {k: {"params": v["best_params"], "valid_pr_auc": v["best_valid_pr_auc"]}
                        for k, v in tuning.items()},
        "reliability_test": reliability_table(test[TARGET], p_test).round(4).to_dict(orient="records"),
    }
    (ARTIFACT_DIR / model_version / "metrics.json").write_text(json.dumps(report, indent=2, default=str),
                                                               encoding="utf-8")
    comparison_order = [f"rule: {r}" for r in RULES] + [k for k in MAKERS if k != kind] + [final_label]
    def comparison_label(m: str) -> str:
        return f"Rule: {READABLE[m[6:]].lower()}" if m.startswith("rule: ") else FAMILY_LABEL.get(m, m)

    comparison = pd.DataFrame({comparison_label(m): results[(m, "test")]
                               for m in comparison_order}).T[["pr_auc", "precision_at_20pct"]]
    best_rule = max(RULES, key=lambda r: results[(f"rule: {r}", "valid")]["pr_auc"])
    figures = make_figures({
        "y_test": test[TARGET].to_numpy(), "p_test": p_test, "p_rule": rule_scores(test, best_rule),
        "rule": best_rule, "reliability": reliability_table(test[TARGET], p_test), "importance": importance,
        "comparison": comparison, "final_label": final_label, "experiments": experiments,
    })
    if not args.no_bq:
        log.info("wrote %d metric rows to BigQuery", write_metrics_to_bq(model_version, results))
    log_mlflow(model_version, {"family": kind, **params, "calibration": method}, test_metrics, figures)
    return report


if __name__ == "__main__":
    main()
