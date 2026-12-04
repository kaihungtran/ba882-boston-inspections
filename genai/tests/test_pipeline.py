"""Local workflow integration using a tiny synthetic CSV and scripted clients.

No test contacts a provider or opens the real project.sqlite. Scripted outputs
test plumbing, persistence and review controls; they do not measure model quality.
"""

from __future__ import annotations

import copy
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_client import LLMClient, ProviderUnavailable
from pipeline import Workflow
from repository import Repository


class FakeClient:
    """Explicit fixture responses; provider=test is only used in temporary DBs."""

    live_enabled = True

    def __init__(self, provider="test", model="test"):
        self.provider, self.model = provider, model
        self.tag_requests = []
        self.summary_requests = []

    def public_status(self):
        return {
            "provider": self.provider, "model": self.model,
            "live_enabled": self.live_enabled, "key_configured": False,
        }

    def generate_json(self, system_prompt, user_prompt, max_output_tokens=1024):
        payload = json.loads(user_prompt.split("\n", 1)[1])
        if "violation_description" in payload:
            self.tag_requests.append(copy.deepcopy(payload))
            labels = {
                "Hot holding": "temperature_control",
                "Rodent activity": "pest_control",
                "Handwashing": "personal_hygiene",
                "Dirty utensils": "cleanliness",
            }
            return {
                "theme": labels[payload["violation_description"]],
                "reason": "Scripted unit-test answer, not a model prediction.",
            }
        self.summary_requests.append(copy.deepcopy(payload))
        claims = []
        for inspection in payload["inspections"]:
            for violation in inspection["violations"][:1]:
                description = violation["violation_description"]
                claims.append({
                    "text": f"The {inspection['inspection_date']} record lists {description}.",
                    "evidence": [
                        {
                            "inspection_id": inspection["inspection_id"],
                            "violation_id": None, "field": "inspection_date",
                            "quote": inspection["inspection_date"],
                        },
                        {
                            "inspection_id": inspection["inspection_id"],
                            "violation_id": violation["violation_id"],
                            "field": "violation_description", "quote": description,
                        },
                    ],
                })
        return {"claims": claims[-2:]}


