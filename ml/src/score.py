"""Weekly batch scoring: risk that each active establishment's next routine inspection finds a critical (***) violation.

    python -m ml.src.score [--score-date YYYY-MM-DD] [--model-version V] [--skip-build] [--dry-run] [--out PATH]

Steps:
1. Load the model bundle: ML_MODEL_URI (gs:// or local) if set, else ml/artifacts/<version or LATEST>/.
2. Unless --skip-build, rebuild the feature tables for score_date (ml.src.features.build_feature_tables).
3. Load the scoring frame (one row per active license) and predict P(critical).
4. Join name/address/location from dim_establishment, rank, assign tiers, attach plain-English reasons.
5. Write to `{BQ.project}.{BQ.ml}.ml_risk_scores` (delete rows for the same score_date + model_version, then
   append, so reruns are idempotent), or with --dry-run to a local CSV (default data/ml_risk_scores_<date>_<version>.csv).

--dry-run still *reads* BigQuery and, without --skip-build, still rebuilds the feature tables.
The pure parts (reasons_for_row, assign_tiers, build_output, check_tier_mix, delete_query) need no BigQuery.
"""

from __future__ import annotations

import argparse
import importlib
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ml.src.config import ARTIFACT_DIR, BQ, ML_DIR, MODEL_URI, SCORES_TABLE
from ml.src.model_io import load_bundle, load_bundle_from_uri

log = logging.getLogger(__name__)

OUTPUT_SCHEMA: list[tuple[str, str]] = [
    ("score_date", "DATE"),
    ("license_number", "STRING"),
    ("business_name", "STRING"),
    ("address", "STRING"),
    ("license_category", "STRING"),
    ("neighborhood", "STRING"),
    ("latitude", "FLOAT64"),
    ("longitude", "FLOAT64"),
    ("risk_score", "FLOAT64"),       # calibrated P(critical violation at next routine inspection)
    ("risk_rank", "INT64"),          # 1 = riskiest; ties broken by license_number
    ("risk_percentile", "FLOAT64"),  # 0-100, 100 = riskiest
    ("risk_tier", "STRING"),         # High / Medium / Low (bundle tier_cutoffs)
    ("top_reasons", "STRING"),       # up to MAX_REASONS plain-English reasons, '; '-joined
    ("data_through", "DATE"),        # last inspection date in the warehouse when features were built
    ("model_version", "STRING"),
    ("scored_at", "TIMESTAMP"),
]
OUTPUT_COLUMNS = [name for name, _ in OUTPUT_SCHEMA]
TIERS = ("High", "Medium", "Low")

STALE_AFTER_DAYS = 14   # warn when score_date - data_through exceeds this
MAX_REASONS = 3
NO_FLAGS_REASON = "No major risk flags in inspection history"

# ---- Reason thresholds ----
# Calibrated on routine inspections since 2023 in data/features_v0.parquet (base critical rate 22%):
#   prior_critical_rate >= 0.5      top ~20% of rows, 40% critical
#   critical_past_365d >= 3         top ~14%,          43% critical
#   violations_past_365d >= 30      top ~10%,          42% critical
#   days_since_last_routine > 365   ~8% of rows; not riskier on its own, but tells inspectors the visit is overdue
# The two area thresholds are provisional until the 311 / nearby features exist in the warehouse.
HIGH_PRIOR_CRITICAL_RATE = 0.5
MIN_PRIOR_INSP_FOR_RATE = 2      # a rate over 1 inspection says little
MANY_CRITICAL_365D = 3
MANY_VIOLATIONS_365D = 30
LONG_GAP_DAYS = 365
MANY_PEST_311_90D = 5            # rodent/pest 311 complaints within 250 m, last 90 days
HIGH_NEARBY_CRITICAL_RATE = 0.4  # share of nearby (250 m) inspections with a critical, last 365 days


# ---------- Reasons ----------

