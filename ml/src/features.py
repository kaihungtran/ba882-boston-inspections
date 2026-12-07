"""Feature tables for the critical-violation model: build them in BigQuery and load them into pandas.

    python -m ml.src.features                          # build both tables (score_date = today), save parquet
    python -m ml.src.features --score-date 2026-10-20  # score as of another date
    python -m ml.src.features --skip-build             # only reload ml_features into data/ml_features.parquet

Both tables come from one query, ml/sql/ml_feature_base.sql: real inspections plus one synthetic routine
inspection per active license on score_date, run through the same window code (spec §5 in
ml/dbt_feature_spec.md). Training rows and scoring rows therefore share every feature definition.
"""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from google.cloud import bigquery

from ml.src.config import BQ, SCORING_TABLE, TRAINING_TABLE

SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
REPO_DIR = Path(__file__).resolve().parents[2]
TRAINING_PARQUET = REPO_DIR / "data" / "ml_features.parquet"

# Spatial / 311 signals, kept as a group so the modeler can train with and without them.
AREA_FEATURES: list[str] = [
    "has_location",
    "pest_311_250m_90d",
    "pest_311_250m_365d",
    "food_safety_311_250m_90d",
    "nearby_routine_inspections_250m_365d",
    "nearby_critical_rate_250m_365d",
    "nearby_pest_inspections_250m_365d",
]

# The establishment's own record before the visit (int_inspection_history), plus calendar context.
HISTORY_FEATURES: list[str] = [
    "fda_code_era",
    "month",
    "last_routine_n_critical",
    "prior_violations_total",
    "days_since_first_insp",
    "days_since_prev",
    "prev_n_violations",
    "days_since_last_routine",
    "violations_past_365d",
    "prior_critical_rate",
    "prev_n_critical",
    "critical_past_365d",
    "n_prior_insp",
    "prev_result_fail",
    "prior_critical_total",
    "prev_n_major",
    "major_past_365d",
    "last_routine_had_critical",
    "prev2_routine_target",
    "prior_enforcement_count",
    "had_followup_since_last_routine",
]

NUMERIC_FEATURES: list[str] = HISTORY_FEATURES + AREA_FEATURES
CATEGORICAL_FEATURES: list[str] = ["license_category", "neighborhood"]
FEATURE_COLUMNS: list[str] = NUMERIC_FEATURES + CATEGORICAL_FEATURES

# Label columns kept next to the features in ml_features (never model inputs).
TRAINING_KEYS = ["inspection_id", "license_number", "inspection_date"]
LABEL_COLUMNS = ["target", "result_fail", "n_major", "n_critical"]
SCORING_KEYS = ["license_number", "score_date", "inspection_date", "data_through"]


def get_client() -> bigquery.Client:
    return bigquery.Client(project=BQ.project, location=BQ.location)


def base_sql(score_date: str) -> str:
    """The shared feature query with dataset names and score_date filled in."""
    template = (SQL_DIR / "ml_feature_base.sql").read_text(encoding="utf-8")
    return template.format(
        project=BQ.project, marts=BQ.marts, intermediate=BQ.intermediate, score_date=score_date
    )


def data_through(client: bigquery.Client) -> dt.date:
    """Latest inspection date in the source mart."""
    sql = f"select max(inspection_date) as d from {BQ.table(BQ.marts, 'fct_inspections')}"
    return next(iter(client.query(sql).result())).d


def _ensure_ml_dataset(client: bigquery.Client) -> None:
    dataset = bigquery.Dataset(f"{BQ.project}.{BQ.ml}")
    dataset.location = BQ.location
    client.create_dataset(dataset, exists_ok=True)


def build_feature_tables(score_date: str | None = None, client: bigquery.Client | None = None) -> dict:
    """Create or replace ml_features and ml_scoring_features in BQ.ml. Returns row counts and dates."""
    client = client or get_client()
    # Default: today in Boston, the same date the weekly DAG uses.
    score_date = score_date or dt.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    through = data_through(client)
    # The scoring row must be the last row of its license, or it would sit inside real rows' windows.
    if dt.date.fromisoformat(score_date) <= through:
        raise ValueError(f"score_date {score_date} must be after the last inspection on file ({through})")

    _ensure_ml_dataset(client)
    features = ",\n    ".join(FEATURE_COLUMNS)
    training = BQ.table(BQ.ml, TRAINING_TABLE)
    scoring = BQ.table(BQ.ml, SCORING_TABLE)
    # One script: compute the base once into a temp table, then split it.
    script = f"""
create temp table feature_base as (
{base_sql(score_date)}
);

create or replace table {training} as
select
    inspection_id, license_number, inspection_date,
    target, cast(result_fail as int64) as result_fail, n_major, n_critical,
    {features}
from feature_base
where not is_scoring_row and is_routine;

create or replace table {scoring} as
select
    license_number,
    date '{score_date}' as score_date,
    inspection_date,
    date '{through.isoformat()}' as data_through,
    {features}
from feature_base
where is_scoring_row;
"""
    client.query(script).result()

    counts = {}
    for name, table in [(TRAINING_TABLE, training), (SCORING_TABLE, scoring)]:
        counts[name] = next(iter(client.query(f"select count(*) as n from {table}").result())).n
    return {**counts, "score_date": score_date, "data_through": through.isoformat()}


def _fix_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """Numeric features as float64 (NaN for NULL), categoricals as plain str, dates as datetime64."""
    for col in NUMERIC_FEATURES + [c for c in LABEL_COLUMNS if c in df.columns]:
        df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
    for col in CATEGORICAL_FEATURES:
        df[col] = df[col].astype(object).where(df[col].notna(), None)
    for col in ["inspection_date", "score_date", "data_through"]:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col])
    df["license_number"] = df["license_number"].astype(object)
    return df


def load_training_frame(client: bigquery.Client | None = None) -> pd.DataFrame:
    """ml_features as a DataFrame, sorted by date (one row per routine inspection)."""
    client = client or get_client()
    sql = f"select * from {BQ.table(BQ.ml, TRAINING_TABLE)} order by inspection_date, inspection_id"
    df = client.query(sql).to_dataframe(create_bqstorage_client=False)
    df = _fix_dtypes(df)
    df["inspection_id"] = df["inspection_id"].astype("int64")
    df["target"] = df["target"].astype("int64")  # never NULL on real inspections
    return df


def load_scoring_frame(score_date: str | None = None, client: bigquery.Client | None = None) -> pd.DataFrame:
    """ml_scoring_features for one score_date (default: the latest one in the table)."""
    client = client or get_client()
    table = BQ.table(BQ.ml, SCORING_TABLE)
    if score_date:
        where = f"score_date = date '{dt.date.fromisoformat(score_date).isoformat()}'"
    else:
        where = f"score_date = (select max(score_date) from {table})"
    sql = f"select * from {table} where {where} order by license_number"
    return _fix_dtypes(client.query(sql).to_dataframe(create_bqstorage_client=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the ML feature tables in BigQuery.")
    parser.add_argument("--score-date", help="YYYY-MM-DD; default today")
    parser.add_argument("--skip-build", action="store_true", help="only download ml_features to parquet")
    args = parser.parse_args()

    client = get_client()
    if not args.skip_build:
        print(build_feature_tables(args.score_date, client=client))
    df = load_training_frame(client)
    TRAINING_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(TRAINING_PARQUET, index=False)
    print(f"saved {len(df):,} rows to {TRAINING_PARQUET}")


if __name__ == "__main__":
    main()
