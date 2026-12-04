"""Fixed, explicitly synthetic labeled cases test the local comparison logic."""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from build_theme_features import MODEL_FEATURE_COLUMNS
from compare_ml import _metrics, compare_models


def synthetic_rows() -> list[dict]:
    """Only a unit-test fixture; these are not project observations or results."""
    rows = []
    for prefix, month, count in (("tr", "01", 8), ("va", "02", 4), ("te", "03", 5)):
        for index in range(count):
            target = index % 2
            features = {key: 0 for key in MODEL_FEATURE_COLUMNS}
            features[MODEL_FEATURE_COLUMNS[0]] = target
            features[MODEL_FEATURE_COLUMNS[3]] = None if index % 3 == 0 else 7 + index
            features["tag_version"] = {"provider": "unit_test_fixture"}
            features["uses_fixture_tags"] = True
            rows.append({
                "prediction_id": f"{prefix}-{index}", "license_number": f"L-{index % 3}",
                "inspection_date": f"2026-{month}-{index + 1:02d}", "target": target,
                "baseline_features": {"prior_visits": index, "possibly_missing": None},
                "theme_features": features,
            })
    return rows


class ComparisonFixture:
    def setUp(self) -> None:
        self.rows = synthetic_rows()

    def compare(self, rows=None, **overrides):
        options = {"train_end": "2026-02-01", "validation_end": "2026-03-01"}
        options.update(overrides)
        return compare_models(self.rows if rows is None else rows, **options)


