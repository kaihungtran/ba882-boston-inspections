"""Checks that the tagging prompts agree with the taxonomy and the labeling guide."""
import csv
import hashlib
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from contracts import THEMES
from tag_violations import (
    PROMPT_VERSION,
    ViolationTagger,
    build_tagging_prompt,
    load_overrides,
    load_prompt,
    tagging_spec_sha256,
    validate_tagging_result,
)

GENAI = Path(__file__).resolve().parents[1]
GUIDE = GENAI / "tag_labeling_guide.md"
SAMPLE_DIR = GENAI / "outputs" / "tag-eval"


def prompt_examples(text):
    return re.findall(r'^"(.+)" -> (\w+)$', text, flags=re.MULTILINE)


def title_key(text):
    """Compare titles without priority markers or leading subsection markers."""
    text = re.sub(r"\(\s*(p|c|pf)\s*\)", " ", text.casefold())
    text = re.sub(r"^\s*(\([a-z0-9 ]*\)\s*(and|&|-)?\s*)+", " ", text)
    return " ".join(text.split()).strip(" .")


def guide_theme(title, guide_rows):
    """Theme the guide's table assigns to an example title, or None if absent."""
    for row in guide_rows:
        cells = row.split("|")
        if title in cells[3]:
            return cells[1].strip(" `")
        match = re.search(re.escape(title) + r"[^→]*→ `(\w+)`", cells[4])
        if match:
            return match.group(1)
    return None


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.v2 = load_prompt("tagging_v2")

    def test_active_prompt_loads(self):
        self.assertTrue(load_prompt(PROMPT_VERSION))

    def test_v2_lists_exactly_the_taxonomy(self):
        labels = re.findall(r"^- (\w+):", self.v2, flags=re.MULTILINE)
        self.assertEqual(tuple(labels), THEMES)
        self.assertIn('{"theme": "one_of_the_labels_above", "reason":', self.v2)

    def test_v2_examples_match_the_guide(self):
        guide = GUIDE.read_text(encoding="utf-8")
        rows = [line for line in guide.splitlines() if line.startswith("| `")]
        examples = prompt_examples(self.v2)
        self.assertGreaterEqual(len(examples), 6)
        self.assertEqual({theme for _, theme in examples}, set(THEMES))
        for title, theme in examples:
            with self.subTest(title=title):
                validate_tagging_result({"theme": theme, "reason": "example"})
                build_tagging_prompt(title)
                self.assertEqual(guide_theme(title, rows), theme)

    @unittest.skipUnless((SAMPLE_DIR / "sample.csv").exists(), "no local frozen sample")
    def test_v2_examples_are_outside_the_evaluation_sample(self):
        held = set()
        for name in ("sample.csv", "calibration.csv"):
            with (SAMPLE_DIR / name).open(encoding="utf-8") as f:
                held |= {title_key(row["violation_description"]) for row in csv.DictReader(f)}
        for title, _ in prompt_examples(self.v2):
            with self.subTest(title=title):
                self.assertNotIn(title_key(title), held)


class OverrideTests(unittest.TestCase):
    def setUp(self):
        with (GENAI / "prompts" / "tagging_v2_overrides.csv").open(encoding="utf-8") as f:
            self.rows = list(csv.DictReader(f))

    def test_overrides_load_and_match_the_guide(self):
        overrides = load_overrides("tagging_v2")
        self.assertEqual(len(overrides), len(self.rows))
        guide = GUIDE.read_text(encoding="utf-8")
        table = guide[guide.index("## Override table"):guide.index("## Procedure")]
        for row in self.rows:
            with self.subTest(title=row["violation_description"]):
                line = next(text for text in table.splitlines() if text.startswith(f"| {row['violation_description']} |"))
                self.assertEqual(line.split("|")[2].strip(" `"), row["theme"])

    def test_override_titles_are_not_prompt_examples(self):
        prompt = title_key(load_prompt("tagging_v2"))
        for row in self.rows:
            with self.subTest(title=row["violation_description"]):
                self.assertNotIn(f'"{title_key(row["violation_description"])}"', prompt)

    def test_spec_hash(self):
        v1 = load_prompt("tagging_v1_draft")
        self.assertEqual(tagging_spec_sha256("tagging_v1_draft"), hashlib.sha256(v1.encode("utf-8")).hexdigest())
        self.assertNotEqual(tagging_spec_sha256("tagging_v2"),
                            hashlib.sha256(load_prompt("tagging_v2").encode("utf-8")).hexdigest())

    def test_override_skips_the_model(self):
        class CountingClient:
            provider, model, calls = "offline_fixture", "test", 0

            def generate_json(self, **kwargs):
                CountingClient.calls += 1
                return {"theme": "other", "reason": "fixture"}

        tagger = ViolationTagger(CountingClient(), overrides={"cutting surfaces (c)": {
            "theme": "facilities", "evidence": "4-501.12", "violation_code": "4-501.12-C"}})
        fixed = tagger.tag_one("Cutting  Surfaces (C)")
        self.assertEqual((fixed["theme"], fixed["source"], CountingClient.calls), ("facilities", "override", 0))
        self.assertIn("4-501.12", fixed["reason"])
        self.assertEqual(tagger.tag_one("Something else")["theme"], "other")
        self.assertEqual(CountingClient.calls, 1)


if __name__ == "__main__":
    unittest.main()
