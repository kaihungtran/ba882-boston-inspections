"""Evidence preparation tests; no model client or external service is used."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from prepare_summary_history import prepare_summary_history


class SummaryHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inspections = [
            {
                "inspection_id": "A-early", "license_number": "A",
                "inspection_date": "2026-01-01", "violations_complete": True,
                "result_code": "HE_Pass", "result_fail": False,
            },
            {
                "inspection_id": "A-recent", "license_number": "A",
                "inspection_date": "2026-03-01", "violations_complete": True,
                "result_code": "HE_Fail", "result_fail": True,
            },
            {
                "inspection_id": "B-recent", "license_number": "B",
                "inspection_date": "2026-03-15", "violations_complete": True,
                "result_code": "HE_Fail", "result_fail": True,
            },
        ]
        self.violations = [
            {
                "violation_id": "v-1", "inspection_id": "A-recent",
                "license_number": "A", "violation_description": "Hot holding",
                "inspector_comments": "Equipment adjusted for this item.",
                "violation_status": "Pass", "violation_level": "***",
                "fda_severity": "P", "violation_code": "3-501.16-P",
                "violation_code_system": "fda", "source_row_id": 101,
            },
            {
                "violation_id": "v-2", "inspection_id": "A-recent",
                "license_number": "A", "violation_description": "Hot holding",
                "inspector_comments": "A separate item still has a finding.",
                "violation_status": "Fail", "violation_level": "***",
                "fda_severity": "P", "violation_code": "3-501.16-P",
                "violation_code_system": "fda", "source_row_id": 102,
            },
            {
                "violation_id": "v-other", "inspection_id": "B-recent",
                "license_number": "B", "violation_description": "Rodent activity",
                "inspector_comments": "Evidence belongs to restaurant B.",
                "violation_status": "Fail",
            },
        ]

    def prepare(self, **overrides):
        args = {
            "inspections": self.inspections, "violations": self.violations,
            "license_number": "A", "restaurant_name": "Restaurant A",
            "as_of": "2026-04-01",
        }
        args.update(overrides)
        return prepare_summary_history(**args)

    def test_only_requested_restaurant_is_included(self) -> None:
        bundle = self.prepare()
        self.assertEqual(
            [event["inspection_id"] for event in bundle["inspections"]],
            ["A-early", "A-recent"],
        )
        self.assertNotIn("Evidence belongs to restaurant B", json.dumps(bundle))

    def test_cutoff_excludes_same_day_and_future_inspections(self) -> None:
        added = [
            {
                "inspection_id": identifier, "license_number": "A",
                "inspection_date": day, "violations_complete": True,
            }
            for identifier, day in [
                ("A-cutoff", "2026-04-01"), ("A-future", "2026-05-01")
            ]
        ]
        bundle = self.prepare(inspections=self.inspections + added)
        self.assertEqual(
            [event["inspection_id"] for event in bundle["inspections"]],
            ["A-early", "A-recent"],
        )
        self.assertEqual(bundle["source_hash"], self.prepare()["source_hash"])

    def test_complete_inspection_with_no_violations_is_retained(self) -> None:
        event = self.prepare()["inspections"][0]
        self.assertEqual(event["inspection_id"], "A-early")
        self.assertEqual(event["violations"], [])
        self.assertIs(event["violations_complete"], True)
        self.assertEqual(event["result_code"], "HE_Pass")
        self.assertIs(event["result_fail"], False)

    def test_incomplete_empty_inspection_stays_incomplete(self) -> None:
        inspections = copy.deepcopy(self.inspections)
        inspections[0]["violations_complete"] = False
        event = self.prepare(inspections=inspections)["inspections"][0]
        self.assertEqual(event["violations"], [])
        self.assertIs(event["violations_complete"], False)

    def test_comments_and_statuses_stay_bound_to_distinct_violation_ids(self) -> None:
        rows = self.prepare()["inspections"][1]["violations"]
        self.assertEqual(len(rows), 2)
        by_id = {row["violation_id"]: row for row in rows}
        self.assertEqual(by_id["v-1"]["violation_status"], "Pass")
        self.assertEqual(
            by_id["v-1"]["inspector_comments"],
            "Equipment adjusted for this item.",
        )
        self.assertEqual(by_id["v-2"]["violation_status"], "Fail")
        self.assertEqual(
            by_id["v-2"]["inspector_comments"],
            "A separate item still has a finding.",
        )
        self.assertEqual(by_id["v-1"]["violation_level"], "***")
        self.assertEqual(by_id["v-1"]["fda_severity"], "P")
        self.assertEqual(by_id["v-1"]["violation_code"], "3-501.16-P")
        self.assertEqual(by_id["v-1"]["source_row_id"], "101")

    def test_reordering_input_does_not_change_bundle_or_hash(self) -> None:
        expected = self.prepare()
        actual = self.prepare(
            inspections=list(reversed(self.inspections)),
            violations=list(reversed(self.violations)),
        )
        self.assertEqual(actual, expected)

    def test_status_change_changes_evidence_hash(self) -> None:
        violations = copy.deepcopy(self.violations)
        violations[0]["violation_status"] = "Fail"
        self.assertNotEqual(
            self.prepare(violations=violations)["source_hash"],
            self.prepare()["source_hash"],
        )

    def test_latest_n_selection_reports_omitted_older_inspections(self) -> None:
        bundle = self.prepare(max_inspections=1)
        self.assertEqual(
            [event["inspection_id"] for event in bundle["inspections"]],
            ["A-recent"],
        )
        self.assertEqual(bundle["selection"]["eligible_inspections"], 2)
        self.assertEqual(bundle["selection"]["older_inspections_omitted"], 1)

    def test_no_history_returns_evidence_state_without_a_summary(self) -> None:
        bundle = self.prepare(license_number="unknown", restaurant_name="New place")
        self.assertEqual(bundle["status"], "no_inspections")
        self.assertEqual(bundle["inspections"], [])
        self.assertNotIn("summary", bundle)

    def test_inputs_are_not_mutated_and_output_is_json_serializable(self) -> None:
        original = copy.deepcopy((self.inspections, self.violations))
        json.dumps(self.prepare(), allow_nan=False)
        self.assertEqual((self.inspections, self.violations), original)

    def test_invalid_max_inspections_is_rejected(self) -> None:
        for invalid in (0, -1, True, 1.5, "5"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                self.prepare(max_inspections=invalid)


if __name__ == "__main__":
    unittest.main()
