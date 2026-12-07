"""Synthetic tests for description-level tag evaluation (no network, BigQuery or model)."""
import csv
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from repository import Repository
from tag_evaluation import (
    agreement,
    cohen_kappa,
    description_population,
    draw_calibration,
    draw_sample,
    evaluate,
    gold_labels,
    load_sample,
    main,
    read_adjudication,
    read_labels,
    sqlite_population,
    sqlite_predictions,
    write_sample,
)
from tag_violations import PROMPT_VERSION

POPULATION_ROWS = [
    {"violation_description": "Alpha  Clean", "n": 60}, {"violation_description": "alpha clean", "n": 40},
    {"violation_description": "Bravo", "n": 80}, {"violation_description": "Charlie", "n": 60},
    {"violation_description": "Delta", "n": 10}, {"violation_description": "Echo", "n": 5},
    {"violation_description": "Foxtrot", "n": 1}, {"violation_description": "  ", "n": 7},
]


def write_csv(path, rows, fields, bom=False):
    with open(path, "w", newline="", encoding="utf-8-sig" if bom else "utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


class SamplingTests(unittest.TestCase):
    def test_population_merges_variants(self):
        pop = description_population(POPULATION_ROWS)
        self.assertEqual(len(pop), 6)
        self.assertEqual(pop["alpha clean"]["row_count"], 100)
        self.assertEqual(pop["alpha clean"]["violation_description"], "Alpha Clean")

    def test_head_census_tail_draw_and_splits(self):
        pop = description_population(POPULATION_ROWS)
        items, strata = draw_sample(pop, head=3, tail=2, seed=7)
        head = {i["description_key"] for i in items if i["stratum"] == "head"}
        tail = {i["description_key"] for i in items if i["stratum"] == "tail"}
        self.assertEqual(head, {"alpha clean", "bravo", "charlie"})
        self.assertEqual(len(tail), 2)
        self.assertTrue(tail <= {"delta", "echo", "foxtrot"})
        self.assertEqual([i["item_id"] for i in items], ["D001", "D002", "D003", "D004", "D005"])
        self.assertEqual(sum(i["split"] == "dev" for i in items if i["stratum"] == "head"), 2)
        self.assertEqual(sum(i["split"] == "dev" for i in items if i["stratum"] == "tail"), 1)
        self.assertEqual(strata["tail"], {"population_descriptions": 3, "population_rows": 16, "sampled": 2})
        self.assertEqual(items, draw_sample(pop, head=3, tail=2, seed=7)[0])

    def test_calibration_is_outside_the_sample(self):
        pop = description_population(POPULATION_ROWS)
        items, _ = draw_sample(pop, head=3, tail=1)
        practice = draw_calibration(pop, items, n=5)
        self.assertEqual(len(practice), 2)
        self.assertFalse({r["violation_description"] for r in practice} & {i["violation_description"] for i in items})

    def test_sample_too_large(self):
        with self.assertRaises(ValueError):
            draw_sample(description_population(POPULATION_ROWS), head=5, tail=2)

    def test_frozen_sample(self):
        items, strata = draw_sample(description_population(POPULATION_ROWS), 3, 2)
        with tempfile.TemporaryDirectory() as folder:
            write_sample(folder, items, strata, seed=882, source={"kind": "test"})
            with self.assertRaises(FileExistsError):
                write_sample(folder, items, strata, seed=882, source={"kind": "test"})
            loaded, meta = load_sample(folder)
            self.assertEqual(len(loaded), 5)
            self.assertEqual(meta["population"], {"descriptions": 6, "rows": 256})
            with open(Path(folder) / "labels_template.csv", encoding="utf-8") as f:
                template = list(csv.DictReader(f))
            self.assertEqual(set(template[0]), {"item_id", "violation_description", "theme", "unsure", "note"})
            self.assertTrue(all(row["theme"] == "" for row in template))
            text = (Path(folder) / "sample.csv").read_text(encoding="utf-8").replace(",dev", ",holdout", 1)
            (Path(folder) / "sample.csv").write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError):
                load_sample(folder)


