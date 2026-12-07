"""Tests for copying evaluated local tags to the warehouse (no network, BigQuery or model)."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from import_local_tags import check_prompt_hash, coverage, local_tag_rows
from repository import Repository
from tag_violations import PROMPT_VERSION

VERSION = {"provider": "gemini", "model": "test-model", "prompt_version": PROMPT_VERSION}


def result(description, theme, **extra):
    return {**VERSION, "violation_description": description, "theme": theme,
            "reason": "Synthetic reason", "status": "ok", "cache_hit": False, **extra}


class ImportLocalTagsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "project.sqlite"
        repo = Repository(self.db)
        repo.save_tag(result("Rodent  Droppings", "pest_control"))
        repo.save_tag(result("Hand Sink Blocked", "personal_hygiene", source="override"))
        repo.save_tag({**result("Rodent Droppings", "other"), "prompt_version": "tagging_v1_draft"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_one_version_in_warehouse_schema(self):
        rows = local_tag_rows(self.db, **VERSION, prompt_sha256="abc")
        self.assertEqual([r["description_key"] for r in rows], ["hand sink blocked", "rodent droppings"])
        self.assertEqual(set(rows[0]), {"provider", "model", "prompt_version", "prompt_sha256", "description_key",
                                        "violation_description", "theme", "reason", "generated_at"})
        self.assertEqual(rows[1]["theme"], "pest_control")
        self.assertEqual(rows[1]["violation_description"], "Rodent  Droppings")
        self.assertTrue(all(r["prompt_sha256"] == "abc" and r["generated_at"] for r in rows))

    def test_rejects_a_key_that_does_not_match_its_text(self):
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE tags SET description_key='something else' WHERE theme='pest_control'")
        with self.assertRaisesRegex(ValueError, "does not match"):
            local_tag_rows(self.db, **VERSION, prompt_sha256="abc")

    def test_rejects_an_invalid_stored_theme(self):
        with sqlite3.connect(self.db) as db:
            stored = json.loads(db.execute("SELECT result_json FROM tags WHERE theme='pest_control'").fetchone()[0])
            db.execute("UPDATE tags SET result_json=? WHERE theme='pest_control'",
                       (json.dumps({**stored, "theme": "pests"}),))
        with self.assertRaises(ValueError):
            local_tag_rows(self.db, **VERSION, prompt_sha256="abc")

    def test_prompt_fingerprint_guard(self):
        check_prompt_hash("8b5274e6", actual="8b5274e6ffff")
        with self.assertRaisesRegex(ValueError, "changed"):
            check_prompt_hash("deadbeef", actual="8b5274e6ffff")
        with self.assertRaisesRegex(ValueError, "8 characters"):
            check_prompt_hash("8b52", actual="8b5274e6ffff")

    def test_coverage_against_warehouse_descriptions(self):
        rows = local_tag_rows(self.db, **VERSION, prompt_sha256="abc")
        report = coverage(rows, [{"violation_description": "RODENT DROPPINGS", "n": 5},
                                 {"violation_description": "Rodent droppings ", "n": 2},
                                 {"violation_description": "New Title", "n": 1}])
        self.assertEqual(report["warehouse_rows"], 8)
        self.assertEqual(report["warehouse_descriptions"], 2)
        self.assertEqual(report["missing"], ["new title"])
        self.assertEqual(report["extra"], ["hand sink blocked"])


if __name__ == "__main__":
    unittest.main()
