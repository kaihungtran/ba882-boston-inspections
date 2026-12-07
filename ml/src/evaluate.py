"""Ranking and calibration metrics for the critical-violation model.

Inspectors can visit only a slice of establishments each week, so the headline metrics are about the top of
the ranking (precision / lift / recall in the top 10-20%), with ROC AUC, PR AUC and Brier score alongside.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

TOP_FRACTIONS = (0.10, 0.20)
TOP_K = (100, 200)


def _top_mask(scores: np.ndarray, n_top: int) -> np.ndarray:
    """Boolean mask for the n_top highest scores (stable: ties broken by position)."""
    order = np.argsort(-scores, kind="stable")
    mask = np.zeros(len(scores), dtype=bool)
    mask[order[:n_top]] = True
    return mask


def precision_recall_at(y: np.ndarray, scores: np.ndarray, n_top: int) -> tuple[float, float]:
    """Precision and recall among the n_top highest-scored rows."""
    n_top = max(1, min(int(n_top), len(y)))
    hit = y[_top_mask(scores, n_top)].sum()
    return float(hit / n_top), float(hit / max(y.sum(), 1))


def ranking_metrics(y, scores) -> dict[str, float]:
    """All metrics for one model on one split. Brier only means something for probabilities."""
    y = np.asarray(y, dtype=int)
    s = np.asarray(scores, dtype=float)
    base = float(y.mean())
    out = {
        "n": float(len(y)),
        "base_rate": base,
        "roc_auc": float(roc_auc_score(y, s)),
        "pr_auc": float(average_precision_score(y, s)),
    }
    for frac in TOP_FRACTIONS:
        pct = int(round(frac * 100))
        p, r = precision_recall_at(y, s, int(round(frac * len(y))))
        out[f"precision_at_{pct}pct"] = p
        out[f"recall_at_{pct}pct"] = r
        out[f"lift_at_{pct}pct"] = p / base if base else float("nan")
    for k in TOP_K:
        out[f"precision_at_top{k}"] = precision_recall_at(y, s, k)[0]
    if s.min() >= 0 and s.max() <= 1:
        out["brier"] = float(brier_score_loss(y, s))
        out["mean_predicted"] = float(s.mean())
    return out


def reliability_table(y, probs, n_bins: int = 10) -> pd.DataFrame:
    """Mean predicted vs observed rate by predicted-probability decile (equal-count bins)."""
    df = pd.DataFrame({"y": np.asarray(y, dtype=int), "p": np.asarray(probs, dtype=float)})
    df["bin"] = pd.qcut(df["p"].rank(method="first"), n_bins, labels=False) + 1
    return (df.groupby("bin")
              .agg(n=("y", "size"), mean_predicted=("p", "mean"), observed_rate=("y", "mean"))
              .reset_index())


def gains_curve(y, scores) -> tuple[np.ndarray, np.ndarray]:
    """Share of rows inspected (x) vs share of all critical violations caught (y), highest scores first."""
    y = np.asarray(y, dtype=int)
    order = np.argsort(-np.asarray(scores, dtype=float), kind="stable")
    caught = np.concatenate([[0], np.cumsum(y[order])]) / max(y.sum(), 1)
    share = np.arange(len(y) + 1) / len(y)
    return share, caught


def metrics_frame(results: dict[tuple[str, str], dict[str, float]]) -> pd.DataFrame:
    """{(model, split): metrics} -> tidy table with one row per model x split."""
    rows = [{"model": m, "split": s, **v} for (m, s), v in results.items()]
    return pd.DataFrame(rows)