class LabelTests(unittest.TestCase):
    def setUp(self):
        self.items = [{"item_id": "D001", "description_key": "alpha clean", "violation_description": "Alpha Clean"},
                      {"item_id": "D002", "description_key": "bravo", "violation_description": "Bravo"}]
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "labels.csv"

    def tearDown(self):
        self.folder.cleanup()

    def labels(self, rows, bom=False):
        write_csv(self.path, rows, ["item_id", "violation_description", "theme", "unsure", "note"], bom)
        return read_labels(self.path, self.items)

    def test_sheet_export_is_accepted(self):
        out = self.labels([{"item_id": "D001", "violation_description": "alpha  CLEAN", "theme": " Cleanliness ",
                            "unsure": "TRUE", "note": "title only"},
                           {"item_id": "D002", "violation_description": "Bravo", "theme": "", "unsure": "", "note": ""}],
                          bom=True)
        self.assertEqual(out, {"D001": {"theme": "cleanliness", "unsure": True, "note": "title only"}})

    def test_invalid_rows(self):
        bad = [
            [{"item_id": "D009", "theme": "other"}],
            [{"item_id": "D001", "theme": "dirty"}],
            [{"item_id": "D001", "theme": "other"}, {"item_id": "D001", "theme": "other"}],
            [{"item_id": "D001", "violation_description": "Bravo", "theme": "other"}],
        ]
        for rows in bad:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.labels(rows)

    def test_adjudication_requires_adjudicator(self):
        write_csv(self.path, [{"item_id": "D001", "final_theme": "facilities", "adjudicator": ""}],
                  ["item_id", "final_theme", "adjudicator"])
        with self.assertRaises(ValueError):
            read_adjudication(self.path, self.items)

    def test_kappa(self):
        pairs = [("cleanliness", "cleanliness"), ("cleanliness", "facilities"),
                 ("facilities", "facilities"), ("facilities", "facilities")]
        self.assertAlmostEqual(cohen_kappa(pairs), 0.5)
        self.assertIsNone(cohen_kappa([]))

    def test_gold_and_agreement(self):
        items = [{"item_id": f"D00{i}", "description_key": f"k{i}", "violation_description": f"K{i}"} for i in range(1, 5)]
        a = {"D001": {"theme": "other", "unsure": False, "note": ""},
             "D002": {"theme": "facilities", "unsure": True, "note": "maybe cleaning"},
             "D003": {"theme": "pest_control", "unsure": False, "note": ""}}
        b = {"D001": {"theme": "other", "unsure": False, "note": ""},
             "D002": {"theme": "cleanliness", "unsure": False, "note": ""},
             "D004": {"theme": "other", "unsure": False, "note": ""}}
        gold, unresolved = gold_labels(items, {"a": a, "b": b})
        self.assertEqual(gold["D001"]["source"], "agreed")
        self.assertEqual(gold["D003"]["source"], "single_reviewer")
        self.assertEqual(unresolved, ["D002"])
        report = agreement(items, {"a": a, "b": b})
        self.assertEqual((report["overlap"], report["percent_agreement"]), (2, 0.5))
        self.assertEqual(report["disagreements"][0]["item_id"], "D002")
        gold, unresolved = gold_labels(items, {"a": a, "b": b}, {"D002": {"theme": "cleanliness"}})
        self.assertEqual((gold["D002"]["source"], gold["D002"]["unsure"], unresolved), ("adjudicated", True, []))


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.meta = {"strata": {
            "head": {"population_descriptions": 2, "population_rows": 300, "sampled": 2},
            "tail": {"population_descriptions": 10, "population_rows": 50, "sampled": 3}}}
        self.items = [
            {"item_id": "H1", "description_key": "h1", "violation_description": "H1", "row_count": 200, "stratum": "head", "split": "dev"},
            {"item_id": "H2", "description_key": "h2", "violation_description": "H2", "row_count": 100, "stratum": "head", "split": "dev"},
            {"item_id": "T1", "description_key": "t1", "violation_description": "T1", "row_count": 4, "stratum": "tail", "split": "dev"},
            {"item_id": "T2", "description_key": "t2", "violation_description": "T2", "row_count": 6, "stratum": "tail", "split": "dev"},
            {"item_id": "T3", "description_key": "t3", "violation_description": "T3", "row_count": 9, "stratum": "tail", "split": "holdout"},
        ]
        def g(theme):
            return {"theme": theme, "source": "agreed", "unsure": False, "notes": ""}

        self.gold = {"H1": g("cleanliness"), "H2": g("facilities"), "T1": g("other"), "T2": g("pest_control"),
                     "T3": g("other")}
        self.predictions = {"h1": {"theme": "cleanliness", "reason": "r"}, "h2": {"theme": "cleanliness", "reason": "r"},
                            "t1": {"theme": "other", "reason": "r"}, "t3": {"theme": "facilities", "reason": "r"}}

    def test_stratified_estimates(self):
        r = evaluate(self.items, self.meta, self.gold, self.predictions, "dev")
        self.assertEqual(r["counts"], {"sampled_in_split": 4, "with_gold": 4, "without_gold": 0, "with_prediction": 3})
        self.assertAlmostEqual(r["accuracy"], 2 / 3)
        self.assertAlmostEqual(r["accuracy_missing_as_wrong"], 0.5)
        self.assertAlmostEqual(r["estimated_description_accuracy"], 11 / 12)
        self.assertAlmostEqual(r["estimated_row_weighted_accuracy"], 5 / 7)
        self.assertEqual(r["per_class"]["cleanliness"]["precision"], 0.5)
        self.assertEqual(r["per_class"]["facilities"]["f1"], 0.0)
        self.assertIsNone(r["per_class"]["pest_control"]["f1"])
        self.assertAlmostEqual(r["macro_f1"], 5 / 9)
        self.assertEqual([e["item_id"] for e in r["errors"]], ["H2", "T2"])
        self.assertEqual(r["errors"][1]["predicted_theme"], "")

    def test_model_only_excludes_overrides(self):
        r = evaluate(self.items, self.meta, self.gold, self.predictions, "dev", override_keys={"h1"})
        self.assertAlmostEqual(r["accuracy"], 2 / 3)
        self.assertEqual(r["model_only"], {"excluded_override_items": 1, "with_prediction": 2, "accuracy": 0.5})
        self.assertEqual({e["item_id"]: e["prediction_source"] for e in r["errors"]}, {"H2": "model", "T2": "model"})

    def test_split_filter(self):
        r = evaluate(self.items, self.meta, self.gold, self.predictions, "holdout")
        self.assertEqual(r["counts"]["with_gold"], 1)
        self.assertEqual(r["accuracy"], 0)
        self.assertIsNone(r["estimated_description_accuracy"])  # no covered head item in this split
        with self.assertRaises(ValueError):
            evaluate(self.items, self.meta, self.gold, self.predictions, "test")