def _num(row: Mapping[str, Any], name: str) -> float | None:
    """The feature as a float, or None if the column is missing or the value is null."""
    value = row.get(name) if hasattr(row, "get") else None
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def reasons_for_row(row: Mapping[str, Any], max_reasons: int = MAX_REASONS) -> list[str]:
    """Plain-English reasons for one establishment's score, most important first (at most max_reasons).

    Deterministic rules on the feature values, ordered roughly by the model's permutation importance
    (own critical history first, then volume, then area context, then timing). Missing features are skipped.
    Returns [NO_FLAGS_REASON] if no rule fires.
    """
    reasons: list[str] = []

    # 1. Critical violation at the last routine inspection (the strongest single signal).
    last_crit = _num(row, "last_routine_n_critical")
    had_crit = _num(row, "last_routine_had_critical")
    prev2 = _num(row, "prev2_routine_target")
    if (last_crit is not None and last_crit > 0) or (last_crit is None and had_crit == 1):
        count = f" ({int(last_crit)})" if last_crit is not None else ""
        if prev2 == 1:
            reasons.append(f"Critical violations at each of the last two routine inspections{count}")
        else:
            reasons.append(f"Critical violation at last routine inspection{count}")

    # 2. Prior enforcement (hearing, TSOP, closure).
    enforcement = _num(row, "prior_enforcement_count")
    if enforcement is not None and enforcement >= 1:
        reasons.append(f"Prior enforcement action on record (hearing/closure: {int(enforcement)})")

    # 3. Share of past inspections with a critical violation.
    rate = _num(row, "prior_critical_rate")
    n_prior = _num(row, "n_prior_insp")
    if rate is not None and rate >= HIGH_PRIOR_CRITICAL_RATE and (n_prior is None or n_prior >= MIN_PRIOR_INSP_FOR_RATE):
        if n_prior:
            reasons.append(f"Critical violations at {round(rate * n_prior)} of {int(n_prior)} past inspections")
        else:
            reasons.append(f"Critical violations at {rate:.0%} of past inspections")

    # 4. Recent volume.
    crit_365 = _num(row, "critical_past_365d")
    if crit_365 is not None and crit_365 >= MANY_CRITICAL_365D:
        reasons.append(f"{_plural(int(crit_365), 'critical violation')} in the past year")
    viol_365 = _num(row, "violations_past_365d")
    if viol_365 is not None and viol_365 >= MANY_VIOLATIONS_365D:
        reasons.append(f"{int(viol_365)} violations of any kind in the past year")

    # 5. Area context.
    pests = _num(row, "pest_311_250m_90d")
    if pests is not None and pests >= MANY_PEST_311_90D:
        reasons.append(f"{int(pests)} rodent/pest complaints (311) within 250 m in the last 90 days")
    nearby = _num(row, "nearby_critical_rate_250m_365d")
    if nearby is not None and nearby >= HIGH_NEARBY_CRITICAL_RATE:
        reasons.append(f"Nearby establishments had critical violations at {nearby:.0%} of inspections in the past year")

    # 6. Timing / history.
    gap = _num(row, "days_since_last_routine")
    if gap is not None and gap > LONG_GAP_DAYS:
        reasons.append(f"Overdue: last routine inspection {int(gap)} days ago")
    if n_prior == 0:
        reasons.append("No inspection history (first inspection), so the score reflects category and area")

    return reasons[:max_reasons] or [NO_FLAGS_REASON]


# ---------- Ranking, tiers, output ----------

def assign_tiers(scores: Sequence[float] | np.ndarray | pd.Series, cutoffs: Mapping[str, float]) -> np.ndarray:
    """'High' if score >= cutoffs['high'], 'Medium' if >= cutoffs['medium'], else 'Low'."""
    high, medium = float(cutoffs["high"]), float(cutoffs["medium"])
    if medium > high:
        raise ValueError(f"tier cutoffs need medium <= high, got {dict(cutoffs)}")
    s = np.asarray(scores, dtype=float)
    return np.where(s >= high, "High", np.where(s >= medium, "Medium", "Low")).astype(object)


def _to_date(values) -> pd.Series:
    return pd.to_datetime(pd.Series(values), errors="coerce").dt.date


