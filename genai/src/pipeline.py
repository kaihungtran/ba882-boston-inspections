"""One local workflow shared by the CLI and restaurant explorer."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from build_theme_features import MODEL_FEATURE_COLUMNS, build_theme_features
from contracts import (
    canonicalize_description,
    normalize_history,
    parse_date,
    select_history,
)
from generate_summaries import PROMPT_VERSION as SUMMARY_PROMPT_VERSION
from generate_summaries import RestaurantSummarizer
from llm_client import ProviderUnavailable, configured_client
from prepare_summary_history import prepare_summary_history
from repository import Repository
from tag_violations import PROMPT_VERSION, ViolationTagger

PROJECT = Path(__file__).resolve().parents[2]
GENAI = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = PROJECT / "data" / "food_establishment_inspection.csv"
DEFAULT_DB = GENAI / "outputs" / "project.sqlite"


def validate_tag_limit(limit):
    if limit != "all" and (type(limit) is not int or not 1 <= limit <= 1000):
        raise ValueError("Tag limit must be 'all' or an integer between 1 and 1000")


def load_environment(path=None):
    """Load only documented server config keys; never execute .env contents."""
    path = Path(path) if path else GENAI / ".env"
    allowed = {"LLM_PROVIDER", "LLM_MODEL", "GEMINI_API_KEY", "ALLOW_LIVE_LLM_CALLS",
               "GCP_PROJECT_ID", "GENAI_LOCATION"}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() in allowed:
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


class Workflow:
    def __init__(self, repository, source_path=DEFAULT_SOURCE, client=None):
        self.repo = repository
        self.source_path = Path(source_path)
        # mock/gemini use the original REST client; vertex uses the SDK client.
        self.client = client or configured_client()

    @property
    def tag_version(self):
        return {"provider": self.client.provider, "model": self.client.model, "prompt_version": PROMPT_VERSION}

    def status(self):
        result = {
            **self.repo.status(), **self.repo.tag_status(self.tag_version),
            **self.client.public_status(),
        }
        result["workflow"] = {
            "data": "ready" if result["data_ready"] else "pending",
            "tagging": "complete" if result["total_descriptions"] and result["tagged_descriptions"] == result["total_descriptions"] else "pending",
            "ml": "ready_to_compare" if result["tagged_descriptions"] else "waiting_for_tags",
            "summaries": "generation_and_human_review",
        }
        return result

    def tag(self, limit=10, progress=lambda *args: None):
        if not self.client.live_enabled:
            raise RuntimeError("Configure a real LLM on the server before generating tags.")
        validate_tag_limit(limit)
        descriptions = self.repo.descriptions_to_tag(self.tag_version, None if limit == "all" else limit)
        total = len(descriptions)
        progress(0, total, f"{total} untagged descriptions selected")
        tagger = ViolationTagger(self.client)
        errors, succeeded = [], 0
        for n, description in enumerate(descriptions, 1):
            try:
                self.repo.save_tag(tagger.tag_one(description))
                succeeded += 1
            except ProviderUnavailable as exc:
                raise RuntimeError(
                    f"{exc}. Saved {succeeded} of {total} new tags. "
                    "Run tagging again when the provider is available to continue with the remaining descriptions."
                ) from exc
            except (ValueError, RuntimeError) as exc:
                errors.append(str(exc))
            progress(n, total, f"{succeeded} tags saved, {len(errors)} failed")
        if errors and succeeded == 0:
            raise RuntimeError("No tags were saved: " + errors[0])
        if errors and limit == "all":
            raise RuntimeError(
                f"Saved {succeeded} of {total} new tags. "
                f"Run tagging again to retry {len(errors)}. {errors[0]}"
            )
        return {"processed": total, "succeeded": succeeded, "failed": len(errors), "errors": errors}

    def detail(self, license_number, as_of):
        parse_date(as_of, "as_of")
        restaurant, inspections, violations = self.repo.history(license_number)
        tags = self.repo.tags(self.tag_version)
        features = build_theme_features(
            inspections, violations, tags,
            [{"prediction_id": f"lookup:{license_number}:{as_of}",
              "license_number": license_number, "feature_as_of": as_of}], self.tag_version,
        )[0]
        selected = select_history(normalize_history(inspections, violations), license_number, as_of)
        lookup = {canonicalize_description(t["violation_description"]): t["theme"] for t in tags}
        for event in selected:
            for violation in event["violations"]:
                description = violation.get("violation_description")
                violation["theme"] = lookup.get(canonicalize_description(description)) if description else None
        bundle = prepare_summary_history(
            inspections, violations, license_number, restaurant["business_name"], as_of,
        )
        summary = self.repo.latest_summary(license_number, as_of)
        if summary:
            summary["current_source_hash"] = bundle["source_hash"]
            summary["is_stale"] = summary["source_hash"] != bundle["source_hash"]
        return {
            "restaurant": restaurant, "as_of": as_of,
            "inspections": list(reversed(selected)), "features": features,
            "summary": summary, "current_source_hash": bundle["source_hash"],
        }

    def generate_summary(self, license_number, as_of):
        if not self.client.live_enabled:
            raise RuntimeError("Configure a real LLM on the server before generating a summary.")
        restaurant, inspections, violations = self.repo.history(license_number)
        bundle = prepare_summary_history(
            inspections, violations, license_number, restaurant["business_name"], as_of,
        )
        if not bundle["inspections"]:
            raise ValueError("No inspections exist before this cutoff")
        previous = self.repo.latest_summary(license_number, as_of)
        if (previous and previous["source_hash"] == bundle["source_hash"]
                and previous.get("provider") == self.client.provider
                and previous.get("model") == self.client.model
                and previous.get("prompt_version") == SUMMARY_PROMPT_VERSION
                and previous.get("review_status") != "rejected"):
            return previous
        result = RestaurantSummarizer(self.client).summarize_bundle(bundle)
        return self.repo.save_summary(result, bundle)

    def review(self, claim_id, decision, reviewer, note=""):
        summary = self.repo.summary_for_claim(claim_id)
        license_number = summary["license_number"]
        restaurant, inspections, violations = self.repo.history(license_number)
        current = prepare_summary_history(
            inspections, violations, license_number, restaurant["business_name"], summary["as_of"],
        )
        if current["source_hash"] != summary["source_hash"]:
            raise ValueError("Source evidence changed. Generate and review a fresh summary.")
        return self.repo.review_claim(claim_id, decision, reviewer, note)

    def compare(self, train_end, validation_end, max_rows=3000):
        from compare_ml import compare_models
        train_date = parse_date(train_end, "train_end")
        validation_date = parse_date(validation_end, "validation_end")
        if train_date >= validation_date:
            raise ValueError("train_end must be before validation_end")
        tags = self.repo.tags(self.tag_version)
        if not tags:
            raise ValueError("No real tags exist for the configured model/version. Generate labels before comparing ML.")
        cases = self.repo.routine_inspections()
        partitions = defaultdict(list)
        for case in cases:
            when = parse_date(case["inspection_date"], "inspection_date")
            group = "train" if when < train_date else "validation" if when < validation_date else "test"
            partitions[group].append(case)
        selected = []
        for group in ("train", "validation", "test"):
            # Sampling depends on ID only, never target or model output.
            selected.extend(sorted(partitions[group], key=lambda r: hashlib.sha256(r["inspection_id"].encode()).hexdigest())[:max_rows // 3])
        by_license = defaultdict(list)
        for case in selected:
            by_license[case["license_number"]].append(case)
        rows = []
        for license_number, targets in by_license.items():
            _, inspections, violations = self.repo.history(license_number)
            feature_rows = build_theme_features(
                inspections, violations, tags,
                [{"prediction_id": t["inspection_id"], "license_number": license_number,
                  "feature_as_of": t["inspection_date"]} for t in targets], self.tag_version,
            )
            feature_map = {r["prediction_id"]: r for r in feature_rows}
            for target in targets:
                theme = feature_map[target["inspection_id"]]
                if theme["history_quality"]["tagged_violation_count"] == 0:
                    continue
                prior = [e for e in inspections if e["inspection_date"] < target["inspection_date"]]
                prev = prior[-1] if prior else None
                count = len(prior)
                baseline = {
                    "n_prior_inspections": count,
                    "prior_critical_total": sum(e["n_critical"] for e in prior),
                    "prior_critical_rate": sum(e["n_critical"] > 0 for e in prior) / count if count else None,
                    "prev_n_critical": prev["n_critical"] if prev else None,
                    "prev_n_violations": prev["n_violations"] if prev else None,
                    "days_since_previous": (parse_date(target["inspection_date"], "date") - parse_date(prev["inspection_date"], "date")).days if prev else None,
                    **{f"license_{cat}": int(target["license_category"] == cat) for cat in ("FS", "FT", "RF", "MFW")},
                }
                rows.append({
                    "prediction_id": target["inspection_id"], "license_number": license_number,
                    "inspection_date": target["inspection_date"], "target": int(target["n_critical"] > 0),
                    "baseline_features": baseline,
                    "theme_features": {name: theme[name] for name in MODEL_FEATURE_COLUMNS},
                })
        result = compare_models(
            rows, train_end, validation_end,
            target_definition="at least one *** violation at a routine-proxy inspection",
        )
        result["selection"] = {
            "policy": "ID-hash sample per time partition, then require at least one tagged historical observation; same rows for both models",
            "routine_candidates": len(cases), "sampled_candidates": len(selected), "evaluated_rows": len(rows),
            "tag_version": self.tag_version, "source_sha256": self.repo.metadata().get("source_sha256"),
            "time_basis": "current local source snapshot and event-date cutoff; no reconstructed knowledge-time versions",
        }
        result["experiment_id"] = self.repo.save_experiment(result)
        return result


def main():
    load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("index")
    tag_parser = sub.add_parser("tag")
    tag_scope = tag_parser.add_mutually_exclusive_group()
    tag_scope.add_argument("--limit", type=int, default=10, help="Number of untagged descriptions (default: 10)")
    tag_scope.add_argument("--all", dest="limit", action="store_const", const="all",
                           help="Tag every remaining distinct description for this model and prompt version")
    for command in ("features", "summary"):
        p = sub.add_parser(command)
        p.add_argument("--license-number", required=True)
        p.add_argument("--as-of", default=datetime.now(timezone.utc).date().isoformat())
    p = sub.add_parser("compare")
    p.add_argument("--train-end", required=True)
    p.add_argument("--validation-end", required=True)
    args = parser.parse_args()
    workflow = Workflow(Repository(args.db), args.source)
    if args.command == "index":
        result = workflow.repo.index_csv(args.source, lambda n, total, msg: print(msg) if n % 100000 == 0 else None)
    elif args.command == "tag":
        try:
            result = workflow.tag(
                args.limit, lambda n, total, msg: print(f"[{n}/{total}] {msg}", file=sys.stderr, flush=True),
            )
        except (RuntimeError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.command == "compare":
        result = workflow.compare(args.train_end, args.validation_end)
    elif args.command == "summary":
        result = workflow.generate_summary(args.license_number, args.as_of)
    else:
        result = workflow.detail(args.license_number, args.as_of)["features"]
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
