"""Tests for the scheduled GenAI refresh steps (no network, BigQuery or model)."""
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import summary_job
import tagging_job
from tag_violations import PROMPT_VERSION
from weekly_refresh import check_outputs

VERSION = {"provider": "gemini", "model": "test-model", "prompt_version": PROMPT_VERSION}


class Client:
    provider = "gemini"
    model = "test-model"

    def __init__(self, live=True):
        self.live_enabled = live
        self.calls = 0

    def generate_json(self, *args, **kwargs):
        self.calls += 1
        return {"theme": "pest_control", "reason": "Synthetic test response"}


def tag(description, theme="other"):
    return {**VERSION, "prompt_sha256": tagging_job.PROMPT_HASH,
            "description_key": " ".join(description.split()).casefold(),
            "violation_description": description, "theme": theme, "reason": "Stored reason",
            "generated_at": "2026-12-07T00:00:00+00:00"}


class FakeWarehouse:
    marts = "p.marts"
    output = "p.genai"

    def __init__(self, descriptions, tags=(), tables=(), features=None, statuses=None, summarized=()):
        self.descriptions = [{"violation_description": d, "n": n} for d, n in descriptions]
        self.tags = list(tags)
        self.tables = set(tables) | ({"violation_theme_tags"} if tags else set())
        self.features = features or {"routine_inspections": 0, "missing_features": 0}
        self.statuses = statuses or {}
        self.summarized = list(summarized)
        self.upserts = []
        self.params = {}

    def table_exists(self, name):
        return name in self.tables

    def rows(self, sql, **params):
        if "historical_theme_features" in sql:
            self.params["features"] = params
            return [self.features]
        if "dim_establishment" in sql:
            after, n = params["after"], params["n"]
            return [e for e in self.summarized if e["license_number"] > after][:n]
        if "restaurant_summaries" in sql:
            return [{"review_status": k, "n": v} for k, v in sorted(self.statuses.items())]
        if "violation_theme_tags" in sql:
            keys = ("provider", "model", "prompt_version", "prompt_sha256")
            return [t for t in self.tags if all(t[k] == params[k] for k in keys)]
        if "fct_violations" in sql:
            return self.descriptions
        raise AssertionError(f"unexpected query: {sql}")

    def upsert(self, table, rows, keys, **kwargs):
        self.upserts.append((table, rows, kwargs))
        if table == "violation_theme_tags":
            self.tags.extend(rows)
            self.tables.add(table)


class TagPendingTests(unittest.TestCase):
    def test_tags_only_new_descriptions_and_never_overwrites(self):
        w = FakeWarehouse([("Rodent Droppings", 5), ("New  Title", 1)], tags=[tag("Rodent droppings")])
        client = Client()
        result = tagging_job.tag_pending(w, client, limit=10)
        self.assertEqual(result, {"descriptions": 2, "tagged_before": 1, "tagged_now": 1, "pending": 0})
        self.assertEqual(client.calls, 1)
        table, rows, kwargs = w.upserts[0]
        self.assertEqual((table, rows[0]["description_key"], kwargs), ("violation_theme_tags", "new title",
                                                                       {"update": False}))

    def test_nothing_new_needs_no_live_model(self):
        w = FakeWarehouse([("Rodent Droppings", 5)], tags=[tag("Rodent Droppings")])
        result = tagging_job.tag_pending(w, Client(live=False), limit=10)
        self.assertEqual(result["pending"], 0)
        self.assertEqual(w.upserts, [])

    def test_new_descriptions_need_authorization(self):
        w = FakeWarehouse([("New Title", 1)])
        with self.assertRaisesRegex(RuntimeError, "authorization"):
            tagging_job.tag_pending(w, Client(live=False), limit=10)
        self.assertEqual(tagging_job.tag_pending(w, Client(live=False), limit=0)["pending"], 1)


class BuildFeaturesTests(unittest.TestCase):
    def test_pages_through_all_establishments(self):
        w = FakeWarehouse([], tags=[tag("Rodent Droppings")])
        licenses = [{"license_number": f"{i:03d}"} for i in range(5)]
        w.establishments = lambda limit, after, license_number: [e for e in licenses if e["license_number"] > after][:limit]
        with mock.patch.object(tagging_job, "write_features", side_effect=lambda w, e, *a: len(e)) as write:
            count = tagging_job.build_features(w, Client(), date(2026, 12, 7), limit=2, log=lambda *_: None)
        self.assertEqual(count, 5)
        self.assertEqual(write.call_count, 3)

    def test_requires_tags(self):
        with self.assertRaisesRegex(ValueError, "Tag cache is empty"):
            tagging_job.build_features(FakeWarehouse([]), Client(), date(2026, 12, 7))


class RefreshExistingTests(unittest.TestCase):
    def test_rechecks_only_summarized_restaurants(self):
        summarized = [{"license_number": f"L{i}", "business_name": f"Place {i}"} for i in range(3)]
        w = FakeWarehouse([], tables={"restaurant_summaries"}, summarized=summarized)
        batches = []

        def fake_refresh(w, establishments, cutoff, n, client):
            batches.append([e["license_number"] for e in establishments])
            return [{"review_status": "approved" if e["license_number"] != "L2" else "pending"} for e in establishments]

        with mock.patch.object(summary_job, "refresh", side_effect=fake_refresh):
            counts = summary_job.refresh_existing(w, Client(), date(2026, 12, 7), limit=2, log=lambda *_: None)
        self.assertEqual(batches, [["L0", "L1"], ["L2"]])
        self.assertEqual(counts, {"approved": 2, "pending": 1})

    def test_no_summary_table_means_nothing_to_refresh(self):
        with mock.patch.object(summary_job, "refresh") as refresh:
            self.assertEqual(summary_job.refresh_existing(FakeWarehouse([]), Client(), date(2026, 12, 7)), {})
        refresh.assert_not_called()


class CheckOutputsTests(unittest.TestCase):
    def test_complete_refresh_has_no_problems(self):
        w = FakeWarehouse([("Rodent Droppings", 5)], tags=[tag("Rodent Droppings")],
                          tables={"historical_theme_features", "restaurant_summaries"},
                          features={"routine_inspections": 10, "missing_features": 0},
                          statuses={"approved": 3, "pending": 1})
        report = check_outputs(w, Client(live=False), date(2026, 12, 7))
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["summaries_by_status"], {"approved": 3, "pending": 1})
        self.assertEqual(w.params["features"]["as_of"], date(2026, 12, 7))

    def test_reports_missing_tags_and_features(self):
        w = FakeWarehouse([("Rodent Droppings", 5), ("New Title", 1)], tags=[tag("Rodent Droppings")],
                          tables={"historical_theme_features"},
                          features={"routine_inspections": 10, "missing_features": 4})
        problems = check_outputs(w, Client(live=False), date(2026, 12, 7))["problems"]
        self.assertEqual(len(problems), 2)
        self.assertIn("1 of 2 descriptions have no tag", problems[0])
        self.assertIn("4 routine inspections", problems[1])


if __name__ == "__main__":
    unittest.main()