def build_output(frame: pd.DataFrame, probs, bundle: Mapping[str, Any], establishments: pd.DataFrame | None,
                 scored_at: datetime | None = None) -> pd.DataFrame:
    """Assemble the ml_risk_scores rows (columns in OUTPUT_COLUMNS order, sorted by risk_rank).

    frame: the scoring frame (license_number, score_date, data_through + features).
    probs: P(critical) per frame row, 1-d, or predict_proba output (column 1 is used).
    establishments: dim_establishment rows (license_number, business_name, address, latitude, longitude,
        license_category, neighborhood); may be None/empty. The frame's category/neighborhood win when present.
    """
    probs = np.asarray(probs, dtype=float)
    if probs.ndim == 2:
        probs = probs[:, 1]
    if len(probs) != len(frame):
        raise ValueError(f"{len(probs)} predictions for {len(frame)} rows")
    if not np.all(np.isfinite(probs)) or probs.min(initial=0) < 0 or probs.max(initial=0) > 1:
        raise ValueError("Predictions must be finite probabilities in [0, 1]")
    for col in ("license_number", "score_date", "data_through"):
        if col not in frame.columns:
            raise ValueError(f"Scoring frame has no {col!r} column")
    if frame["license_number"].duplicated().any():
        dupes = frame.loc[frame["license_number"].duplicated(), "license_number"].head(5).tolist()
        raise ValueError(f"Scoring frame has duplicate license_number values, e.g. {dupes}")

    out = pd.DataFrame({
        "license_number": frame["license_number"].astype(str).to_numpy(),
        "score_date": _to_date(frame["score_date"].to_numpy()),
        "data_through": _to_date(frame["data_through"].to_numpy()),
        "risk_score": probs,
        "top_reasons": ["; ".join(reasons_for_row(r)) for r in frame.to_dict("records")],
    })
    for col in ("license_category", "neighborhood"):
        out[col] = frame[col].to_numpy() if col in frame.columns else None

    est_cols = ["business_name", "address", "latitude", "longitude", "license_category", "neighborhood"]
    est = establishments if establishments is not None else pd.DataFrame(columns=["license_number"])
    est = est.reindex(columns=["license_number", *est_cols]).copy()
    est["license_number"] = est["license_number"].astype(str)
    est = est.drop_duplicates("license_number").rename(
        columns={"license_category": "_est_category", "neighborhood": "_est_neighborhood"})
    out = out.merge(est, on="license_number", how="left", validate="one_to_one")
    out["license_category"] = out["license_category"].fillna(out.pop("_est_category"))
    out["neighborhood"] = out["neighborhood"].fillna(out.pop("_est_neighborhood"))

    out = out.sort_values(["risk_score", "license_number"], ascending=[False, True], ignore_index=True)
    out["risk_rank"] = pd.array(np.arange(1, len(out) + 1), dtype="Int64")
    out["risk_percentile"] = out["risk_score"].rank(pct=True, method="max") * 100.0
    out["risk_tier"] = assign_tiers(out["risk_score"], bundle["tier_cutoffs"])
    out["model_version"] = str(bundle["model_version"])
    ts = pd.Timestamp(scored_at or datetime.now(UTC))
    out["scored_at"] = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    for col in ("latitude", "longitude", "risk_score", "risk_percentile"):
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")
    for col in ("business_name", "address", "license_category", "neighborhood"):
        out[col] = out[col].astype(object).where(out[col].notna(), None)
    return out[OUTPUT_COLUMNS]


def check_freshness(score_date: date, data_through: date | None, max_days: int = STALE_AFTER_DAYS) -> int | None:
    """Days between data_through and score_date; logs a warning if more than max_days."""
    if data_through is None or pd.isna(data_through):
        log.warning("Scoring frame has no data_through; cannot check data freshness")
        return None
    lag = (pd.Timestamp(score_date) - pd.Timestamp(data_through)).days
    if lag > max_days:
        log.warning("Stale data: score_date %s is %d days after the last inspection in the warehouse (%s). "
                    "Scores reflect history only up to %s.", score_date, lag, data_through, data_through)
    return lag


def check_tier_mix(counts: Mapping[str, int]) -> list[str]:
    """Problems with a run's tier counts (empty list = sane). Used by the Airflow check task.

    Fails if there are no rows, if more than half the establishments are High, or if one tier holds
    more than 90% of rows (cutoffs no longer fit the score distribution).
    """
    total = sum(int(v) for v in counts.values())
    if total == 0:
        return ["no scored rows"]
    problems = []
    unknown = set(counts) - set(TIERS)
    if unknown:
        problems.append(f"unexpected tiers {sorted(unknown)}")
    high = int(counts.get("High", 0)) / total
    if high > 0.5:
        problems.append(f"{high:.0%} of establishments are High risk (> 50%)")
    for tier in TIERS:
        share = int(counts.get(tier, 0)) / total
        if share > 0.9:
            problems.append(f"{share:.0%} of establishments are in tier {tier} (> 90%)")
    return problems