class LocalEndToEndTests(unittest.TestCase):
    def test_sqlite_sample_agreement_and_evaluation(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "t.sqlite"
            repo = Repository(db)
            with sqlite3.connect(db) as conn:
                conn.executemany("INSERT INTO violations(violation_id, violation_description, description_key) VALUES(?,?,?)",
                                 [(f"v{i}", d, d.casefold()) for i, d in enumerate(["Pests"] * 3 + ["Floors"] * 2 + ["Labels"])])
                conn.execute("INSERT INTO metadata VALUES('source_sha256', ?)", (json.dumps("abc"),))
            for text, theme in (("Pests", "pest_control"), ("Floors", "cleanliness")):
                repo.save_tag({"violation_description": text, "provider": "gemini", "model": "test",
                               "prompt_version": PROMPT_VERSION, "theme": theme, "reason": "r", "status": "ok"})
            pop, source = sqlite_population(db)
            self.assertEqual(source["source_sha256"], "abc")
            self.assertEqual(sorted(e["row_count"] for e in pop.values()), [1, 2, 3])
            self.assertEqual(sqlite_predictions(db, {"provider": "gemini", "model": "test",
                                                     "prompt_version": PROMPT_VERSION})["pests"]["theme"], "pest_control")
            out = Path(folder) / "eval"
            with redirect_stdout(io.StringIO()):
                main(["--dir", str(out), "--db", str(db), "sample", "--head", "2", "--tail", "1"])
            items, _ = load_sample(out)
            self.assertTrue((out / "calibration.csv").exists())
            truth = {"pests": "pest_control", "floors": "facilities", "labels": "other"}
            for name, flip in (("a", False), ("b", True)):
                rows = [{"item_id": i["item_id"], "violation_description": i["violation_description"],
                         "theme": "cleanliness" if flip and i["description_key"] == "floors" else truth[i["description_key"]],
                         "unsure": "", "note": ""} for i in items]
                write_csv(Path(folder) / f"{name}.csv", rows, ["item_id", "violation_description", "theme", "unsure", "note"])
            labels = [f"a={Path(folder) / 'a.csv'}", f"b={Path(folder) / 'b.csv'}"]
            with redirect_stdout(io.StringIO()):
                main(["--dir", str(out), "--db", str(db), "agreement", *labels])
            with open(out / "adjudication.csv", encoding="utf-8") as f:
                adjudication = list(csv.DictReader(f))
            self.assertEqual(len(adjudication), 1)
            self.assertNotIn("predicted", ",".join(adjudication[0]))  # blind to the model
            adjudication[0].update(final_theme="facilities", adjudicator="c", reason="repair wording")
            write_csv(out / "adjudication.csv", adjudication, list(adjudication[0]))
            with redirect_stdout(io.StringIO()):
                main(["--dir", str(out), "--db", str(db), "evaluate", *labels, "--adjudication", str(out / "adjudication.csv"),
                      "--split", "all", "--provider", "gemini", "--model", "test"])
            report = json.loads((out / "evaluation-all.json").read_text(encoding="utf-8"))
            self.assertEqual(report["counts"]["with_prediction"], 2)
            self.assertEqual(report["accuracy"], 0.5)  # floors: model cleanliness vs adjudicated facilities
            self.assertEqual(report["human_agreement"]["overlap"], 3)
            self.assertEqual(len((out / "evaluation_log.jsonl").read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
