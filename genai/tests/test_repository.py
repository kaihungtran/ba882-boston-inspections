"""SQLite adapter tests use temporary source files and scripted result objects."""

import csv
import hashlib
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from generate_summaries import validate_summary_result
from prepare_summary_history import prepare_summary_history
from repository import Repository

VERSION = {"provider": "test", "model": "unittest-only", "prompt_version": "test-tag-v1"}
SOURCE_FIELDS = (
    "licenseno", "resultdttm", "violdesc", "comments", "result",
    "businessname", "address", "city", "licensecat", "violation",
    "viol_level", "violdttm", "viol_status",
)


def source_row(**changes):
    return {
        "licenseno": "A", "resultdttm": "2026-10-01 08:00:00+00",
        "violdesc": "", "comments": "", "result": "HE_Pass",
        "businessname": "Alpha Bistro", "address": "55 COURT ST",
        "city": "BOSTON", "licensecat": "FS", "violation": "",
        "viol_level": "", "violdttm": "", "viol_status": "",
        **changes,
    }


def successful_tag(description="Hot holding", theme="temperature_control"):
    # Only this temporary unittest store accepts these hand-built test-provider rows.
    return {
        **VERSION, "violation_description": description, "theme": theme,
        "reason": "Scripted unit-test output; not an actual model classification.",
        "status": "ok", "cache_hit": False,
    }


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="ba882_repository_test_")
        self.root = Path(self.directory.name)
        self.csv_path = self.root / "source.csv"
        hot = source_row(
            result="HE_VolClos", violdesc="Hot holding", comments="Food held below temperature.",
            violation="3-501.16-P", viol_level="***", viol_status="Fail",
            violdttm="2026-10-01 08:00:00+00",
        )
        rows = [
            hot, deepcopy(hot),
            source_row(
                resultdttm="2026-10-01 16:00:00+00", result="HE_Pass",
                violdesc="Rodent activity", comments="Droppings observed.",
                violation="6-501.111-P", viol_level="**", viol_status="Fail",
                violdttm="2026-10-01 16:00:00+00",
            ),
            source_row(resultdttm="2026-10-10 10:00:00+00"),
            source_row(resultdttm="2026-11-01 10:00:00+00"),
            source_row(
                licenseno="B", businessname="Beta Cafe", address="2 HARBOR AVE",
                resultdttm="2026-10-05 09:00:00+00", licensecat="RF",
            ),
            source_row(licenseno="C", result="HE_OutBus"),
            source_row(resultdttm="not-a-date"),
            source_row(licenseno=""),
        ]
        with self.csv_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=SOURCE_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        self.original_source = self.csv_path.read_bytes()
        self.db_path = self.root / "repository.sqlite3"
        self.repo = Repository(self.db_path)
        self.repo.index_csv(self.csv_path)

    def tearDown(self):
        self.assertEqual(self.csv_path.read_bytes(), self.original_source)
        self.directory.cleanup()

    def summary_fixture(self):
        restaurant, inspections, violations = self.repo.history("A")
        evidence = prepare_summary_history(
            inspections, violations, "A", restaurant["business_name"], "2026-11-14",
        )
        responses = []
        for row in violations:
            responses.append({
                "text": f"The source records {row['violation_description']}.",
                "evidence": [{
                    "inspection_id": row["inspection_id"], "violation_id": row["violation_id"],
                    "field": "violation_description", "quote": row["violation_description"],
                }],
            })
        validated = validate_summary_result({"claims": responses}, evidence)
        result = {
            **validated, "license_number": "A", "restaurant_name": restaurant["business_name"],
            "provider": "test", "model": "unittest-only", "prompt_version": "test-summary-v1",
            "source_hash": evidence["source_hash"], "status": "ok", "review_status": "pending",
        }
        return result, evidence

    def test_indexes_searchable_restaurants_and_complete_daily_ledger(self):
        status = self.repo.status()
        self.assertTrue(status["data_ready"])
        self.assertEqual(status["restaurants"], 2)
        self.assertEqual(status["inspections"], 4)
        self.assertEqual(status["violations"], 2)
        self.assertEqual(status["raw_rows"], 9)
        self.assertEqual(status["source_sha256"], hashlib.sha256(self.original_source).hexdigest())
        self.assertEqual([r["license_number"] for r in self.repo.search("alpha")], ["A"])
        self.assertEqual([r["license_number"] for r in self.repo.search("HARBOR")], ["B"])
        self.assertEqual(self.repo.search("B")[0]["license_number"], "B")
        with self.assertRaises(LookupError):
            self.repo.history("C")

    def test_mixed_daily_outcomes_preserve_deterministic_enforcement_signal(self):
        _, history, violations = self.repo.history("A")
        first = history[0]
        self.assertEqual(first["result_code"], "Mixed")
        self.assertEqual(first["result_codes"], ["HE_Pass", "HE_VolClos"])
        self.assertTrue(first["had_enforcement"])
        self.assertEqual(first["n_critical"], 1)
        self.assertEqual(first["n_violations"], 2)
        self.assertEqual(len(violations), 2)  # Exact duplicate source row is idempotent.
        self.assertTrue(first["is_routine"])
        self.assertFalse(history[1]["is_routine"])
        self.assertTrue(history[2]["is_routine"])

    def test_zero_violation_visits_survive_without_invented_violation_rows(self):
        restaurant, history, violations = self.repo.history("A")
        self.assertEqual(restaurant["inspection_count"], 3)
        self.assertEqual(history[-1]["inspection_date"], "2026-11-01")
        self.assertTrue(all(row["violations_complete"] for row in history))
        self.assertEqual(history[-1]["n_violations"], 0)
        self.assertEqual(history[-1]["n_critical"], 0)
        self.assertFalse(any(v["inspection_id"] == history[-1]["inspection_id"] for v in violations))
        rich = prepare_summary_history(history, violations, "A", "Alpha Bistro", "2026-11-14")
        self.assertEqual(rich["inspections"][-1]["violations"], [])

    def test_reindex_is_idempotent_and_invalid_rebuild_rolls_back(self):
        before = self.repo.history("A")
        self.repo.index_csv(self.csv_path)
        self.assertEqual(self.repo.history("A"), before)
        bad_path = self.root / "invalid.csv"
        bad_path.write_text("unrelated\nvalue\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.repo.index_csv(bad_path)
        self.assertEqual(self.repo.history("A"), before)
        self.assertEqual(self.repo.status()["source_path"], str(self.csv_path.resolve()))

    def test_legacy_plus_00_source_timestamp_is_parsed_as_utc(self):
        legacy_path = self.root / "legacy_timestamp.csv"
        with legacy_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=SOURCE_FIELDS)
            writer.writeheader()
            writer.writerow(source_row(resultdttm="2018-03-20 14:54:25+00"))
        legacy = Repository(self.root / "legacy.sqlite3")
        status = legacy.index_csv(legacy_path)
        self.assertEqual(status["inspections"], 1)
        self.assertEqual(status["source_latest_inspection"], "2018-03-20")
        self.assertEqual(legacy.history("A")[1][0]["inspection_date"], "2018-03-20")

    def test_no_usable_events_cannot_replace_a_ready_snapshot(self):
        before = self.repo.history("A")
        filtered_path = self.root / "all_filtered.csv"
        with filtered_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=SOURCE_FIELDS)
            writer.writeheader()
            writer.writerow(source_row(result="HE_OutBus"))
            writer.writerow(source_row(resultdttm="not-a-date"))
        with self.assertRaises(ValueError):
            self.repo.index_csv(filtered_path)
        self.assertEqual(self.repo.history("A"), before)
        self.assertEqual(self.repo.status()["source_path"], str(self.csv_path.resolve()))

    def test_mock_fixture_and_unsuccessful_tags_cannot_enter_store(self):
        invalid = [
            {"provider": "mock", "status": "ok"},
            {"provider": "offline_fixture", "status": "ok"},
            {"provider": "test", "status": "fixture_only"},
            {"provider": "test", "status": "mock_no_prediction"},
        ]
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.repo.save_tag({**successful_tag(), **changes})
        self.assertEqual(self.repo.tags(VERSION), [])
        self.assertEqual(self.repo.tag_status(VERSION)["tagged_descriptions"], 0)

    def test_successful_tags_are_cached_by_canonical_description_and_version(self):
        self.assertEqual(len(self.repo.descriptions_to_tag(VERSION, 10)), 2)
        self.repo.save_tag(successful_tag())
        self.repo.save_tag(successful_tag(description=" HOT   HOLDING "))
        self.assertEqual(len(self.repo.tags(VERSION)), 1)
        self.assertEqual(self.repo.tag_status(VERSION), {
            "tagged_descriptions": 1, "theme_counts": {"temperature_control": 1},
        })
        self.assertEqual(self.repo.descriptions_to_tag(VERSION, 10), ["Rodent activity"])
        other_version = {**VERSION, "model": "different-model"}
        self.assertEqual(self.repo.tags(other_version), [])
        self.assertEqual(len(self.repo.descriptions_to_tag(other_version, 10)), 2)
        reopened = Repository(self.db_path)
        self.assertEqual(reopened.tags(VERSION), self.repo.tags(VERSION))

    def test_store_revalidates_labels_and_required_tag_version(self):
        for changes in (
            {"theme": "unsupported-theme"}, {"reason": ""},
            {"provider": ""}, {"model": None}, {"prompt_version": ""},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.repo.save_tag({**successful_tag(), **changes})
        self.assertEqual(self.repo.tags(VERSION), [])

    def test_store_revalidates_summary_evidence_and_source_hash(self):
        result, evidence = self.summary_fixture()
        mismatched = {**result, "source_hash": "not-the-bundle-hash"}
        with self.assertRaises(ValueError):
            self.repo.save_summary(mismatched, evidence)
        unsupported = deepcopy(result)
        unsupported["claims"][0]["evidence"][0]["inspection_id"] = "absent-inspection"
        with self.assertRaises(ValueError):
            self.repo.save_summary(unsupported, evidence)
        invented_quote = deepcopy(result)
        invented_quote["claims"][0]["evidence"][0]["quote"] = "No source supports this quote."
        with self.assertRaises(ValueError):
            self.repo.save_summary(invented_quote, evidence)
        self.assertIsNone(self.repo.latest_summary("A", "2026-11-14"))

    def test_summary_claim_reviews_persist_with_audit_history(self):
        result, evidence = self.summary_fixture()
        saved = self.repo.save_summary(result, evidence)
        summary_id = saved["summary_id"]
        self.assertEqual(saved["review_status"], "pending")
        self.assertEqual(saved["evidence_snapshot"], evidence)
        self.assertTrue(all(c["review_status"] == "pending" for c in saved["claims"]))
        first_id, second_id = (row["claim_id"] for row in saved["claims"])
        partial = self.repo.review_claim(first_id, "approved", " Irene ", "Quote checked.")
        self.assertEqual(partial["review_status"], "pending")
        rejected = self.repo.review_claim(second_id, "rejected", "Yanlun", "Wording needs work.")
        self.assertEqual(rejected["review_status"], "rejected")
        approved = self.repo.review_claim(second_id, "approved", "Yanlun", "Rechecked source.")
        self.assertEqual(approved["review_status"], "approved")
        reopened = Repository(self.db_path)
        durable = reopened.summary_by_id(summary_id)
        self.assertEqual(durable["review_status"], "approved")
        self.assertEqual(durable["claims"][0]["reviewer"], "Irene")
        self.assertEqual(durable["claims"][0]["note"], "Quote checked.")
        with reopened.connect() as db:
            audit = db.execute(
                "SELECT decision,reviewer,note FROM claim_reviews ORDER BY review_id",
            ).fetchall()
        self.assertEqual([row["decision"] for row in audit], ["approved", "rejected", "approved"])
        self.assertEqual(reopened.latest_summary("A", "2026-11-14")["summary_id"], summary_id)
        self.assertIsNone(reopened.latest_summary("B", "2026-11-14"))

    def test_resaving_and_reindexing_do_not_reset_reviewed_artifacts(self):
        self.repo.save_tag(successful_tag())
        result, evidence = self.summary_fixture()
        saved = self.repo.save_summary(result, evidence)
        for claim in saved["claims"]:
            saved = self.repo.review_claim(claim["claim_id"], "approved", "Reviewer")
        self.assertEqual(self.repo.save_summary(result, evidence)["review_status"], "approved")
        self.repo.index_csv(self.csv_path)
        self.assertEqual(self.repo.summary_by_id(saved["summary_id"])["review_status"], "approved")
        self.assertEqual(len(self.repo.tags(VERSION)), 1)

    def test_mock_or_fixture_summaries_and_invalid_review_requests_are_rejected(self):
        result, evidence = self.summary_fixture()
        for changes in (
            {"provider": "mock"}, {"provider": "offline_fixture"}, {"status": "fixture_only"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.repo.save_summary({**result, **changes}, evidence)
        self.assertIsNone(self.repo.latest_summary("A", "2026-11-14"))
        saved = self.repo.save_summary(result, evidence)
        claim_id = saved["claims"][0]["claim_id"]
        for decision, reviewer in (("pending", "Reviewer"), ("approved", " ")):
            with self.subTest(decision=decision, reviewer=reviewer), self.assertRaises(ValueError):
                self.repo.review_claim(claim_id, decision, reviewer)
        with self.assertRaises(LookupError):
            self.repo.review_claim("absent", "approved", "Reviewer")
        self.assertEqual(self.repo.summary_by_id(saved["summary_id"])["review_status"], "pending")


if __name__ == "__main__":
    unittest.main()
