"""Human evaluation of violation theme tags at the description level (Issue #27).

The sampling unit is a normalized violation description, the same unit the
tagger classifies and caches: the model returns one theme per description, so
labeling the same description twice adds no information about the model.

Design
- Population: every distinct normalized description with its violation row count.
- Sample: the ``head`` most frequent descriptions (a census of the bulk of the
  rows) plus a seeded random ``tail`` from the remaining descriptions.
- Each stratum is split half ``dev`` (prompt and guide iteration) and half
  ``holdout`` (final check after the prompt is frozen).
- Reviewers label blind (no model answer, no row counts) and independently.
  Two reviewers give inter-annotator agreement (Cohen's kappa); disagreements
  are adjudicated before the model is scored.
- Reported accuracy: per sampled description, a stratified estimate for all
  descriptions, and a stratified row-weighted estimate for all violation rows.

Standard library only. The BigQuery entry point is ``tagging_job.py``; this
module's CLI uses the local SQLite explorer database.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from contracts import THEMES, canonicalize_description

SCHEMA_VERSION = "tag_eval_sample_v1"
DEFAULT_DIR = Path(__file__).resolve().parents[1] / "outputs" / "tag-eval"
SAMPLE_FIELDS = ("item_id", "description_key", "violation_description", "row_count",
                 "frequency_rank", "stratum", "split")
LABEL_FIELDS = ("item_id", "violation_description", "theme", "unsure", "note")
ERROR_FIELDS = ("item_id", "violation_description", "row_count", "stratum", "split",
                "gold_theme", "gold_source", "unsure", "predicted_theme", "prediction_source", "model_reason",
                "reviewer_notes")
SPLITS = ("dev", "holdout", "all")
TRUE_VALUES = {"1", "true", "yes", "y", "x", "✓"}


def _digest(*parts):
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---------------------------------------------------------------- sampling

def description_population(rows):
    """Merge raw distinct texts ``{violation_description, n}`` into normalized descriptions.

    The representative text is the most frequent raw variant (ties: smallest text).
    """
    variants = {}
    for row in rows:
        text = row.get("violation_description")
        if not isinstance(text, str) or not text.strip():
            continue
        n = int(row["n"])
        if n < 1:
            raise ValueError("Row counts must be positive")
        clean = " ".join(text.split())
        variants.setdefault(canonicalize_description(text), Counter())[clean] += n
    return {
        key: {"description_key": key,
              "violation_description": min(counts, key=lambda t: (-counts[t], t)),
              "row_count": sum(counts.values())}
        for key, counts in variants.items()
    }


def draw_sample(population, head=100, tail=100, seed=882):
    """Return ``(items, strata)``: head census + seeded tail draw, each split dev/holdout."""
    if head < 0 or tail < 0 or head + tail == 0:
        raise ValueError("head and tail must be non-negative and not both zero")
    ranked = sorted(population.values(), key=lambda e: (-e["row_count"], e["description_key"]))
    if head > len(ranked):
        raise ValueError(f"head={head} exceeds the {len(ranked)} descriptions available")
    rest = ranked[head:]
    if tail > len(rest):
        raise ValueError(f"tail={tail} exceeds the {len(rest)} descriptions outside the head")
    rank = {e["description_key"]: i for i, e in enumerate(ranked, 1)}
    chosen = {
        "head": ranked[:head],
        "tail": sorted(rest, key=lambda e: _digest(seed, "tail", e["description_key"]))[:tail],
    }
    strata = {
        "head": {"population_descriptions": head, "population_rows": sum(e["row_count"] for e in ranked[:head])},
        "tail": {"population_descriptions": len(rest), "population_rows": sum(e["row_count"] for e in rest)},
    }
    items = []
    for stratum, entries in chosen.items():
        strata[stratum]["sampled"] = len(entries)
        ordered = sorted(entries, key=lambda e: _digest(seed, "split", e["description_key"]))
        for i, e in enumerate(ordered):
            items.append({**e, "frequency_rank": rank[e["description_key"]], "stratum": stratum,
                          "split": "dev" if i % 2 == 0 else "holdout"})
    # Reviewers see a shuffled order, so frequency and stratum are not apparent.
    items.sort(key=lambda e: _digest(seed, "order", e["description_key"]))
    for i, item in enumerate(items, 1):
        item["item_id"] = f"D{i:03d}"
    return items, strata


def draw_calibration(population, items, n=20, seed=882):
    """Practice items for aligning reviewers, drawn from descriptions outside the sample."""
    sampled = {i["description_key"] for i in items}
    rest = sorted((e for k, e in population.items() if k not in sampled),
                  key=lambda e: _digest(seed, "calibration", e["description_key"]))[:n]
    return [{"item_id": f"C{i:02d}", "violation_description": e["violation_description"],
             "theme": "", "unsure": "", "note": ""} for i, e in enumerate(rest, 1)]


def write_calibration(directory, rows):
    with (Path(directory) / "calibration.csv").open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=LABEL_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _sample_hash(items):
    return _digest(*(f"{i['item_id']}:{i['description_key']}:{i['row_count']}:{i['stratum']}:{i['split']}"
                     for i in items))


def write_sample(directory, items, strata, *, seed, source):
    """Freeze the sample. Refuses to overwrite an existing sample."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if (directory / "sample.csv").exists():
        raise FileExistsError(f"{directory / 'sample.csv'} already exists; the sample is frozen")
    with (directory / "sample.csv").open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SAMPLE_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(items)
    with (directory / "labels_template.csv").open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=LABEL_FIELDS)
        writer.writeheader()
        writer.writerows({"item_id": i["item_id"], "violation_description": i["violation_description"],
                          "theme": "", "unsure": "", "note": ""} for i in items)
    meta = {
        "schema_version": SCHEMA_VERSION, "created_at": _now(), "seed": seed, "source": source,
        "population": {"descriptions": sum(s["population_descriptions"] for s in strata.values()),
                       "rows": sum(s["population_rows"] for s in strata.values())},
        "strata": strata, "themes": list(THEMES), "sample_sha256": _sample_hash(items),
        "splits": {s: sum(i["split"] == s for i in items) for s in ("dev", "holdout")},
    }
    (directory / "sample_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def load_sample(directory):
    directory = Path(directory)
    meta = json.loads((directory / "sample_meta.json").read_text(encoding="utf-8"))
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported sample schema")
    with (directory / "sample.csv").open(newline="", encoding="utf-8") as f:
        items = [{**row, "row_count": int(row["row_count"]), "frequency_rank": int(row["frequency_rank"])}
                 for row in csv.DictReader(f)]
    if _sample_hash(items) != meta["sample_sha256"]:
        raise ValueError("sample.csv no longer matches sample_meta.json; do not edit the frozen sample")
    return items, meta


# ---------------------------------------------------------------- labels

def reviewer_files(values):
    """Parse ``NAME=PATH`` (or ``PATH``, named by its file stem)."""
    result = {}
    for value in values:
        name, sep, path = value.partition("=")
        if not sep:
            name, path = Path(value).stem, value
        name = name.strip()
        if not name or name in result:
            raise ValueError(f"Reviewer names must be non-empty and unique: {value!r}")
        result[name] = Path(path).expanduser()
    return result


def _csv_rows(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as f:  # Sheets/Excel may add a BOM
        reader = csv.DictReader(f)
        fields = {(name or "").strip().lower() for name in reader.fieldnames or ()}
        rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in reader]
    return fields, rows


def read_labels(path, items):
    """Return ``{item_id: {theme, unsure, note}}`` for labeled rows; blank themes are unlabeled."""
    by_id = {i["item_id"]: i for i in items}
    fields, rows = _csv_rows(path)
    if not {"item_id", "theme"} <= fields:
        raise ValueError(f"{path}: needs item_id and theme columns")
    labels = {}
    for line, row in enumerate(rows, 2):
        item_id = row.get("item_id", "")
        if not item_id:
            continue
        if item_id not in by_id:
            raise ValueError(f"{path}:{line}: unknown item_id {item_id!r}")
        if item_id in labels:
            raise ValueError(f"{path}:{line}: duplicate item_id {item_id}")
        text = row.get("violation_description", "")
        if text and canonicalize_description(text) != by_id[item_id]["description_key"]:
            raise ValueError(f"{path}:{line}: description does not match {item_id}; was the sheet edited?")
        theme = row.get("theme", "").lower()
        if not theme:
            continue
        if theme not in THEMES:
            raise ValueError(f"{path}:{line}: theme {theme!r} is not one of {', '.join(THEMES)}")
        labels[item_id] = {"theme": theme, "unsure": row.get("unsure", "").lower() in TRUE_VALUES,
                           "note": row.get("note", "")}
    return labels


def read_adjudication(path, items):
    by_id = {i["item_id"] for i in items}
    _, rows = _csv_rows(path)
    result = {}
    for line, row in enumerate(rows, 2):
        theme = row.get("final_theme", "").lower()
        if not theme:
            continue
        item_id = row.get("item_id", "")
        if item_id not in by_id or item_id in result:
            raise ValueError(f"{path}:{line}: unknown or duplicate item_id {item_id!r}")
        if theme not in THEMES:
            raise ValueError(f"{path}:{line}: final_theme {theme!r} is not one of {', '.join(THEMES)}")
        if not row.get("adjudicator"):
            raise ValueError(f"{path}:{line}: adjudicator is required")
        result[item_id] = {"theme": theme, "adjudicator": row["adjudicator"], "reason": row.get("reason", "")}
    return result


def cohen_kappa(pairs):
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    left, right = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(left[t] * right[t] for t in THEMES) / n ** 2
    return None if expected == 1 else (observed - expected) / (1 - expected)


def agreement(items, labels):
    """Per-reviewer counts; for two reviewers, agreement, kappa, confusion and disagreements."""
    if not 1 <= len(labels) <= 2:
        raise ValueError("Provide one or two reviewer files")
    report = {"reviewers": {
        name: {"labeled": len(rows), "unsure": sum(r["unsure"] for r in rows.values()),
               "theme_counts": {t: sum(r["theme"] == t for r in rows.values()) for t in THEMES}}
        for name, rows in labels.items()}}
    if len(labels) == 2:
        (a, la), (b, lb) = labels.items()
        both = [i for i in items if i["item_id"] in la and i["item_id"] in lb]
        pairs = [(la[i["item_id"]]["theme"], lb[i["item_id"]]["theme"]) for i in both]
        report.update({
            "pair": [a, b], "overlap": len(both),
            "percent_agreement": sum(x == y for x, y in pairs) / len(pairs) if pairs else None,
            "cohen_kappa": cohen_kappa(pairs),
            "confusion": {x: {y: pairs.count((x, y)) for y in THEMES} for x in THEMES},
            "disagreements": [
                {"item_id": i["item_id"], "violation_description": i["violation_description"],
                 a: la[i["item_id"]]["theme"], f"{a}_note": la[i["item_id"]]["note"],
                 b: lb[i["item_id"]]["theme"], f"{b}_note": lb[i["item_id"]]["note"]}
                for i, (x, y) in zip(both, pairs) if x != y],
        })
    return report


def write_adjudication_template(path, report):
    """Blind adjudication sheet (no model answers). Refuses to overwrite."""
    a, b = report["pair"]
    fields = ["item_id", "violation_description", f"theme_{a}", f"note_{a}", f"theme_{b}", f"note_{b}",
              "final_theme", "adjudicator", "reason"]
    with Path(path).open("x", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for d in report["disagreements"]:
            writer.writerow({"item_id": d["item_id"], "violation_description": d["violation_description"],
                             f"theme_{a}": d[a], f"note_{a}": d[f"{a}_note"],
                             f"theme_{b}": d[b], f"note_{b}": d[f"{b}_note"]})


def gold_labels(items, labels, adjudication=None):
    """Return ``(gold, unresolved_ids)``. Adjudication overrides; agreement or a single label otherwise."""
    adjudication = adjudication or {}
    gold, unresolved = {}, []
    for item in items:
        item_id = item["item_id"]
        given = [rows[item_id] for rows in labels.values() if item_id in rows]
        base = {"unsure": any(g["unsure"] for g in given),
                "notes": " | ".join(f"{name}: {rows[item_id]['note']}" for name, rows in labels.items()
                                    if item_id in rows and rows[item_id]["note"])}
        if item_id in adjudication:
            gold[item_id] = {**base, "theme": adjudication[item_id]["theme"], "source": "adjudicated"}
        elif not given:
            continue
        elif len({g["theme"] for g in given}) > 1:
            unresolved.append(item_id)
        else:
            gold[item_id] = {**base, "theme": given[0]["theme"],
                             "source": "agreed" if len(given) > 1 else "single_reviewer"}
    return gold, unresolved


# ---------------------------------------------------------------- scoring

def _ratio(a, b):
    return a / b if b else None


def evaluate(items, meta, gold, predictions, split="dev", override_keys=()):
    """Score predictions ``{description_key: {theme, reason}}`` against gold labels.

    ``override_keys`` are descriptions given a fixed theme instead of a model call; the
    report adds model-only accuracy without them.
    """
    override_keys = frozenset(override_keys)
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}")
    selected = [i for i in items if split == "all" or i["split"] == split]
    scored = []
    for item in selected:
        if item["item_id"] not in gold:
            continue
        predicted = (predictions.get(item["description_key"]) or {}).get("theme")
        scored.append((item, gold[item["item_id"]], predicted if predicted in THEMES else None))
    covered = [(i, g, p) for i, g, p in scored if p]

    def accuracy(rows):
        return _ratio(sum(g["theme"] == p for _, g, p in rows), len(rows))

    by_stratum, desc_estimate, row_estimate = {}, [], []
    for stratum, totals in meta["strata"].items():
        rows = [r for r in covered if r[0]["stratum"] == stratum]
        weight = sum(i["row_count"] for i, _, _ in rows)
        row_acc = _ratio(sum(i["row_count"] for i, g, p in rows if g["theme"] == p), weight)
        by_stratum[stratum] = {"scored": sum(r[0]["stratum"] == stratum for r in scored),
                               "covered": len(rows), "accuracy": accuracy(rows),
                               "row_weighted_accuracy": row_acc, **totals}
        if totals["sampled"]:
            desc_estimate.append((totals["population_descriptions"], accuracy(rows)))
            row_estimate.append((totals["population_rows"], row_acc))

    def stratified(parts):
        if any(value is None for _, value in parts):
            return None
        return _ratio(sum(w * v for w, v in parts), sum(w for w, _ in parts))

    per_class = {}
    for theme in THEMES:
        tp = sum(g["theme"] == theme and p == theme for _, g, p in covered)
        support = sum(g["theme"] == theme for _, g, p in covered)
        predicted = sum(p == theme for _, _, p in covered)
        precision, recall = _ratio(tp, predicted), _ratio(tp, support)
        f1 = (2 * precision * recall / (precision + recall)
              if precision is not None and recall is not None and precision + recall else
              (0.0 if support or predicted else None))
        per_class[theme] = {"support": support, "predicted": predicted, "correct": tp,
                            "precision": precision, "recall": recall, "f1": f1}
    f1s = [c["f1"] for c in per_class.values() if c["support"]]
    errors = [{"item_id": i["item_id"], "violation_description": i["violation_description"],
               "row_count": i["row_count"], "stratum": i["stratum"], "split": i["split"],
               "gold_theme": g["theme"], "gold_source": g["source"], "unsure": g["unsure"],
               "predicted_theme": p or "",
               "prediction_source": "override" if i["description_key"] in override_keys else "model",
               "model_reason": (predictions.get(i["description_key"]) or {}).get("reason", "") if p else "",
               "reviewer_notes": g["notes"]}
              for i, g, p in scored if g["theme"] != p]
    errors.sort(key=lambda e: -e["row_count"])
    return {
        "split": split, "evaluated_at": _now(),
        "counts": {"sampled_in_split": len(selected), "with_gold": len(scored),
                   "without_gold": len(selected) - len(scored), "with_prediction": len(covered)},
        "coverage": _ratio(len(covered), len(scored)),
        "accuracy": accuracy(covered),
        "accuracy_missing_as_wrong": _ratio(sum(g["theme"] == p for _, g, p in covered), len(scored)),
        "model_only": {
            "excluded_override_items": sum(i["description_key"] in override_keys for i, _, _ in covered),
            "with_prediction": sum(i["description_key"] not in override_keys for i, _, _ in covered),
            "accuracy": accuracy([r for r in covered if r[0]["description_key"] not in override_keys]),
        },
        "estimated_description_accuracy": stratified(desc_estimate),
        "estimated_row_weighted_accuracy": stratified(row_estimate),
        "by_stratum": by_stratum,
        "by_confidence": {"confident": accuracy([r for r in covered if not r[1]["unsure"]]),
                          "unsure": accuracy([r for r in covered if r[1]["unsure"]]),
                          "unsure_count": sum(r[1]["unsure"] for r in covered)},
        "by_gold_source": {s: {"n": sum(r[1]["source"] == s for r in covered),
                               "accuracy": accuracy([r for r in covered if r[1]["source"] == s])}
                           for s in ("agreed", "adjudicated", "single_reviewer")},
        "per_class": per_class,
        "macro_f1": _ratio(sum(f1s), len(f1s)),
        "confusion_gold_by_predicted": {t: {u: sum(g["theme"] == t and p == u for _, g, p in covered)
                                            for u in THEMES} for t in THEMES},
        "errors": errors,
    }


def run_evaluation(directory, label_args, predictions, model_version, *, split="dev", adjudication_path=None,
                   override_keys=()):
    """Shared by the SQLite CLI and the BigQuery job: write report, error CSV and an access log."""
    directory = Path(directory)
    items, meta = load_sample(directory)
    files = reviewer_files(label_args)
    labels = {name: read_labels(path, items) for name, path in files.items()}
    adjudication = read_adjudication(adjudication_path, items) if adjudication_path else {}
    gold, unresolved = gold_labels(items, labels, adjudication)
    report = evaluate(items, meta, gold, predictions, split, override_keys)
    report.update({
        "model_version": model_version, "sample_sha256": meta["sample_sha256"], "sample_source": meta["source"],
        "label_files": {name: {"path": str(path), "sha256": _file_sha256(path)} for name, path in files.items()},
        "adjudication_file": ({"path": str(adjudication_path), "sha256": _file_sha256(adjudication_path)}
                              if adjudication_path else None),
        "unresolved_disagreements": [i for i in unresolved
                                     if split == "all" or next(x for x in items if x["item_id"] == i)["split"] == split],
        "human_agreement": {k: v for k, v in agreement(items, labels).items() if k != "disagreements"},
    })
    (directory / f"evaluation-{split}.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with (directory / f"errors-{split}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ERROR_FIELDS)
        writer.writeheader()
        writer.writerows(report["errors"])
    # Every scoring run is logged, so looks at the holdout split stay auditable.
    with (directory / "evaluation_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": report["evaluated_at"], "split": split, "model_version": model_version,
                            "scored": report["counts"]["with_prediction"], "accuracy": report["accuracy"]}) + "\n")
    return report


