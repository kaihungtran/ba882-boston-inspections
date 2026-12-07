"""Scoring tests: synthetic data and a tiny sklearn model, no network or BigQuery."""

from __future__ import annotations

import logging
import sys
import types
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
import pytest
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from ml.src import model_io, score

NUMERIC = ["last_routine_n_critical", "prior_critical_rate", "critical_past_365d", "violations_past_365d",
           "n_prior_insp", "days_since_last_routine", "prior_enforcement_count"]
CATEGORICAL = ["license_category"]
FEATURES = NUMERIC + CATEGORICAL
CUTOFFS = {"high": 0.6, "medium": 0.3}
SCORE_DATE = date(2026, 12, 7)


def _frame(n: int = 40, seed: int = 0, data_through: str = "2026-12-01") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    n_prior = rng.integers(0, 30, n).astype(float)
    df = pd.DataFrame({
        "license_number": [f"L{i:04d}" for i in range(n)],
        "score_date": pd.Timestamp(SCORE_DATE),
        "inspection_date": pd.Timestamp(SCORE_DATE),
        "data_through": pd.Timestamp(data_through),
        "last_routine_n_critical": rng.integers(0, 4, n).astype(float),
        "prior_critical_rate": rng.uniform(0, 1, n),
        "critical_past_365d": rng.integers(0, 6, n).astype(float),
        "violations_past_365d": rng.integers(0, 50, n).astype(float),
        "n_prior_insp": n_prior,
        "days_since_last_routine": rng.integers(10, 600, n).astype(float),
        "prior_enforcement_count": rng.integers(0, 2, n).astype(float),
        "license_category": rng.choice(["FS", "FT", "RF", "MFW"], n),
        "neighborhood": rng.choice(["Back Bay", "Dorchester", None], n),
    })
    df.loc[df.index[:3], "days_since_last_routine"] = np.nan  # unknowns must not break anything
    return df


@pytest.fixture(scope="module")
def bundle_root(tmp_path_factory):
    train = _frame(200, seed=1)
    y = (train["last_routine_n_critical"] + train["prior_critical_rate"] * 2 > 2).astype(int)
    pre = ColumnTransformer([
        ("num", make_pipeline(SimpleImputer(strategy="median"), StandardScaler()), NUMERIC),
        ("cat", OneHotEncoder(handle_unknown="ignore"), CATEGORICAL),
    ])
    pipe = make_pipeline(pre, LogisticRegression(max_iter=500)).fit(train[FEATURES], y)
    bundle = {"pipeline": pipe, "feature_columns": FEATURES, "trained_through": "2025-10-19",
              "target": "critical_at_next_routine", "tier_cutoffs": CUTOFFS, "metrics": {"roc_auc": 0.9}}
    root = tmp_path_factory.mktemp("artifacts")
    model_io.save_bundle(bundle, "test-v1", root=root)
    return root


@pytest.fixture
def establishments():
    return pd.DataFrame({
        "license_number": [f"L{i:04d}" for i in range(35)],  # 5 licenses have no dim row
        "business_name": [f"Cafe {i}" for i in range(35)],
        "address": [f"{i} Main St" for i in range(35)],
        "license_category": "FS",
        "neighborhood": "Allston",
        "latitude": 42.35,
        "longitude": -71.06,
    })


# ---------- model_io ----------

def test_save_and_load_bundle_roundtrip(bundle_root):
    assert (bundle_root / "LATEST").read_text().strip() == "test-v1"
    assert (bundle_root / "test-v1" / "metadata.json").exists()
    b = model_io.load_bundle(root=bundle_root)
    assert b["model_version"] == "test-v1" and b["feature_columns"] == FEATURES
    assert model_io.load_bundle_from_uri(str(bundle_root))["model_version"] == "test-v1"
    assert model_io.load_bundle_from_uri(str(bundle_root / "test-v1" / "model.joblib"))["target"]