class PipelineTests(unittest.TestCase):
    CUTOFF = "2026-04-01"
    COLUMNS = (
        "licenseno", "businessname", "address", "city", "licensecat", "result",
        "resultdttm", "violdesc", "comments", "violation", "viol_level",
        "viol_status", "violdttm",
    )

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="ba882_pipeline_test_")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = self.directory / "synthetic_inspections.csv"
        self.database = self.directory / "test_only.sqlite"
        # Make any accidental provider access fail the test immediately.
        network_guard = patch("llm_client.urlopen", side_effect=AssertionError("No network in tests"))
        self.urlopen = network_guard.start()
        self.addCleanup(network_guard.stop)
        self.rows = [
            self.row("A", "2026-01-01", "Hot holding", "***", "HE_Fail"),
            self.row("A", "2026-02-15", "", "", "HE_Pass"),
            self.row("A", "2026-03-01", "Rodent activity", "***", "HE_Fail"),
            self.row("A", self.CUTOFF, "Handwashing", "**", "HE_Fail"),
            self.row("A", "2026-05-01", "Dirty utensils", "*", "HE_Pass"),
            self.row("B", "2026-02-01", "Rodent activity", "***", "HE_Fail"),
        ]
        self.write_csv()
        self.repo = Repository(self.database)
        self.repo.index_csv(self.source)
        self.client = FakeClient()
        self.workflow = Workflow(self.repo, self.source, self.client)

    @staticmethod
    def row(license_number, day, description, level, result):
        return {
            "licenseno": license_number, "businessname": f"Synthetic restaurant {license_number}",
            "address": f"{license_number} Test Street", "city": "BOSTON", "licensecat": "FS",
            "result": result, "resultdttm": f"{day} 12:00:00+00:00",
            "violdesc": description, "comments": f"Comment for {description}." if description else "",
            "violation": "3-501.16-P" if description else "", "viol_level": level,
            "viol_status": "Fail" if description else "", "violdttm": f"{day} 12:00:00+00:00",
        }

    def write_csv(self):
        with self.source.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.COLUMNS)
            writer.writeheader()
            writer.writerows(self.rows)

    def table_count(self, table):
        self.assertIn(table, ("tags", "summaries", "claims", "claim_reviews"))
        with self.repo.connect() as db:
            return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def tearDown(self):
        self.urlopen.assert_not_called()

    def test_unconfigured_mock_blocks_tag_and_summary_without_writes(self):
        workflow = Workflow(
            self.repo, self.source, LLMClient(provider="mock", model="no-model"),
        )
        self.assertFalse(workflow.status()["live_enabled"])
        with self.assertRaisesRegex(RuntimeError, "Configure a real LLM"):
            workflow.tag()
        with self.assertRaisesRegex(RuntimeError, "Configure a real LLM"):
            workflow.generate_summary("A", self.CUTOFF)
        self.assertEqual(self.table_count("tags"), 0)
        self.assertEqual(self.table_count("summaries"), 0)

    def test_detail_excludes_other_restaurant_same_day_and_future_events(self):
        detail = self.workflow.detail("A", self.CUTOFF)
        self.assertEqual(
            [event["inspection_date"] for event in detail["inspections"]],
            ["2026-03-01", "2026-02-15", "2026-01-01"],
        )
        self.assertTrue(all(event["license_number"] == "A" for event in detail["inspections"]))
        self.assertEqual(detail["features"]["history_quality"]["inspection_count"], 3)
        self.assertIsNone(detail["summary"])

    def test_tags_persist_and_drive_only_prior_inspection_theme_features(self):
        result = self.workflow.tag(limit=100)
        self.assertEqual(result["succeeded"], 4)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(len(self.client.tag_requests), 4)
        self.assertEqual(self.table_count("tags"), 4)
        features = self.workflow.detail("A", self.CUTOFF)["features"]
        self.assertEqual(features["history_quality"]["tagged_violation_count"], 2)
        self.assertTrue(features["history_quality"]["complete"])
        self.assertEqual(features["theme_temperature_control_inspection_count_90d"], 1)
        self.assertEqual(features["theme_pest_control_inspection_count_90d"], 1)
        self.assertEqual(features["theme_personal_hygiene_inspection_count_90d"], 0)
        self.assertEqual(features["theme_cleanliness_inspection_count_90d"], 0)
        self.assertTrue(features["theme_pest_control_latest_inspection"])
        self.assertFalse(features["uses_fixture_tags"])
        self.assertEqual(self.workflow.tag(limit=100)["processed"], 0)
        self.assertEqual(len(self.client.tag_requests), 4)

    def test_tag_all_resumes_after_quota_error_and_skips_saved_descriptions(self):
        self.workflow.tag(limit=1)
        generate = self.client.generate_json

        def limited_provider(*args, **kwargs):
            if len(self.client.tag_requests) == 2:
                raise ProviderUnavailable("LLM provider HTTP error 429")
            return generate(*args, **kwargs)

        with patch.object(self.client, "generate_json", side_effect=limited_provider) as calls:
            with self.assertRaisesRegex(RuntimeError, "429.*Saved 1 of 3"):
                self.workflow.tag("all")
            self.assertEqual(calls.call_count, 2)

        resumed = Workflow(Repository(self.database), self.source, self.client)
        self.assertEqual(resumed.tag("all")["succeeded"], 2)
        self.assertEqual(resumed.tag("all")["processed"], 0)
        self.assertEqual(len(self.client.tag_requests), 4)
        self.assertEqual(resumed.status()["workflow"]["tagging"], "complete")

    def test_tag_all_keeps_valid_outputs_if_one_description_fails_validation(self):
        generate = self.client.generate_json

        def invalid_handwashing(*args, **kwargs):
            response = generate(*args, **kwargs)
            if self.client.tag_requests[-1]["violation_description"] == "Handwashing":
                response["theme"] = "invalid"
            return response

        with patch.object(self.client, "generate_json", side_effect=invalid_handwashing):
            with self.assertRaisesRegex(RuntimeError, "Saved 3 of 4"):
                self.workflow.tag("all")
        self.assertEqual(self.workflow.tag("all")["succeeded"], 1)
        self.assertEqual(self.client.tag_requests[-1]["violation_description"], "Handwashing")

    def test_summary_claims_review_and_evidence_survive_repository_reopen(self):
        generated = self.workflow.generate_summary("A", self.CUTOFF)
        self.assertEqual(generated["review_status"], "pending")
        self.assertEqual(len(generated["claims"]), 2)
        evidence = self.client.summary_requests[0]
        self.assertEqual(evidence["license_number"], "A")
        self.assertTrue(all(event["inspection_date"] < self.CUTOFF for event in evidence["inspections"]))
        first = self.workflow.review(generated["claims"][0]["claim_id"], "approved", "Reviewer One")
        self.assertEqual(first["review_status"], "pending")
        final = self.workflow.review(generated["claims"][1]["claim_id"], "approved", "Reviewer Two")
        self.assertEqual(final["review_status"], "approved")
        reopened = Repository(self.database).summary_by_id(generated["summary_id"])
        self.assertEqual(reopened["review_status"], "approved")
        self.assertEqual(reopened["evidence_snapshot"]["source_hash"], generated["source_hash"])
        self.assertTrue(all(claim["review_status"] == "approved" for claim in reopened["claims"]))
        self.assertEqual(self.table_count("claim_reviews"), 2)

    def test_same_source_summary_reuses_saved_generation(self):
        first = self.workflow.generate_summary("A", self.CUTOFF)
        second = self.workflow.generate_summary("A", self.CUTOFF)
        self.assertEqual(first["summary_id"], second["summary_id"])
        self.assertEqual(len(self.client.summary_requests), 1)
        self.assertEqual(self.table_count("summaries"), 1)
        self.assertEqual(self.table_count("claims"), 2)

    def test_rejected_summary_regenerates_without_resetting_existing_reviews(self):
        original = self.workflow.generate_summary("A", self.CUTOFF)
        claim_id = original["claims"][0]["claim_id"]
        self.workflow.review(claim_id, "rejected", "Reviewer", "Revise this claim.")

        # Calling the normal generation path invokes the model again. Identical
        # content retains its existing identity and rejection rather than erasing it.
        identical = self.workflow.generate_summary("A", self.CUTOFF)
        self.assertEqual(len(self.client.summary_requests), 2)
        self.assertEqual(identical["summary_id"], original["summary_id"])
        self.assertEqual(identical["review_status"], "rejected")
        self.assertEqual(identical["claims"][0]["reviewer"], "Reviewer")
        self.assertEqual(self.table_count("claim_reviews"), 1)

        generate = self.client.generate_json

        def revised_response(*args, **kwargs):
            response = generate(*args, **kwargs)
            response["claims"][0]["text"] = "Revised draft: " + response["claims"][0]["text"]
            return response

        with patch.object(self.client, "generate_json", side_effect=revised_response):
            revised = self.workflow.generate_summary("A", self.CUTOFF)
        self.assertEqual(len(self.client.summary_requests), 3)
        self.assertNotEqual(revised["summary_id"], original["summary_id"])
        self.assertEqual(revised["review_status"], "pending")
        self.assertTrue(all(claim["review_status"] == "pending" for claim in revised["claims"]))
        retained = self.repo.summary_by_id(original["summary_id"])
        self.assertEqual(retained["review_status"], "rejected")
        self.assertEqual(retained["claims"][0]["note"], "Revise this claim.")
        self.assertEqual(self.table_count("claim_reviews"), 1)
        self.assertEqual(self.workflow.generate_summary("A", self.CUTOFF)["summary_id"], revised["summary_id"])
        self.assertEqual(len(self.client.summary_requests), 3)

    def test_source_change_marks_saved_summary_stale_and_blocks_old_review(self):
        original = self.workflow.generate_summary("A", self.CUTOFF)
        old_claim_id = original["claims"][0]["claim_id"]
        self.workflow.review(old_claim_id, "approved", "Reviewer")
        self.rows[0]["comments"] = "A revised source comment; no remediation conclusion."
        self.write_csv()
        self.repo.index_csv(self.source)
        detail = self.workflow.detail("A", self.CUTOFF)
        self.assertTrue(detail["summary"]["is_stale"])
        self.assertNotEqual(detail["current_source_hash"], original["source_hash"])
        with self.assertRaisesRegex(ValueError, "Source evidence changed"):
            self.workflow.review(old_claim_id, "approved", "Another Reviewer")
        self.assertEqual(self.table_count("claim_reviews"), 1)
        refreshed = self.workflow.generate_summary("A", self.CUTOFF)
        self.assertNotEqual(refreshed["summary_id"], original["summary_id"])
        self.assertEqual(refreshed["review_status"], "pending")
        self.assertFalse(self.workflow.detail("A", self.CUTOFF)["summary"]["is_stale"])
        self.assertEqual(len(self.client.summary_requests), 2)
        self.assertEqual(self.table_count("summaries"), 2)

    def test_offline_fixture_outputs_cannot_enter_live_tag_or_summary_tables(self):
        workflow = Workflow(self.repo, self.source, FakeClient(provider="offline_fixture"))
        with self.assertRaisesRegex(RuntimeError, "No tags were saved"):
            workflow.tag(limit=100)
        with self.assertRaisesRegex(ValueError, "actual generated draft"):
            workflow.generate_summary("A", self.CUTOFF)
        self.assertEqual(self.table_count("tags"), 0)
        self.assertEqual(self.table_count("summaries"), 0)
        self.assertEqual(self.table_count("claims"), 0)


if __name__ == "__main__":
    unittest.main()