def summary_lines(report):
    def pct(v):
        return "n/a" if v is None else f"{v:.1%}"
    c = report["counts"]
    lines = [
        f"split={report['split']}  gold={c['with_gold']}/{c['sampled_in_split']}  "
        f"with prediction={c['with_prediction']} (coverage {pct(report['coverage'])})",
        f"accuracy (sampled descriptions)      {pct(report['accuracy'])}",
        f"model-only accuracy (no overrides)   {pct(report['model_only']['accuracy'])} "
        f"on {report['model_only']['with_prediction']} descriptions",
        f"accuracy, missing counted as wrong   {pct(report['accuracy_missing_as_wrong'])}",
        f"estimated accuracy, all descriptions {pct(report['estimated_description_accuracy'])}",
        f"estimated accuracy, violation rows   {pct(report['estimated_row_weighted_accuracy'])}",
        f"macro F1 {pct(report['macro_f1'])}; unresolved disagreements: {len(report['unresolved_disagreements'])}",
    ]
    for theme, m in report["per_class"].items():
        lines.append(f"  {theme:<20} support {m['support']:>3}  precision {pct(m['precision']):>6}  recall {pct(m['recall']):>6}")
    return lines


# ---------------------------------------------------------------- local (SQLite) sources

def sqlite_population(db_path):
    with sqlite3.connect(db_path) as db:
        rows = [{"violation_description": d, "n": n} for d, n in db.execute(
            "SELECT violation_description, COUNT(*) FROM violations "
            "WHERE violation_description IS NOT NULL AND TRIM(violation_description) <> '' "
            "GROUP BY violation_description")]
        metadata = dict(db.execute("SELECT key, value FROM metadata"))
    source = {"kind": "sqlite", "path": str(db_path)}
    for key in ("source_sha256", "source_latest_inspection", "source_updated_at"):
        if key in metadata:
            source[key] = json.loads(metadata[key])
    return description_population(rows), source