def test_save_bundle_validates(tmp_path, bundle_root):
    good = model_io.load_bundle(root=bundle_root)
    for key in model_io.REQUIRED_KEYS:
        if key == "model_version":
            continue  # filled in from `version`
        bad = {k: v for k, v in good.items() if k != key}
        with pytest.raises(ValueError, match=key):
            model_io.save_bundle(bad, "test-v1", root=tmp_path)
    with pytest.raises(ValueError, match="does not match"):
        model_io.save_bundle(good, "other", root=tmp_path)
    with pytest.raises(ValueError, match="medium <= high"):
        model_io.save_bundle({**good, "tier_cutoffs": {"high": 0.2, "medium": 0.5}}, "test-v1", root=tmp_path)
    with pytest.raises(ValueError, match="Invalid model_version"):
        model_io.save_bundle(good, "../evil", root=tmp_path)


def test_save_bundle_without_latest(tmp_path, bundle_root):
    good = model_io.load_bundle(root=bundle_root)
    model_io.save_bundle({**good, "model_version": "v2"}, "v2", root=tmp_path, set_latest=False)
    assert not (tmp_path / "LATEST").exists()
    with pytest.raises(FileNotFoundError):
        model_io.load_bundle(root=tmp_path)
    assert model_io.load_bundle("v2", root=tmp_path)["model_version"] == "v2"


# ---------- output ----------

def _score(bundle_root, establishments, frame=None):
    bundle = model_io.load_bundle(root=bundle_root)
    frame = _frame() if frame is None else frame
    probs = score.predict(bundle, frame)
    return frame, probs, score.build_output(frame, probs, bundle, establishments,
                                            scored_at=datetime(2026, 12, 7, 15, tzinfo=UTC))


def test_output_schema_and_dtypes(bundle_root, establishments):
    frame, _, out = _score(bundle_root, establishments)
    assert list(out.columns) == score.OUTPUT_COLUMNS
    assert len(out) == len(frame)
    assert all(isinstance(d, date) for d in out["score_date"]) and set(out["score_date"]) == {SCORE_DATE}
    assert set(out["data_through"]) == {date(2026, 12, 1)}
    assert str(out["risk_rank"].dtype) == "Int64"
    for col in ("risk_score", "risk_percentile", "latitude", "longitude"):
        assert out[col].dtype == "float64"
    assert str(out["scored_at"].dt.tz) == "UTC"
    assert set(out["model_version"]) == {"test-v1"}
    # dim_establishment join: 35 matched, 5 missing -> null name; frame category wins over dim's "FS"
    assert out["business_name"].notna().sum() == 35
    merged = out.set_index("license_number")
    assert merged.loc["L0001", "business_name"] == "Cafe 1"
    expected_cat = frame.set_index("license_number")["license_category"]
    assert (merged["license_category"].reindex(expected_cat.index) == expected_cat).all()
    # frame neighborhood None -> filled from dim (L0000-L0034) or stays null (L0035+)
    assert merged.loc[merged.index < "L0035", "neighborhood"].notna().all()


def test_ranks_percentiles_tiers(bundle_root, establishments):
    _, _, out = _score(bundle_root, establishments)
    n = len(out)
    assert sorted(out["risk_rank"].tolist()) == list(range(1, n + 1))
    assert out["risk_score"].is_monotonic_decreasing
    assert out["risk_percentile"].between(0, 100).all()
    assert out.loc[out["risk_rank"] == 1, "risk_percentile"].item() == 100
    expected = np.where(out["risk_score"] >= 0.6, "High", np.where(out["risk_score"] >= 0.3, "Medium", "Low"))
    assert (out["risk_tier"].to_numpy() == expected).all()
    assert set(out["risk_tier"]) <= {"High", "Medium", "Low"}
    for reasons in out["top_reasons"]:
        assert reasons and len(reasons.split("; ")) <= 3


def test_rank_ties_are_deterministic():
    frame = _frame(4)
    out = score.build_output(frame, [0.5, 0.5, 0.9, 0.1], {"tier_cutoffs": CUTOFFS, "model_version": "v"}, None)
    assert out["license_number"].tolist() == ["L0002", "L0000", "L0001", "L0003"]
    assert out["risk_rank"].tolist() == [1, 2, 3, 4]
    assert out["risk_tier"].tolist() == ["High", "Medium", "Medium", "Low"]
    assert out["business_name"].isna().all()


