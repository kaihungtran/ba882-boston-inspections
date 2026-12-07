"""Copy the evaluated local theme tags into BigQuery (Issue #27). No model calls.

The #27 accuracy report scores the tags held in the local explorer database
(outputs/project.sqlite). This job writes exactly those tags to
<GENAI_OUTPUT_DATASET>.violation_theme_tags, in the schema that tagging_job.py
uses. Warehouse jobs then reuse them instead of asking the model again.
Rows are inserted once per key and never overwritten.

    python src/import_local_tags.py --expect-prompt-sha256 8b5274e6 --dry-run
    python src/import_local_tags.py --expect-prompt-sha256 8b5274e6

The local store keys tags on the prompt version string, not on the prompt hash.
The caller states the fingerprint the tags were generated under, and the job
refuses to run if the prompt or override files have changed since then.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path

from contracts import canonicalize_description
from tag_violations import PROMPT_SHA256, PROMPT_VERSION, validate_tagging_result
from tagging_job import TAG_KEYS, TAG_TABLE, cached_tags, distinct_descriptions

DEFAULT_DB = Path(__file__).resolve().parents[1] / "outputs" / "project.sqlite"
DESCRIPTION_SQL = """SELECT violation_description, COUNT(*) AS n FROM `{marts}.fct_violations`
    WHERE NULLIF(TRIM(violation_description),'') IS NOT NULL GROUP BY 1"""


def check_prompt_hash(expected: str, actual: str = PROMPT_SHA256) -> None:
    expected = (expected or "").strip().lower()
    if len(expected) < 8:
        raise ValueError("Give at least the first 8 characters of the expected prompt fingerprint")
    if not actual.startswith(expected):
        raise ValueError(
            f"The prompt or overrides changed since these tags were generated "
            f"(now {actual[:8]}, expected {expected[:8]}). Tag under a new prompt version instead.")


def local_tag_rows(db_path, provider, model, prompt_version, prompt_sha256):
    """Read one tag version from the local store as warehouse rows, validating each."""
    db = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    try:
        records = db.execute(
            "SELECT description_key, provider, model, prompt_version, result_json, created_at FROM tags "
            "WHERE provider=? AND model=? AND prompt_version=? ORDER BY description_key",
            (provider, model, prompt_version)).fetchall()
    finally:
        db.close()
    rows = []
    for key, row_provider, row_model, row_version, result_json, created_at in records:
        result = json.loads(result_json)
        if result.get("status") != "ok":
            raise ValueError(f"Stored tag is not a successful result: {key!r}")
        if (result.get("provider"), result.get("model"), result.get("prompt_version")) != (
                row_provider, row_model, row_version):
            raise ValueError(f"Stored tag disagrees with its version columns: {key!r}")
        if canonicalize_description(result["violation_description"]) != key:
            raise ValueError(f"Stored tag key does not match its description: {key!r}")
        validate_tagging_result({"theme": result.get("theme"), "reason": result.get("reason")})
        rows.append({
            "provider": row_provider, "model": row_model, "prompt_version": row_version,
            "prompt_sha256": prompt_sha256, "description_key": key,
            "violation_description": result["violation_description"],
            "theme": result["theme"], "reason": result["reason"], "generated_at": created_at,
        })
    return rows


def coverage(rows, descriptions):
    """Compare imported keys with the warehouse's normalized descriptions."""
    population = distinct_descriptions(descriptions)
    tagged = {row["description_key"] for row in rows}
    return {
        "warehouse_rows": sum(int(d["n"]) for d in descriptions),
        "warehouse_descriptions": len(population),
        "tags": len(tagged),
        "missing": sorted(set(population) - tagged),
        "extra": sorted(tagged - set(population)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Local explorer database")
    parser.add_argument("--provider", default=os.getenv("LLM_PROVIDER", "gemini"))
    parser.add_argument("--model", default=os.getenv("LLM_MODEL", ""))
    parser.add_argument("--expect-prompt-sha256", required=True,
                        help="Fingerprint (prefix) of the prompt and overrides the tags were made with")
    parser.add_argument("--dry-run", action="store_true", help="Check and report; write nothing")
    args = parser.parse_args()
    if args.provider not in ("gemini", "vertex") or not args.model:
        parser.error("Give the provider and model the tags were generated with")
    check_prompt_hash(args.expect_prompt_sha256)
    version = dict(provider=args.provider, model=args.model, prompt_version=PROMPT_VERSION)
    rows = local_tag_rows(args.db, **version, prompt_sha256=PROMPT_SHA256)
    if not rows:
        raise SystemExit(f"No local tags for {version}")

    from warehouse import Warehouse

    w = Warehouse()
    report = coverage(rows, w.rows(DESCRIPTION_SQL.format(marts=w.marts)))
    print(json.dumps({**version, "prompt_sha256": PROMPT_SHA256[:8], "target": f"{w.output}.{TAG_TABLE}",
                      **{k: (len(v) if isinstance(v, list) else v) for k, v in report.items()}}, indent=2))
    for key in report["missing"][:10]:
        print(f"  not tagged yet: {key}")
    if args.dry_run:
        return
    before = len(cached_tags(w, version))
    w.upsert(TAG_TABLE, rows, TAG_KEYS, update=False)
    after = len(cached_tags(w, version))  # re-reads and validates every stored row
    print(f"{after} tags for this version in {w.output}.{TAG_TABLE} (was {before})")
    if report["missing"]:
        print(f"{len(report['missing'])} warehouse descriptions have no tag yet: run tagging_job.py tag")


if __name__ == "__main__":
    main()
