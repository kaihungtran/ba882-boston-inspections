"""Offline generation contracts; scripted answers do not assess model accuracy."""

import hashlib
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from generate_summaries import (
    PROMPT_VERSION,
    RestaurantSummarizer,
    validate_generated_summary_result,
    validate_summary_result,
)
from prepare_summary_history import prepare_summary_history
from tag_violations import ViolationTagger, validate_tagging_result


class FakeClient:
    """Return a supplied response without network calls or keyword heuristics."""

    def __init__(self, response, *, provider="gemini", model="test-model"):
        self.provider = provider
        self.model = model
        self.response = response
        self.requests = []

    def generate_json(self, **request):
        self.requests.append(request)
        return deepcopy(self.response)


def bundle(comment="Food held below required temperature."):
    return prepare_summary_history(
        inspections=[
            {"inspection_id": "old", "license_number": "A",
             "inspection_date": "2026-10-01", "result_code": "HE_Pass",
             "violations_complete": True},
            {"inspection_id": "new", "license_number": "A",
             "inspection_date": "2026-11-01", "result_code": "HE_Fail",
             "violations_complete": True},
        ],
        violations=[
            {"violation_id": "pest", "inspection_id": "old", "license_number": "A",
             "violation_description": "Rodent activity", "violation_status": "Fail"},
            {"violation_id": "temp", "inspection_id": "new", "license_number": "A",
             "violation_description": "Hot holding", "inspector_comments": comment,
             "violation_status": "Fail", "violation_level": "***",
             "fda_severity": "P", "violation_code": "3-501.16"},
        ],
        license_number="A", restaurant_name="Example Restaurant", as_of="2026-11-14",
    )


def claims():
    return {"claims": [{
        "text": "The November 1 inspection recorded a hot-holding finding.",
        "evidence": [
            {"inspection_id": "new", "violation_id": None,
             "field": "inspection_date", "quote": "2026-11-01"},
            {"inspection_id": "new", "violation_id": "temp",
             "field": "violation_description", "quote": "Hot holding"},
        ],
    }]}