def predict(bundle: Mapping[str, Any], frame: pd.DataFrame) -> np.ndarray:
    cols = list(bundle["feature_columns"])
    missing = [c for c in cols if c not in frame.columns]
    if missing:
        raise ValueError(f"Scoring frame is missing model features: {missing}")
    # The one-hot encoder maps unseen or null categories to "infrequent" without complaint, so flag them here.
    for col, seen in (bundle.get("training_categories") or {}).items():
        if col in frame.columns:
            values = frame[col].astype("string")
            unseen = values.isna() | ~values.isin(seen)
            if unseen.any():
                log.warning("%d rows have %s values the model never saw in training: %s", int(unseen.sum()), col,
                            sorted(values[unseen].fillna("<null>").unique().tolist())[:10])
    return np.asarray(bundle["pipeline"].predict_proba(frame[cols]))[:, 1]


# ---------- BigQuery (thin wrappers; not unit-tested against a real warehouse) ----------

def scores_table_id() -> str:
    return f"{BQ.project}.{BQ.ml}.{SCORES_TABLE}"


def delete_query(table_id: str, score_date: date | str, model_version: str) -> tuple[str, dict[str, Any]]:
    """SQL + parameters that remove an earlier run of the same score_date and model_version."""
    sql = f"DELETE FROM `{table_id}` WHERE score_date = @score_date AND model_version = @model_version"
    return sql, {"score_date": pd.Timestamp(score_date).date(), "model_version": str(model_version)}


def _bq_schema():
    from google.cloud import bigquery

    return [bigquery.SchemaField(name, type_) for name, type_ in OUTPUT_SCHEMA]


def ensure_scores_table(client, table_id: str | None = None):
    """Create the dataset and the scores table (partitioned by score_date, clustered by license_number)."""
    from google.cloud import bigquery

    table_id = table_id or scores_table_id()
    project, dataset, _ = table_id.split(".")
    ds = bigquery.Dataset(f"{project}.{dataset}")
    ds.location = BQ.location
    client.create_dataset(ds, exists_ok=True)
    table = bigquery.Table(table_id, schema=_bq_schema())
    table.time_partitioning = bigquery.TimePartitioning(type_=bigquery.TimePartitioningType.DAY, field="score_date")
    table.clustering_fields = ["license_number"]
    table.description = "Weekly risk of a critical (***) violation at the next routine inspection (ml.src.score)."
    return client.create_table(table, exists_ok=True)


def write_scores(client, out: pd.DataFrame, table_id: str | None = None) -> int:
    """Delete rows for this (score_date, model_version), then append `out`. Returns rows loaded."""
    from google.cloud import bigquery

    table_id = table_id or scores_table_id()
    ensure_scores_table(client, table_id)
    for (score_date, version), _ in out.groupby(["score_date", "model_version"]):
        sql, params = delete_query(table_id, score_date, version)
        job = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("score_date", "DATE", params["score_date"]),
            bigquery.ScalarQueryParameter("model_version", "STRING", params["model_version"]),
        ]))
        job.result()
        log.info("Deleted %s earlier rows for %s / %s", job.num_dml_affected_rows or 0, score_date, version)
    job = client.load_table_from_dataframe(out, table_id, job_config=bigquery.LoadJobConfig(
        schema=_bq_schema(), write_disposition=bigquery.WriteDisposition.WRITE_APPEND))
    job.result()
    log.info("Loaded %d rows into %s", job.output_rows, table_id)
    return int(job.output_rows)


def fetch_establishments(client) -> pd.DataFrame:
    sql = ("SELECT license_number, business_name, address, license_category, neighborhood, latitude, longitude "
           f"FROM {BQ.table(BQ.marts, 'dim_establishment')}")
    return client.query(sql).to_dataframe(create_bqstorage_client=False)


def fetch_tier_counts(client, score_date: date | str, model_version: str | None = None,
                      table_id: str | None = None) -> dict[str, int]:
    """{tier: rows} in the scores table for score_date (and model_version if given)."""
    from google.cloud import bigquery

    table_id = table_id or scores_table_id()
    where = "score_date = @score_date" + (" AND model_version = @model_version" if model_version else "")
    params = [bigquery.ScalarQueryParameter("score_date", "DATE", pd.Timestamp(score_date).date())]
    if model_version:
        params.append(bigquery.ScalarQueryParameter("model_version", "STRING", model_version))
    sql = f"SELECT risk_tier, COUNT(*) AS n FROM `{table_id}` WHERE {where} GROUP BY risk_tier"
    rows = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params)).result()
    return {r["risk_tier"]: int(r["n"]) for r in rows}


# ---------- Orchestration ----------