def test_build_output_rejects_bad_input():
    frame = _frame(3)
    b = {"tier_cutoffs": CUTOFFS, "model_version": "v"}
    with pytest.raises(ValueError, match="predictions"):
        score.build_output(frame, [0.1, 0.2], b, None)
    with pytest.raises(ValueError, match="probabilities"):
        score.build_output(frame, [0.1, 1.2, np.nan], b, None)
    dupes = pd.concat([frame, frame.iloc[:1]], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate"):
        score.build_output(dupes, [0.1, 0.2, 0.3, 0.4], b, None)
    with pytest.raises(ValueError, match="missing model features"):
        score.predict({"feature_columns": ["nope"], "pipeline": None}, frame)


def test_assign_tiers_boundaries():
    tiers = score.assign_tiers([0.0, 0.29, 0.3, 0.59, 0.6, 1.0], CUTOFFS)
    assert tiers.tolist() == ["Low", "Low", "Medium", "Medium", "High", "High"]
    with pytest.raises(ValueError):
        score.assign_tiers([0.5], {"high": 0.2, "medium": 0.4})


# ---------- reasons ----------

def test_reasons_repeat_offender():
    row = {"last_routine_n_critical": 2, "prev2_routine_target": 1, "prior_enforcement_count": 1,
           "prior_critical_rate": 0.6, "n_prior_insp": 5, "critical_past_365d": 4}
    r = score.reasons_for_row(row)
    assert r == ["Critical violations at each of the last two routine inspections (2)",
                 "Prior enforcement action on record (hearing/closure: 1)",
                 "Critical violations at 3 of 5 past inspections"]


def test_reasons_individual_rules():
    assert score.reasons_for_row({"last_routine_n_critical": 1}) == ["Critical violation at last routine inspection (1)"]
    assert score.reasons_for_row({"last_routine_had_critical": 1}) == ["Critical violation at last routine inspection"]
    assert score.reasons_for_row({"critical_past_365d": 3}) == ["3 critical violations in the past year"]
    assert score.reasons_for_row({"violations_past_365d": 42}) == ["42 violations of any kind in the past year"]
    assert score.reasons_for_row({"days_since_last_routine": 400}) == ["Overdue: last routine inspection 400 days ago"]
    assert score.reasons_for_row({"pest_311_250m_90d": 7})[0].startswith("7 rodent/pest complaints")
    assert "47%" in score.reasons_for_row({"nearby_critical_rate_250m_365d": 0.47})[0]
    assert score.reasons_for_row({"n_prior_insp": 0})[0].startswith("No inspection history")
    # a high rate over a single inspection is not a pattern
    assert score.reasons_for_row({"prior_critical_rate": 1.0, "n_prior_insp": 1}) == [score.NO_FLAGS_REASON]


def test_reasons_clean_missing_and_capped():
    clean = {"last_routine_n_critical": 0, "prior_critical_rate": 0.1, "n_prior_insp": 12, "critical_past_365d": 0,
             "violations_past_365d": 3, "days_since_last_routine": 120, "prior_enforcement_count": 0}
    assert score.reasons_for_row(clean) == [score.NO_FLAGS_REASON]
    assert score.reasons_for_row({}) == [score.NO_FLAGS_REASON]
    nans = pd.Series({"last_routine_n_critical": np.nan, "prior_critical_rate": pd.NA, "n_prior_insp": None})
    assert score.reasons_for_row(nans) == [score.NO_FLAGS_REASON]
    everything = {"last_routine_n_critical": 3, "prior_enforcement_count": 2, "prior_critical_rate": 0.9,
                  "n_prior_insp": 10, "critical_past_365d": 8, "violations_past_365d": 60,
                  "days_since_last_routine": 500}
    assert len(score.reasons_for_row(everything)) == 3
    assert len(score.reasons_for_row(everything, max_reasons=10)) == 6


# ---------- BigQuery SQL, freshness, tier mix ----------

def test_delete_query_is_scoped_to_run():
    sql, params = score.delete_query("p.d.ml_risk_scores", "2026-12-07", "v1")
    assert sql == "DELETE FROM `p.d.ml_risk_scores` WHERE score_date = @score_date AND model_version = @model_version"
    assert params == {"score_date": date(2026, 12, 7), "model_version": "v1"}


def test_write_scores_deletes_then_appends(bundle_root, establishments, monkeypatch):
    _, _, out = _score(bundle_root, establishments)
    calls = []

    class Job:
        num_dml_affected_rows = 0
        output_rows = len(out)

        def result(self):
            return self

    class FakeClient:
        def query(self, sql, job_config=None):
            calls.append(("query", sql, {p.name: p.value for p in job_config.query_parameters}))
            return Job()

        def load_table_from_dataframe(self, df, table_id, job_config=None):
            calls.append(("load", table_id, job_config.write_disposition))
            return Job()

    monkeypatch.setattr(score, "ensure_scores_table", lambda client, table_id=None: calls.append(("ensure",)))
    for _ in range(2):  # a rerun issues the same delete before appending again
        assert score.write_scores(FakeClient(), out, "p.d.t") == len(out)
    expected = [("ensure",),
                ("query", score.delete_query("p.d.t", SCORE_DATE, "test-v1")[0],
                 {"score_date": SCORE_DATE, "model_version": "test-v1"}),
                ("load", "p.d.t", "WRITE_APPEND")]
    assert calls == expected * 2


def test_stale_data_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="ml.src.score"):
        assert score.check_freshness(SCORE_DATE, date(2026, 12, 1)) == 6
        assert "Stale" not in caplog.text
        assert score.check_freshness(SCORE_DATE, date(2026, 10, 19)) == 49
    assert "Stale data" in caplog.text and "49 days" in caplog.text