def rehash(value):
    content = {key: item for key, item in value.items() if key != "source_hash"}
    value["source_hash"] = hashlib.sha256(json.dumps(
        content, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()
    return value


class TaggingTests(unittest.TestCase):
    def test_canonical_descriptions_reuse_validated_labels(self):
        client = FakeClient({"theme": "temperature_control", "reason": "Holding temperature."})
        tagger = ViolationTagger(client)
        rows = tagger.tag_many(["Hot Holding", " Hot   Holding ", "HOT HOLDING"])
        self.assertEqual(len(client.requests), 1)
        self.assertEqual([row["cache_hit"] for row in rows], [False, True, True])
        self.assertTrue(all(row["theme"] == "temperature_control" for row in rows))
        self.assertTrue(all(row["status"] == "ok" for row in rows))
        self.assertEqual(rows[2]["violation_description"], "HOT HOLDING")

    def test_persistent_cache_is_separated_by_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tags.json"
            response = {"theme": "pest_control", "reason": "Pest description."}
            ViolationTagger(FakeClient(response), path).tag_one("Rodent activity")
            reused_client = FakeClient(response)
            reused = ViolationTagger(reused_client, path).tag_one("RODENT ACTIVITY")
            self.assertTrue(reused["cache_hit"])
            self.assertEqual(reused_client.requests, [])
            changed = FakeClient(response, model="new-model")
            self.assertFalse(ViolationTagger(changed, path).tag_one("Rodent activity")["cache_hit"])
            self.assertEqual(len(changed.requests), 1)

    def test_invalid_outputs_are_rejected_and_not_cached(self):
        for response in (
            {"theme": "invented", "reason": "x"},
            {"theme": "pest_control", "reason": " "},
            {"theme": "pest_control", "reason": "x", "extra": True},
            {"theme": ["pest_control"], "reason": "x"},
            None,
        ):
            with self.subTest(response=response):
                tagger = ViolationTagger(FakeClient(response))
                with self.assertRaises(ValueError):
                    tagger.tag_one("Rodent activity")
                self.assertEqual(tagger._cache, {})
                with self.assertRaises(ValueError):
                    validate_tagging_result(response)

    def test_default_mock_has_no_label_and_fixture_is_marked(self):
        tagger = ViolationTagger()
        result = tagger.tag_one("Hot holding")
        self.assertEqual(result["status"], "mock_no_prediction")
        self.assertIsNone(result["theme"])
        self.assertEqual(tagger.api_requests_this_run, 0)
        fixture = ViolationTagger(FakeClient(
            {"theme": "pest_control", "reason": "Scripted test answer."},
            provider="offline_fixture",
        )).tag_one("Rodent activity")
        self.assertEqual(fixture["status"], "fixture_only")


class SummaryGenerationTests(unittest.TestCase):
    def test_generates_traceable_claims_from_rich_bundle_pending_review(self):
        client = FakeClient(claims())
        result = RestaurantSummarizer(client).summarize_bundle(bundle())
        self.assertEqual(result["summary"], claims()["claims"][0]["text"])
        self.assertEqual(result["cited_inspection_ids"], ["new"])
        self.assertEqual(result["claims"], claims()["claims"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["review_status"], "pending")
        self.assertIn("Food held below required temperature.", client.requests[0]["user_prompt"])
        self.assertIn('"violation_id": "temp"', client.requests[0]["user_prompt"])

    def test_missing_or_unsupported_claim_evidence_is_rejected(self):
        invalid_responses = [
            {}, {"claims": []}, {"claims": [], "summary": "untrusted"},
            {"claims": [{"text": "Claim", "evidence": []}]},
            {"claims": [{"text": " ", "evidence": claims()["claims"][0]["evidence"]}]},
        ]
        for response in invalid_responses:
            with self.subTest(response=response), self.assertRaises(ValueError):
                validate_summary_result(response, bundle())

    def test_rejects_unknown_inspection_violation_and_cross_inspection_link(self):
        for changes in (
            {"inspection_id": "unknown"},
            {"violation_id": "unknown"},
            {"inspection_id": "old"},
            {"violation_id": None},
        ):
            response = claims()
            response["claims"][0]["evidence"] = [
                {**response["claims"][0]["evidence"][1], **changes},
            ]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_summary_result(response, bundle())

    def test_quote_must_come_from_the_named_allowed_field(self):
        for changes in (
            {"quote": "Sanitizing solution was available"},
            {"field": "violation_status", "quote": "Hot holding"},
            {"field": "inspector_comments", "quote": "food held"},
            {"field": "business_name", "quote": "Example Restaurant"},
            {"field": "source_row_id", "quote": "temp"},
            {"quote": ""},
        ):
            response = claims()
            response["claims"][0]["evidence"] = [
                {**response["claims"][0]["evidence"][1], **changes},
            ]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_summary_result(response, bundle())

    def test_inspection_fields_cannot_be_attached_to_a_violation_id(self):
        response = claims()
        response["claims"][0]["evidence"][0]["violation_id"] = "temp"
        with self.assertRaises(ValueError):
            validate_summary_result(response, bundle())

    def test_valid_comment_and_status_references_preserve_original_quotes(self):
        response = {"claims": [{"text": "The record contains a temperature comment.",
                               "evidence": [{
                                   "inspection_id": "new", "violation_id": "temp",
                                   "field": "inspector_comments",
                                   "quote": "Food held below required temperature.",
                               }, {
                                   "inspection_id": "new", "violation_id": "temp",
                                   "field": "violation_status", "quote": "Fail",
                               }]}]}
        result = validate_summary_result(response, bundle())
        self.assertEqual(result["claims"], response["claims"])

    def test_changed_evidence_requires_a_new_generation(self):
        client = FakeClient(claims())
        summarizer = RestaurantSummarizer(client)
        first = summarizer.summarize_bundle(bundle())
        same = summarizer.summarize_bundle(bundle())
        changed = summarizer.summarize_bundle(bundle(comment="A revised source comment."))
        self.assertTrue(same["cache_hit"])
        self.assertFalse(changed["cache_hit"])
        self.assertNotEqual(first["source_hash"], changed["source_hash"])
        self.assertEqual(len(client.requests), 2)

    def test_persisted_cache_is_revalidated_and_always_pending_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summaries.json"
            RestaurantSummarizer(FakeClient(claims()), path).summarize_bundle(bundle())
            reuse_client = FakeClient(claims())
            reused = RestaurantSummarizer(reuse_client, path).summarize_bundle(bundle())
            self.assertTrue(reused["cache_hit"])
            self.assertEqual(reused["review_status"], "pending")
            self.assertEqual(reuse_client.requests, [])
            saved = json.loads(path.read_text(encoding="utf-8"))
            next(iter(saved.values()))["claims"][0]["evidence"][0]["inspection_id"] = "absent"
            path.write_text(json.dumps(saved), encoding="utf-8")
            replacement = FakeClient(claims())
            rebuilt = RestaurantSummarizer(replacement, path).summarize_bundle(bundle())
            self.assertFalse(rebuilt["cache_hit"])
            self.assertEqual(len(replacement.requests), 1)

    def test_tampered_bundle_hash_and_source_links_are_rejected(self):
        changed = bundle()
        changed["inspections"][1]["violations"][0]["inspector_comments"] = "Changed after hashing."
        with self.assertRaises(ValueError):
            RestaurantSummarizer(FakeClient(claims())).summarize_bundle(changed)
        broken = bundle()
        broken["inspections"][1]["violations"][0]["inspection_id"] = "old"
        with self.assertRaises(ValueError):
            RestaurantSummarizer(FakeClient(claims())).summarize_bundle(rehash(broken))

    def test_mock_and_empty_history_generate_no_claims(self):
        mock = RestaurantSummarizer()
        result = mock.summarize_bundle(bundle())
        self.assertIsNone(result["summary"])
        self.assertEqual(result["claims"], [])
        self.assertEqual(result["status"], "mock_no_summary")
        self.assertEqual(mock.api_requests_this_run, 0)
        client = FakeClient(claims())
        no_data = prepare_summary_history([], [], "A", "Example Restaurant", "2026-11-14")
        result = RestaurantSummarizer(client).summarize_bundle(no_data)
        self.assertIsNone(result["summary"])
        self.assertEqual(result["claims"], [])
        self.assertEqual(result["status"], "no_inspections")
        self.assertEqual(client.requests, [])

    def test_generated_or_cached_response_does_not_claim_semantic_approval(self):
        # A matching quotation is not proof that arbitrary prose follows from it.
        response = claims()
        response["claims"][0]["text"] = "Unsupported semantic claim for review."
        generator = RestaurantSummarizer(FakeClient(response))
        result = generator.summarize_bundle(bundle())
        self.assertEqual(result["review_status"], "pending")
        self.assertEqual(generator.summarize_bundle(bundle())["review_status"], "pending")

    def test_new_drafts_reject_outcome_claims_supported_only_by_dates(self):
        legacy = {"claims": [{
            "text": ("The restaurant failed inspections on October 1 and November 1, "
                     "while passing another inspection."),
            "evidence": [
                {"inspection_id": identifier, "violation_id": None,
                 "field": "inspection_date", "quote": day}
                for identifier, day in (("old", "2026-10-01"), ("new", "2026-11-01"))
            ],
        }]}
        # Old draft structure remains readable; creating a new draft is stricter.
        self.assertEqual(validate_summary_result(legacy, bundle())["claims"], legacy["claims"])
        generator = RestaurantSummarizer(FakeClient(legacy))
        with self.assertRaisesRegex(ValueError, "date-only|Dates alone"):
            generator.summarize_bundle(bundle())
        self.assertEqual(generator._cache, {})
        self.assertEqual(PROMPT_VERSION, "restaurant_summary_claims_v3")

    def test_findings_cannot_borrow_dates_from_another_inspection(self):
        response = claims()
        response["claims"][0]["text"] = (
            "Hot holding was documented on 2026-11-01 and 2026-10-01."
        )
        response["claims"][0]["evidence"].append({
            "inspection_id": "old", "violation_id": None,
            "field": "inspection_date", "quote": "2026-10-01",
        })
        with self.assertRaisesRegex(ValueError, "Each inspection"):
            validate_generated_summary_result(response, bundle())

    def test_valid_comments_do_not_support_failed_inspection_qualifier(self):
        response = {"claims": [{
            "text": "Inspectors noted hot holding during failed inspections.",
            "evidence": [{
                "inspection_id": "new", "violation_id": "temp",
                "field": "inspector_comments", "quote": "Food held below required temperature.",
            }],
        }]}
        with self.assertRaisesRegex(ValueError, "result_code"):
            RestaurantSummarizer(FakeClient(response)).summarize_bundle(bundle())

    def test_result_codes_are_literal_and_filed_cannot_become_failed(self):
        evidence = bundle()
        evidence["inspections"][1]["result_code"] = "HE_Filed"
        rehash(evidence)
        reference = {
            "inspection_id": "new", "violation_id": None,
            "field": "result_code", "quote": "HE_Filed",
        }
        response = {"claims": [{
            "text": "On 2026-11-01, the recorded inspection result is HE_Filed.",
            "evidence": [reference],
        }]}
        self.assertEqual(
            validate_generated_summary_result(response, evidence)["claims"], response["claims"],
        )
        for text in (
            "The inspection failed on 2026-11-01 with code HE_Filed.",
            "The recorded inspection result is HE_Fail on 2026-11-01.",
            "The restaurant passed on 2026-11-01; the source code is HE_Filed.",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_generated_summary_result(
                    {"claims": [{"text": text, "evidence": [reference]}]}, evidence,
                )

    def test_date_only_and_complete_empty_record_claims_are_supported(self):
        reference = {
            "inspection_id": "new", "violation_id": None,
            "field": "inspection_date", "quote": "2026-11-01",
        }
        calendar = {"claims": [{
            "text": "An inspection is recorded on 2026-11-01.", "evidence": [reference],
        }]}
        self.assertEqual(
            validate_generated_summary_result(calendar, bundle())["claims"], calendar["claims"],
        )
        empty = prepare_summary_history([{
            "inspection_id": "new", "license_number": "A",
            "inspection_date": "2026-11-01", "violations_complete": True,
        }], [], "A", "Example Restaurant", "2026-11-14")
        zero = {"claims": [{
            "text": "The complete loaded record for 2026-11-01 contains no violation rows.",
            "evidence": [reference],
        }]}
        self.assertEqual(validate_generated_summary_result(zero, empty)["claims"], zero["claims"])
        with self.assertRaisesRegex(ValueError, "complete empty"):
            validate_generated_summary_result(zero, bundle())
        empty["inspections"][0]["violations_complete"] = False
        rehash(empty)
        with self.assertRaisesRegex(ValueError, "complete empty"):
            validate_generated_summary_result(zero, empty)

    def test_regular_findings_and_verbatim_source_dates_are_not_rejected(self):
        evidence = bundle(comment="A valve failed during service on 2026-10-31.")
        response = {"claims": [{
            "text": ('The 2026-11-01 record says: '
                     '“A valve failed during service on 2026-10-31.”'),
            "evidence": [{
                "inspection_id": "new", "violation_id": "temp",
                "field": "inspector_comments", "quote": "A valve failed during service on 2026-10-31.",
            }],
        }, {
            "text": "Hot holding was documented on 2026-11-01.",
            "evidence": [claims()["claims"][0]["evidence"][1]],
        }]}
        self.assertEqual(
            validate_generated_summary_result(response, evidence)["claims"], response["claims"],
        )

    def test_an_uncited_date_cannot_be_added_to_supported_finding(self):
        response = claims()
        response["claims"][0]["text"] = "Hot holding was documented on 2026-11-01 and 2026-10-01."
        with self.assertRaisesRegex(ValueError, "date in the claim"):
            validate_generated_summary_result(response, bundle())

    def test_new_prompt_cache_uses_the_same_evidence_support_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "summaries.json"
            RestaurantSummarizer(FakeClient(claims()), path).summarize_bundle(bundle())
            saved = json.loads(path.read_text(encoding="utf-8"))
            next(iter(saved.values()))["claims"] = [{
                "text": "The restaurant failed its inspection.",
                "evidence": [claims()["claims"][0]["evidence"][0]],
            }]
            path.write_text(json.dumps(saved), encoding="utf-8")
            client = FakeClient(claims())
            result = RestaurantSummarizer(client, path).summarize_bundle(bundle())
            self.assertFalse(result["cache_hit"])
            self.assertEqual(len(client.requests), 1)
            self.assertEqual(result["claims"], claims()["claims"])


if __name__ == "__main__":
    unittest.main()
