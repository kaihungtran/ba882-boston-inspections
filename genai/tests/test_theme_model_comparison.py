"""Tests for the #29 comparison helpers (needs pandas; skipped in the standard-library environment)."""
import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

HAVE_PANDAS = importlib.util.find_spec("pandas") is not None and importlib.util.find_spec("sklearn") is not None


@unittest.skipUnless(HAVE_PANDAS, "pandas and scikit-learn are only needed for the ML comparison")
class ThemeModelComparisonTests(unittest.TestCase):
    def setUp(self):
        import pandas as pd
        from theme_model_comparison import THEME_COLUMNS
        self.pd, self.columns = pd, THEME_COLUMNS

    def themes(self, ids):
        row = {c: (True if c.endswith("_latest_inspection") else 2) for c in self.columns}
        return self.pd.DataFrame([{"inspection_id": str(i), **row} for i in ids])

    def test_prepare_casts_ids_and_flags(self):
        from theme_model_comparison import prepare_theme_frame

        frame = self.themes([1, 2])
        frame.loc[1, self.columns[0]] = None
        out = prepare_theme_frame(frame)
        self.assertEqual(str(out["inspection_id"].dtype), "int64")
        self.assertTrue(all(str(out[c].dtype) == "float64" for c in self.columns))
        self.assertTrue(out[self.columns[0]].isna().iloc[1])

    def test_prepare_rejects_duplicate_inspections(self):
        from theme_model_comparison import prepare_theme_frame

        with self.assertRaisesRegex(ValueError, "more than one row"):
            prepare_theme_frame(self.themes([1, 1]))

    def test_join_is_left_and_reports_coverage(self):
        from theme_model_comparison import join_themes, prepare_theme_frame

        training = self.pd.DataFrame({"inspection_id": [1, 2, 3], "target": [0, 1, 0]})
        joined, coverage = join_themes(training, prepare_theme_frame(self.themes([1, 3])))
        self.assertEqual(len(joined), 3)
        self.assertEqual(coverage, {"training_rows": 3, "with_theme_row": 2, "share": 0.6667})
        self.assertTrue(joined.loc[joined.inspection_id == 2, self.columns].isna().all(axis=None))

    def test_paired_bootstrap_identical_scores_have_zero_delta(self):
        from sklearn.metrics import roc_auc_score
        from theme_model_comparison import paired_bootstrap

        y = [0, 1, 0, 1, 1, 0, 0, 1]
        s = [0.1, 0.9, 0.2, 0.7, 0.6, 0.3, 0.4, 0.8]
        result = paired_bootstrap(y, s, s, roc_auc_score, n=50)
        self.assertEqual(result["delta"], 0.0)
        self.assertEqual(result["ci95"], [0.0, 0.0])


if __name__ == "__main__":
    unittest.main()