def sqlite_predictions(db_path, version):
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT description_key, result_json FROM tags WHERE provider=? AND model=? AND prompt_version=?",
                          (version["provider"], version["model"], version["prompt_version"]))
        result = {}
        for key, payload in rows:
            data = json.loads(payload)
            result[key] = {"theme": data.get("theme"), "reason": data.get("reason", "")}
    return result


def main(argv=None):
    from pipeline import DEFAULT_DB, load_environment
    from tag_violations import OVERRIDES, PROMPT_SHA256, PROMPT_VERSION

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="Sample and report folder")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Local explorer SQLite database")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sample", help="Freeze a description-level sample and a blank labeling sheet")
    s.add_argument("--head", type=int, default=100)
    s.add_argument("--tail", type=int, default=100)
    s.add_argument("--seed", type=int, default=882)
    a = sub.add_parser("agreement", help="Inter-reviewer agreement and a blind adjudication sheet")
    a.add_argument("labels", nargs="+", help="NAME=PATH for each reviewer's CSV")
    e = sub.add_parser("evaluate", help="Score the local model tags against the gold labels")
    e.add_argument("labels", nargs="+", help="NAME=PATH for each reviewer's CSV")
    e.add_argument("--adjudication", type=Path)
    e.add_argument("--split", choices=SPLITS, default="dev")
    e.add_argument("--provider")
    e.add_argument("--model")
    args = parser.parse_args(argv)

    if args.command == "sample":
        population, source = sqlite_population(args.db)
        items, strata = draw_sample(population, args.head, args.tail, args.seed)
        meta = write_sample(args.dir, items, strata, seed=args.seed, source=source)
        write_calibration(args.dir, draw_calibration(population, items, seed=args.seed))
        head, tail = meta["strata"]["head"], meta["strata"]["tail"]
        print(f"{len(items)} descriptions sampled from {meta['population']['descriptions']} "
              f"({meta['population']['rows']} rows). Head: {head['sampled']} covering "
              f"{head['population_rows'] / meta['population']['rows']:.1%} of rows; "
              f"tail: {tail['sampled']} of {tail['population_descriptions']}.")
        print(f"Send reviewers {args.dir / 'labels_template.csv'} and the practice set "
              f"{args.dir / 'calibration.csv'} only.")
        return 0
    items, _ = load_sample(args.dir)
    if args.command == "agreement":
        labels = {name: read_labels(path, items) for name, path in reviewer_files(args.labels).items()}
        report = agreement(items, labels)
        (args.dir / "agreement.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k not in ("confusion", "disagreements")}, indent=2))
        if report.get("disagreements"):
            path = args.dir / "adjudication.csv"
            if path.exists():
                print(f"{len(report['disagreements'])} disagreements; {path} already exists and was kept.")
            else:
                write_adjudication_template(path, report)
                print(f"{len(report['disagreements'])} disagreements written to {path} for blind adjudication.")
        return 0
    load_environment()
    version = {"provider": args.provider or os.getenv("LLM_PROVIDER", ""),
               "model": args.model or os.getenv("LLM_MODEL", ""), "prompt_version": PROMPT_VERSION}
    if version["provider"] in ("", "mock") or not version["model"]:
        parser.error("Give --provider and --model of the tags to score (mock produces no tags)")
    predictions = sqlite_predictions(args.db, version)
    model_version = {**version, "prompt_sha256": PROMPT_SHA256, "overrides": len(OVERRIDES),
                     "source": "sqlite (prompt hash not stored per tag; assumes the current prompt file)"}
    report = run_evaluation(args.dir, args.labels, predictions, model_version,
                            split=args.split, adjudication_path=args.adjudication, override_keys=OVERRIDES)
    print("\n".join(summary_lines(report)))
    print(f"Report: {args.dir / f'evaluation-{args.split}.json'}; errors: {args.dir / f'errors-{args.split}.csv'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
