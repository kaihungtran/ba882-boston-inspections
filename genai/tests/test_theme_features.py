"""Meaningful offline examples: these assertions do not measure LLM accuracy."""

import sys
import unittest
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from build_theme_features import build_from_payload, build_theme_features
from contracts import INPUT_SCHEMA_VERSION, THEMES, normalize_history

VERSION = {"provider": "offline_fixture", "model": "scripted-demo", "prompt_version": "tagging_v1_draft"}


def event(identifier, when, license_number="A", complete=True):
    return {
        "inspection_id": identifier, "license_number": license_number,
        "inspection_date": when, "violations_complete": complete,
    }


def observation(identifier, inspection_id, description="Hot Holding", license_number="A"):
    return {
        "violation_id": identifier, "inspection_id": inspection_id,
        "license_number": license_number, "violation_description": description,
    }


def tag(description="Hot Holding", theme="temperature_control", **extra):
    return {
        **VERSION, "violation_description": description, "theme": theme,
        "reason": "Scripted test fixture, not an LLM prediction",
        "status": "fixture_only", **extra,
    }


def run_features(events, observations, tags=None, cutoff="2026-11-14", allow=True):
    return build_theme_features(
        events, observations, [tag()] if tags is None else tags,
        [{"prediction_id": "p", "license_number": "A", "feature_as_of": cutoff}],
        VERSION, allow_fixtures=allow,
    )[0]