def load_model(model_version: str | None = None, model_uri: str | None = MODEL_URI,
               artifact_root: Path | str = ARTIFACT_DIR, storage_client=None) -> dict[str, Any]:
    """From model_uri (ML_MODEL_URI) if set, else the local artifact dir. version None = LATEST."""
    if model_uri:
        log.info("Loading model from %s (version %s)", model_uri, model_version or "LATEST")
        return load_bundle_from_uri(model_uri, model_version, storage_client=storage_client)
    return load_bundle(model_version, root=artifact_root)


def run_scoring(score_date: str | date | None = None, model_version: str | None = None, skip_build: bool = False,
                dry_run: bool = False, client=None, model_uri: str | None = MODEL_URI,
                artifact_root: Path | str = ARTIFACT_DIR, out_path: Path | str | None = None,
                storage_client=None) -> dict[str, Any]:
    """Score every active license and write the results. Returns a JSON-safe run summary."""
    # Lazy: needs BigQuery; keeps the pure functions importable anywhere.
    features = importlib.import_module("ml.src.features")

    wanted = pd.Timestamp(score_date).date() if score_date else None
    bundle = load_model(model_version, model_uri, artifact_root, storage_client)
    log.info("Model %s (target %s, trained through %s), test metrics (%s): %s", bundle["model_version"],
             bundle["target"], bundle["trained_through"], bundle.get("metrics_source", "see model card"),
             bundle.get("metrics"))

    client = client or features.get_client()
    date_arg = wanted.isoformat() if wanted else None
    if not skip_build:
        log.info("Building feature tables for score_date=%s", date_arg or "default")
        features.build_feature_tables(score_date=date_arg, client=client)
    frame = features.load_scoring_frame(score_date=date_arg, client=client)
    if frame.empty:
        raise RuntimeError(f"Scoring frame is empty for score_date={date_arg or 'default'}")

    frame_dates = set(_to_date(frame["score_date"].to_numpy()).dropna())
    if len(frame_dates) != 1:
        raise RuntimeError(f"Scoring frame should hold exactly one score_date, found {sorted(frame_dates)}")
    actual = frame_dates.pop()
    if wanted and actual != wanted:
        raise RuntimeError(f"Scoring frame is for {actual}, not {wanted}; rebuild features (drop --skip-build)")

    data_through = _to_date(frame["data_through"].to_numpy()).dropna().max()
    lag = check_freshness(actual, data_through)

    probs = predict(bundle, frame)
    out = build_output(frame, probs, bundle, fetch_establishments(client))
    tiers = {t: int(n) for t, n in out["risk_tier"].value_counts().items()}
    summary: dict[str, Any] = {
        "score_date": actual.isoformat(), "model_version": bundle["model_version"], "rows": len(out),
        "tier_counts": tiers, "data_through": str(data_through), "data_lag_days": lag,
        "missing_establishment": int(out["business_name"].isna().sum()),
    }
    problems = check_tier_mix(tiers)
    if problems:
        log.warning("Tier mix looks off: %s", "; ".join(problems))

    if dry_run:
        path = Path(out_path) if out_path else (
            ML_DIR.parent / "data" / f"ml_risk_scores_{actual.isoformat()}_{bundle['model_version']}.csv")
        path.parent.mkdir(parents=True, exist_ok=True)
        out.to_csv(path, index=False)
        summary["output"] = str(path)
        log.info("Dry run: wrote %d rows to %s", len(out), path)
    else:
        write_scores(client, out)
        summary["output"] = scores_table_id()
    log.info("Scoring summary: %s", summary)
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m ml.src.score", description=__doc__.split("\n\n")[0])
    p.add_argument("--score-date", help="YYYY-MM-DD (default: let the feature module choose, i.e. today)")
    p.add_argument("--model-version", help="model version (default: LATEST)")
    p.add_argument("--skip-build", action="store_true", help="reuse the existing scoring feature table")
    p.add_argument("--dry-run", action="store_true", help="write a local CSV instead of BigQuery")
    p.add_argument("--out", help="CSV path for --dry-run (default: data/ml_risk_scores_<date>_<version>.csv)")
    args = p.parse_args(argv)
    if args.score_date:
        datetime.strptime(args.score_date, "%Y-%m-%d")  # noqa: DTZ007 -- validates the format only
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run_scoring(score_date=args.score_date, model_version=args.model_version, skip_build=args.skip_build,
                dry_run=args.dry_run, out_path=args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
