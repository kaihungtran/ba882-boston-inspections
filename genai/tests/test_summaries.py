"""Synthetic regression tests for evidence contracts and warehouse refresh behavior."""
import unittest
from datetime import date

from generate_summaries import RestaurantSummarizer, validate_generated_summary_result
from llm_client import structured_schema
from prepare_summary_history import evidence_hash, prepare_summary_history
from summary_job import content_hash, refresh


class FixtureClient:
    provider = 'gemini'
    model = 'test'
    live_enabled = True

    def __init__(self):
        self.calls = 0

    def generate_json(self, **kwargs):
        self.calls += 1
        return {'claims': [{'text': 'An inspection is recorded on 2025-01-01.',
                            'evidence': [{'inspection_id': 'i1', 'violation_id': None,
                                          'field': 'inspection_date', 'quote': '2025-01-01'}]}]}


def records():
    inspections = [dict(inspection_id='i1', license_number='l1', inspection_date='2025-01-01',
                        violations_complete=True, result_code='HE_Filed', result_fail=False)]
    return inspections, []


def bundle(cutoff='2025-02-01'):
    i, v = records()
    return prepare_summary_history(i, v, 'l1', 'Synthetic establishment', cutoff)


class SummaryTests(unittest.TestCase):
    def test_original_evidence_hash_and_cutoff(self):
        b = bundle()
        self.assertEqual(b['source_hash'], evidence_hash(b))
        self.assertEqual(len(bundle('2025-01-01')['inspections']), 0)

    def test_stable_refresh_key(self):
        self.assertNotEqual(bundle()['source_hash'], bundle('2025-02-02')['source_hash'])
        self.assertEqual(content_hash(bundle()), content_hash(bundle('2025-02-02')))

    def test_claim_validation(self):
        data = FixtureClient().generate_json()
        result = validate_generated_summary_result(data, bundle())
        self.assertEqual(result['cited_inspection_ids'], ['i1'])
        data['claims'][0]['evidence'][0]['quote'] = '2099-01-01'
        with self.assertRaises(ValueError):
            validate_generated_summary_result(data, bundle())

    def test_unsupported_outcome(self):
        data = FixtureClient().generate_json()
        data['claims'][0]['text'] = 'The restaurant passed inspection on 2025-01-01.'
        with self.assertRaises(ValueError):
            validate_generated_summary_result(data, bundle())

    def test_claim_limit(self):
        data = FixtureClient().generate_json()
        data['claims'] *= 4
        with self.assertRaises(ValueError):
            validate_generated_summary_result(data, bundle())

    def test_no_evidence(self):
        self.assertEqual(RestaurantSummarizer(FixtureClient()).summarize_bundle(bundle('2025-01-01'))['status'], 'no_inspections')

    def test_sdk_schema(self):
        self.assertIn('claims', structured_schema('summary').model_json_schema()['properties'])

    def test_refresh_reuses_unchanged_evidence_and_invalidates_review(self):
        class WarehouseFixture:
            output = 'example.genai'

            def __init__(self):
                self.saved = None
                self.i, self.v = records()

            def history(self, licenses, cutoff):
                return self.i, self.v

            def table_exists(self, name):
                return self.saved is not None

            def rows(self, sql, **kwargs):
                return [self.saved]

            def upsert(self, name, rows, keys):
                self.saved = rows[0]

        w, client = WarehouseFixture(), FixtureClient()
        establishments = [{'license_number': 'l1', 'business_name': 'Synthetic establishment'}]
        first = refresh(w, establishments, date(2025, 2, 1), 5, client)[0]
        self.assertEqual(first['review_status'], 'pending')
        w.saved['review_status'] = 'approved'
        second = refresh(w, establishments, date(2025, 2, 2), 5, client)[0]
        self.assertEqual(second['review_status'], 'approved')
        self.assertEqual(client.calls, 1)
        w.i[0]['result_code'] = 'HE_Fail'
        third = refresh(w, establishments, date(2025, 2, 2), 5, client)[0]
        self.assertEqual(third['review_status'], 'pending')
        self.assertEqual(client.calls, 2)


if __name__ == '__main__':
    unittest.main()
