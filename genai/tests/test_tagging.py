"""Synthetic regression tests for original tagging and historical feature semantics."""
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from build_theme_features import MODEL_FEATURE_COLUMNS, build_theme_features
from contracts import normalize_history
from llm_client import VertexLLMClient, configured_client, structured_schema
from tag_violations import PROMPT_VERSION, ViolationTagger, validate_tagging_result
from tagging_job import distinct_descriptions, write_features
from warehouse import reconcile

VERSION = {'provider': 'gemini', 'model': 'test', 'prompt_version': PROMPT_VERSION}


class FixtureClient:
    provider = 'offline_fixture'
    model = 'test'

    def generate_json(self, **kwargs):
        return {'theme': 'pest_control', 'reason': 'Synthetic test response'}


def records():
    inspections = [dict(inspection_id='i1', license_number='l1', inspection_date='2025-01-01', violations_complete=True),
                   dict(inspection_id='i2', license_number='l1', inspection_date='2025-02-01', violations_complete=True)]
    violations = [dict(violation_id=f'v{i}', inspection_id='i1', license_number='l1', violation_description='Fixture text') for i in (1, 2)]
    tags = [dict(**VERSION, violation_description='Fixture text', theme='pest_control', status='ok')]
    predictions = [dict(prediction_id='i2', license_number='l1', feature_as_of='2025-02-01')]
    return inspections, violations, tags, predictions


class TaggingTests(unittest.TestCase):
    def test_invalid_theme(self):
        with self.assertRaises(ValueError):
            validate_tagging_result({'theme': 'unknown', 'reason': 'text'})

    def test_mock_is_not_prediction(self):
        self.assertIsNone(ViolationTagger().tag_one('Fixture text')['theme'])

    def test_original_cache(self):
        tagger = ViolationTagger(FixtureClient())
        first = tagger.tag_one('Fixture text')
        second = tagger.tag_one('  fixture   TEXT ')
        self.assertEqual(first['status'], 'fixture_only')
        self.assertTrue(second['cache_hit'])
        self.assertEqual(tagger.api_requests_this_run, 1)

    def test_distinct_equivalence(self):
        self.assertEqual(len(distinct_descriptions([{'violation_description': 'A  B'}, {'violation_description': 'a b'}])), 1)

    def test_sdk_schema(self):
        schema = structured_schema('tagging')
        self.assertEqual(schema.model_validate({'theme': 'other', 'reason': 'test'}).theme, 'other')

    def test_original_feature_definition(self):
        i, v, t, p = records()
        # Duplicate theme observations in one visit count as one inspection.
        row = build_theme_features(i, v, t, p, VERSION)[0]
        self.assertEqual(len(MODEL_FEATURE_COLUMNS), 24)
        self.assertEqual(row['theme_pest_control_inspection_count_90d'], 1)
        self.assertEqual(row['theme_pest_control_inspection_count_365d'], 1)
        self.assertIs(row['theme_pest_control_latest_inspection'], True)
        self.assertEqual(row['theme_pest_control_days_since_last_seen'], 31)
        self.assertEqual(row['history_quality']['inspection_count'], 1)

    def test_missing_tag_not_zero(self):
        i, v, _, p = records()
        row = build_theme_features(i, v, [], p, VERSION)[0]
        self.assertIsNone(row['theme_pest_control_inspection_count_90d'])
        self.assertIsNone(row['theme_pest_control_latest_inspection'])
        self.assertEqual(row['history_quality']['tag_coverage'], 0)

    def test_orphan_contract(self):
        i, v, _, _ = records()
        with self.assertRaises(ValueError):
            normalize_history(i, [{**v[0], 'inspection_id': 'missing'}])

    def test_severity_reconciliation(self):
        i = [dict(inspection_id='i1', n_violations=1, n_critical=1, n_major=0, n_minor=0)]
        v = [dict(violation_id='v1', inspection_id='i1', violation_level='***'),
             dict(violation_id='v2', inspection_id='i1', violation_level=None)]
        self.assertTrue(reconcile(i, v)[0][0]['violations_complete'])
        self.assertFalse(reconcile(i, v[1:])[0][0]['violations_complete'])

    def test_feature_handoff(self):
        i, v, t, _ = records()
        i[0]['is_routine'] = False
        i[1]['is_routine'] = True

        class WarehouseFixture:
            def history(self, licenses, cutoff):
                return i, v

            def upsert(self, table, rows, keys, **kwargs):
                self.saved = rows
                self.keys = keys

        w = WarehouseFixture()
        self.assertEqual(write_features(w, [{'license_number': 'l1'}], date(2025, 3, 1), {'fixture text': t[0]}, VERSION), 1)
        self.assertEqual(w.saved[0]['inspection_id'], 'i2')
        self.assertEqual(w.saved[0]['theme_pest_control_inspection_count_90d'], 1)
        self.assertNotIn('target', w.saved[0])


    def test_vertex_provider_selected_for_local_explorer(self):
        from pipeline import Workflow
        from repository import Repository
        env = {'LLM_PROVIDER': 'vertex', 'LLM_MODEL': 'test-model', 'GCP_PROJECT_ID': 'example-project',
               'ALLOW_LIVE_LLM_CALLS': '0'}
        with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as folder:
            self.assertIsInstance(configured_client('tagging'), VertexLLMClient)
            workflow = Workflow(Repository(Path(folder) / 'test.sqlite'))
            status = workflow.client.public_status()
        self.assertEqual(status['provider'], 'vertex')
        self.assertFalse(status['live_enabled'])

    def test_vertex_requires_explicit_authorization(self):
        env = {'LLM_PROVIDER': 'vertex', 'LLM_MODEL': 'test-model', 'GCP_PROJECT_ID': 'example-project',
               'ALLOW_LIVE_LLM_CALLS': '0'}
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(RuntimeError):
                VertexLLMClient('tagging').generate_json('system', 'user')

if __name__ == '__main__':
    unittest.main()