class HistoricalThemeTests(unittest.TestCase):
    def test_excludes_today_future_and_other_establishments(self):
        events = [
            event("past", "2026-11-13"), event("today", "2026-11-14"),
            event("future", "2026-11-15"), event("other", "2026-11-12", "B"),
        ]
        rows = [
            observation("v1", "past"), observation("v2", "today"),
            observation("v3", "future"), observation("v4", "other", license_number="B"),
        ]
        result = run_features(events, rows)
        self.assertEqual(result["history_quality"]["inspection_count"], 1)
        self.assertEqual(result["theme_temperature_control_prior_inspection_count"], 1)
        self.assertEqual(result["theme_temperature_control_days_since_last_seen"], 1)

    def test_window_boundaries_are_left_inclusive(self):
        cutoff = date(2026, 11, 14)
        events = [event(str(d), (cutoff - timedelta(days=d)).isoformat()) for d in (90, 91, 365, 366)]
        rows = [observation("v" + e["inspection_id"], e["inspection_id"]) for e in events]
        result = run_features(events, rows)
        self.assertEqual(result["theme_temperature_control_inspection_count_90d"], 1)
        self.assertEqual(result["theme_temperature_control_inspection_count_365d"], 3)
        self.assertEqual(result["theme_temperature_control_prior_inspection_count"], 4)

    def test_observations_and_inspections_have_separate_grains(self):
        events = [event("i", "2026-10-01")]
        first = observation("v1", "i")
        result = run_features(events, [first, deepcopy(first), observation("v2", "i")])
        self.assertEqual(result["history_quality"]["violation_count"], 2)
        self.assertEqual(result["theme_temperature_control_prior_inspection_count"], 1)

    def test_latest_inspection_with_no_violations_is_not_skipped(self):
        result = run_features(
            [event("old", "2026-09-01"), event("latest", "2026-11-01")],
            [observation("v1", "old")],
        )
        self.assertEqual(result["theme_temperature_control_prior_inspection_count"], 1)
        for theme in THEMES:
            self.assertIs(result[f"theme_{theme}_latest_inspection"], False)

    def test_missing_tags_are_unknown_not_negative(self):
        result = run_features(
            [event("i", "2026-11-01")],
            [observation("known", "i"), observation("missing", "i", "Unknown text")],
        )
        self.assertEqual(result["history_quality"]["tag_coverage"], 0.5)
        self.assertFalse(result["history_quality"]["complete"])
        self.assertIsNone(result["theme_temperature_control_prior_inspection_count"])
        self.assertEqual(result["theme_temperature_control_observed_prior_inspection_count"], 1)
        self.assertTrue(result["theme_temperature_control_latest_inspection"])
        self.assertIsNone(result["theme_pest_control_latest_inspection"])

    def test_unknown_later_visit_makes_recency_unknown(self):
        result = run_features(
            [event("old", "2026-09-01"), event("later", "2026-11-01")],
            [observation("v1", "old"), observation("v2", "later", "Unlabeled")],
        )
        self.assertIsNone(result["theme_temperature_control_days_since_last_seen"])

    def test_missing_old_tags_do_not_poison_complete_recent_window(self):
        result = run_features(
            [event("old", "2024-01-01"), event("recent", "2026-11-01")],
            [observation("v1", "old", "Unlabeled"), observation("v2", "recent")],
        )
        self.assertIsNone(result["theme_temperature_control_prior_inspection_count"])
        self.assertEqual(result["theme_temperature_control_inspection_count_90d"], 1)
        self.assertTrue(result["window_quality"]["90"]["complete"])

    def test_no_history_is_distinct_from_missing_details(self):
        empty = run_features([], [])
        self.assertFalse(empty["has_inspection_history"])
        self.assertEqual(empty["theme_temperature_control_prior_inspection_count"], 0)
        self.assertIsNone(empty["theme_temperature_control_latest_inspection"])
        unknown = run_features([event("i", "2026-11-01", complete=False)], [])
        self.assertTrue(unknown["has_inspection_history"])
        self.assertIsNone(unknown["theme_temperature_control_prior_inspection_count"])
        self.assertIsNone(unknown["theme_temperature_control_latest_inspection"])

    def test_wrong_versions_and_fixtures_are_not_silently_used(self):
        events = [event("i", "2026-11-01")]
        rows = [observation("v", "i")]
        wrong = run_features(events, rows, [tag(model="different-model")])
        self.assertEqual(wrong["history_quality"]["tagged_violation_count"], 0)
        blocked = run_features(events, rows, allow=False)
        self.assertIsNone(blocked["theme_temperature_control_prior_inspection_count"])
        self.assertFalse(blocked["uses_fixture_tags"])
        allowed = run_features(events, rows)
        self.assertTrue(allowed["uses_fixture_tags"])

    def test_future_append_and_input_reordering_do_not_change_past(self):
        events = [event("i1", "2026-09-01"), event("i2", "2026-11-01")]
        rows = [observation("v1", "i1"), observation("v2", "i2")]
        before = run_features(events, rows)
        reordered = run_features(list(reversed(events)), list(reversed(rows)))
        after = run_features(events + [event("future", "2027-01-01")],
                             rows + [observation("future-v", "future", "New text")])
        self.assertEqual(before, reordered)
        self.assertEqual(before, after)

    def test_invalid_links_revisions_and_ambiguous_dates_fail(self):
        with self.assertRaises(ValueError):
            normalize_history([], [observation("v", "missing")])
        with self.assertRaises(ValueError):
            normalize_history([event("i", "2026-11-01")], [observation("v", "i", license_number="B")])
        with self.assertRaises(ValueError):
            normalize_history([event("i", "2026-11-01")],
                              [observation("v", "i"), observation("v", "i", "Changed text")])
        with self.assertRaises(ValueError):
            normalize_history([event("a", "2026-11-01"), event("b", "2026-11-01")], [])
        with self.assertRaises(ValueError):
            normalize_history([event("i", "2026-22-01")], [])

    def test_invalid_theme_and_schema_are_rejected(self):
        with self.assertRaises(ValueError):
            run_features([event("i", "2026-11-01")], [observation("v", "i")],
                         [tag(theme="not_a_theme")])
        with self.assertRaises(ValueError):
            build_from_payload({"schema_version": "wrong"})
        result = build_from_payload({
            "schema_version": INPUT_SCHEMA_VERSION, "inspections": [],
            "violations": [], "tags": [], "prediction_rows": [], "tag_version": VERSION,
        })
        self.assertEqual(result["rows"], [])


if __name__ == "__main__":
    unittest.main()