def test_check_tier_mix():
    assert score.check_tier_mix({"High": 50, "Medium": 150, "Low": 800}) == []
    assert score.check_tier_mix({}) == ["no scored rows"]
    assert any("High" in p for p in score.check_tier_mix({"High": 60, "Low": 40}))
    assert any("Low" in p for p in score.check_tier_mix({"High": 1, "Medium": 4, "Low": 95}))


# ---------- end to end with a fake feature module ----------

def test_run_scoring_dry_run(bundle_root, establishments, tmp_path, monkeypatch, caplog):
    stale = _frame(data_through="2026-10-19")
    calls = {}
    fake = types.ModuleType("ml.src.features")
    fake.get_client = lambda: object()
    fake.build_feature_tables = lambda score_date=None, client=None: calls.setdefault("build", score_date)
    fake.load_scoring_frame = lambda score_date=None, client=None: stale
    monkeypatch.setitem(sys.modules, "ml.src.features", fake)
    monkeypatch.setattr(score, "fetch_establishments", lambda client: establishments)
    monkeypatch.setattr(score, "write_scores", lambda *a, **k: pytest.fail("dry run must not write to BigQuery"))

    out_csv = tmp_path / "scores.csv"
    with caplog.at_level(logging.WARNING, logger="ml.src.score"):
        summary = score.run_scoring("2026-12-07", dry_run=True, model_uri=None, artifact_root=bundle_root,
                                    out_path=out_csv)
    assert calls["build"] == "2026-12-07"
    assert summary["rows"] == 40 and summary["model_version"] == "test-v1"
    assert summary["data_lag_days"] == 49 and "Stale data" in caplog.text
    written = pd.read_csv(out_csv)
    assert list(written.columns) == score.OUTPUT_COLUMNS and len(written) == 40

    with pytest.raises(RuntimeError, match="not 2026-12-14"):
        score.run_scoring("2026-12-14", skip_build=True, dry_run=True, model_uri=None, artifact_root=bundle_root,
                          out_path=out_csv)


def test_predict_warns_on_categories_unseen_in_training(caplog):
    class Constant:
        def predict_proba(self, X):
            return np.column_stack([np.full(len(X), 0.8), np.full(len(X), 0.2)])

    bundle = {"pipeline": Constant(), "feature_columns": ["license_category"],
              "training_categories": {"license_category": ["FS", "FT"]}}
    frame = pd.DataFrame({"license_category": ["FS", "XX", None]})
    with caplog.at_level("WARNING"):
        probs = score.predict(bundle, frame)
    assert len(probs) == 3
    assert "2 rows have license_category values" in caplog.text
    assert "XX" in caplog.text and "<null>" in caplog.text
