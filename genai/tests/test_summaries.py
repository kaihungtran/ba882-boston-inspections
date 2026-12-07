"""Synthetic regression tests for evidence contracts and warehouse refresh behavior."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from generate_summaries import RestaurantSummarizer, validate_generated_summary_result
from llm_client import structured_schema
from prepare_summary_history import evidence_hash, prepare_summary_history
from summary_job import content_hash, listed_establishments, read_license_file, refresh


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

    def test_keep_going_stores_the_failure_and_continues(self):
        class TwoRestaurants:
            output = 'example.genai'

            def __init__(self):
                self.saved = {}
                i, _ = records()
                self.i = [i[0], {**i[0], 'inspection_id': 'i2', 'license_number': 'l2'}]

            def history(self, licenses, cutoff):
                return self.i, []

            def table_exists(self, name):
                return False

            def upsert(self, name, rows, keys):
                self.saved[rows[0]['license_number']] = rows[0]['review_status']

        # The fixture answer cites inspection i1, so it fails validation for l2 and passes for l1.
        establishments = [{'license_number': 'l2', 'business_name': 'Second'},
                          {'license_number': 'l1', 'business_name': 'First'}]
        w, client = TwoRestaurants(), FixtureClient()
        with self.assertRaises(ValueError):
            refresh(w, establishments, date(2025, 2, 1), 5, client)
        self.assertEqual(w.saved, {'l2': 'generation_failed'})

        w, client, logged = TwoRestaurants(), FixtureClient(), []
        rows = refresh(w, establishments, date(2025, 2, 1), 5, client, keep_going=True, log=logged.append)
        self.assertEqual([r['review_status'] for r in rows], ['generation_failed', 'pending'])
        self.assertEqual(w.saved, {'l2': 'generation_failed', 'l1': 'pending'})
        self.assertEqual(client.calls, 2)
        self.assertIn('License l2', logged[0])


class LicenseListTests(unittest.TestCase):
    def write(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'licenses.txt'
        path.write_text(text, encoding='utf-8')
        return path

    def test_reads_licenses_in_order_skipping_blanks_and_comments(self):
        path = self.write('# demo list\n 20637 \n\n74834  # second\n571563\n')
        self.assertEqual(read_license_file(path), ['20637', '74834', '571563'])

    def test_refuses_empty_duplicate_or_oversized_lists(self):
        with self.assertRaisesRegex(ValueError, 'No license'):
            read_license_file(self.write('# nothing\n\n'))
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            read_license_file(self.write('1\n2\n1\n'))
        with self.assertRaisesRegex(ValueError, 'at most 2'):
            read_license_file(self.write('1\n2\n3\n'), limit=2)

    def test_listed_establishments_keep_file_order_and_require_every_license(self):
        class Marts:
            marts = 'p.marts'

            def __init__(self, known):
                self.known = known

            def rows(self, sql, licenses):
                assert 'dim_establishment' in sql and 'UNNEST(@licenses)' in sql
                return [{'license_number': n, 'business_name': f'Place {n}'} for n in self.known if n in licenses]

        w = Marts(['1', '2', '3'])
        self.assertEqual([e['license_number'] for e in listed_establishments(w, ['3', '1'])], ['3', '1'])
        with self.assertRaisesRegex(ValueError, 'not found: 9'):
            listed_establishments(w, ['1', '9'])


if __name__ == '__main__':
    unittest.main()