class CompareSchemaTests(ComparisonFixture, unittest.TestCase):
    def test_invalid_date_is_rejected_before_model_import(self) -> None:
        self.rows[0]["inspection_date"] = "2026-22-01"
        with self.assertRaisesRegex(ValueError, "inspection_date"):
            self.compare()

    def test_noncanonical_date_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "train_end"):
            self.compare(train_end="20260201")

    def test_boundaries_and_top_fraction_are_validated(self) -> None:
        for options in (
            {"train_end": "2026-03-01"}, {"top_fraction": 0},
            {"top_fraction": 1.1}, {"top_fraction": True},
            {"top_fraction": float("nan")},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.compare(**options)

    def test_training_single_class_is_an_error(self) -> None:
        for row in self.rows:
            if row["inspection_date"] < "2026-02-01":
                row["target"] = 0
        with self.assertRaisesRegex(ValueError, "training split must contain both"):
            self.compare()

    def test_empty_time_window_is_an_error(self) -> None:
        rows = [row for row in self.rows if not row["prediction_id"].startswith("va-")]
        with self.assertRaisesRegex(ValueError, "validation split is empty"):
            self.compare(rows)

    def test_missing_target_is_not_invented(self) -> None:
        self.rows[0].pop("target")
        with self.assertRaisesRegex(ValueError, "supplied integer target"):
            self.compare()

    def test_target_boolean_and_float_are_rejected(self) -> None:
        for value in (True, 0.0, 2):
            rows = copy.deepcopy(self.rows)
            rows[0]["target"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.compare(rows)

    def test_duplicate_prediction_ids_are_rejected(self) -> None:
        self.rows[1]["prediction_id"] = self.rows[0]["prediction_id"]
        with self.assertRaisesRegex(ValueError, "Duplicate prediction_id"):
            self.compare()

    def test_feature_schema_errors_are_rejected(self) -> None:
        for kind in ("missing_theme", "baseline_keys", "nonfinite", "target_feature"):
            rows = copy.deepcopy(self.rows)
            if kind == "missing_theme":
                del rows[0]["theme_features"][MODEL_FEATURE_COLUMNS[0]]
            elif kind == "baseline_keys":
                rows[0]["baseline_features"]["extra"] = 1
            elif kind == "nonfinite":
                rows[0]["baseline_features"]["prior_visits"] = math.inf
            else:
                rows[0]["baseline_features"]["target"] = 1
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.compare(rows)


class CompareFitTests(ComparisonFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Missing dependencies must fail this suite, not silently count as a pass.
        if importlib.util.find_spec("sklearn") is None:
            raise RuntimeError("Run ML comparison tests with the project's sklearn environment")

    def test_time_splits_and_same_evaluation_cases(self) -> None:
        result = self.compare()
        self.assertEqual(result["splits"]["train"]["n_cases"], 8)
        self.assertEqual(result["splits"]["validation"]["n_cases"], 4)
        self.assertEqual(result["splits"]["test"]["n_cases"], 5)
        self.assertEqual(result["splits"]["validation"]["min_date"], "2026-02-01")
        self.assertEqual(result["splits"]["test"]["min_date"], "2026-03-01")
        for model in result["models"].values():
            self.assertEqual(model["metrics"]["validation"]["n_cases"], 4)
            self.assertEqual(model["metrics"]["test"]["n_cases"], 5)
        self.assertTrue(result["split_policy"]["same_cases_for_both_models"])

    def test_allowlist_excludes_theme_metadata_and_retains_all_24_columns(self) -> None:
        result = self.compare()
        features = result["models"]["baseline_plus_themes"]["feature_columns"]
        self.assertEqual(features[-24:], list(MODEL_FEATURE_COLUMNS))
        self.assertNotIn("uses_fixture_tags", features)
        self.assertNotIn("tag_version", features)
        self.assertEqual(result["features"]["ignored_theme_metadata_fields"],
                         ["tag_version", "uses_fixture_tags"])

    def test_top_k_uses_ceiling_and_missing_columns_do_not_drop_cases(self) -> None:
        result = self.compare(top_fraction=0.3)
        for model in result["models"].values():
            test = model["metrics"]["test"]
            self.assertEqual(test["top_k"], 2)
            self.assertEqual(test["n_cases"], 5)
            self.assertIsInstance(test["brier"], float)
        self.assertEqual(result["dataset"]["rows"], 17)

    def test_metric_values_on_a_known_ranking(self) -> None:
        from sklearn import metrics
        rows = [
            {
                "prediction_id": str(index), "target": label,
                "inspection_date": "2026-03-01",
            }
            for index, label in enumerate((0, 1, 1, 0))
        ]
        result = _metrics(rows, [0.9, 0.8, 0.7, 0.1], 0.26, metrics)
        self.assertEqual(result["top_k"], 2)
        self.assertEqual(result["precision_at_top_k"], 0.5)
        self.assertEqual(result["recall_at_top_k"], 0.5)
        self.assertEqual(result["lift_at_top_k"], 1.0)
        self.assertAlmostEqual(result["brier"], 0.2375)
        self.assertAlmostEqual(result["roc_auc"], 0.5)
        self.assertAlmostEqual(result["average_precision"], 7 / 12)

    def test_single_class_evaluation_returns_null_metrics_and_warning(self) -> None:
        for row in self.rows:
            if row["prediction_id"].startswith("te-"):
                row["target"] = 0
        result = self.compare()
        for model in result["models"].values():
            metrics = model["metrics"]["test"]
            self.assertIsNone(metrics["roc_auc"])
            self.assertIsNone(metrics["average_precision"])
            self.assertIsNone(metrics["precision_at_top_k"])
            self.assertTrue(metrics["warnings"])

    def test_both_pipelines_fit_training_only(self) -> None:
        from sklearn.pipeline import Pipeline
        original_fit = Pipeline.fit
        fit_sizes = []

        def counted_fit(pipeline, features, labels, **kwargs):
            fit_sizes.append(len(labels))
            return original_fit(pipeline, features, labels, **kwargs)

        with patch.object(Pipeline, "fit", new=counted_fit):
            self.compare()
        self.assertEqual(fit_sizes, [8, 8])

    def test_reordering_is_reproducible_and_inputs_are_not_mutated(self) -> None:
        original = copy.deepcopy(self.rows)
        expected = self.compare(target_definition="unit-test fixture labels")
        actual = self.compare(list(reversed(self.rows)),
                              target_definition="unit-test fixture labels")
        self.assertEqual(actual, expected)
        self.assertEqual(self.rows, original)
        self.assertEqual(actual["target_definition"], "unit-test fixture labels")
        json.dumps(actual, allow_nan=False)
        self.assertNotIn("improved", actual)
        self.assertIn("scikit_learn", actual["versions"])


if __name__ == "__main__":
    unittest.main()
