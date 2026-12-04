"""Generate reviewable claims from the shared, traceable summary evidence bundle.

Validation checks evidence identity and exact source quotations. It does not
prove that the model's prose follows from those quotations: every generated
summary remains pending human review, including when returned from cache.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from contracts import as_text_id, parse_date
from llm_client import LLMClient, load_response_cache, save_response_cache
from prepare_summary_history import SCHEMA_VERSION, evidence_hash

PROMPT_VERSION = "restaurant_summary_claims_v3"
MAX_SUMMARY_CHARACTERS = 700
INSPECTION_FIELDS = frozenset({"inspection_date", "result_code"})
VIOLATION_FIELDS = frozenset({
    "violation_description", "inspector_comments", "violation_status",
    "violation_level", "fda_severity", "violation_code",
})

SYSTEM_PROMPT = (Path(__file__).resolve().parents[1] / "prompts" / "restaurant_summary_claims_v3.txt").read_text(encoding="utf-8").strip()


def _nonblank(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _validate_bundle(bundle: Any) -> dict[str, dict[str, Any]]:
    """Validate the shared bundle and index its identity-preserving evidence."""
    if not isinstance(bundle, dict) or bundle.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Expected schema_version={SCHEMA_VERSION}")
    license_number = as_text_id(bundle.get("license_number"), "license_number")
    _nonblank(bundle.get("restaurant_name"), "restaurant_name")
    cutoff = parse_date(bundle.get("as_of"), "as_of")
    history = bundle.get("inspections")
    if not isinstance(history, list):
        raise ValueError("Summary evidence inspections must be a list")
    index: dict[str, dict[str, Any]] = {}
    violation_ids: set[str] = set()
    for inspection in history:
        if not isinstance(inspection, dict):
            raise ValueError("Each evidence inspection must be an object")
        inspection_id = _nonblank(inspection.get("inspection_id"), "inspection_id")
        if inspection_id in index:
            raise ValueError(f"Duplicate evidence inspection_id: {inspection_id}")
        if inspection.get("license_number") != license_number:
            raise ValueError("Evidence inspection belongs to a different establishment")
        if parse_date(inspection.get("inspection_date"), "inspection_date") >= cutoff:
            raise ValueError("Summary evidence must precede as_of")
        for field in INSPECTION_FIELDS:
            if inspection.get(field) is not None and not isinstance(inspection[field], str):
                raise ValueError(f"{field} must be a string or null")
        violations = inspection.get("violations")
        if not isinstance(violations, list):
            raise ValueError("Evidence violations must be a list")
        for violation in violations:
            if not isinstance(violation, dict):
                raise ValueError("Each evidence violation must be an object")
            violation_id = _nonblank(violation.get("violation_id"), "violation_id")
            if violation_id in violation_ids:
                raise ValueError(f"Duplicate evidence violation_id: {violation_id}")
            violation_ids.add(violation_id)
            if violation.get("inspection_id") != inspection_id:
                raise ValueError("Evidence violation is linked to the wrong inspection")
            for field in VIOLATION_FIELDS:
                if violation.get(field) is not None and not isinstance(violation[field], str):
                    raise ValueError(f"{field} must be a string or null")
        index[inspection_id] = inspection
    if bundle.get("source_hash") != evidence_hash(bundle):
        raise ValueError("Summary source_hash does not match the evidence bundle")
    return index


def build_summary_prompt(bundle: dict[str, Any]) -> str:
    _validate_bundle(bundle)
    return "Summarize only this inspection evidence bundle:\n" + json.dumps(
        bundle, ensure_ascii=False, sort_keys=True, allow_nan=False,
    )


def validate_summary_result(response: Any, bundle: dict[str, Any]) -> dict[str, Any]:
    """Check structure, source links and quotes; human review checks meaning."""
    inspections = _validate_bundle(bundle)
    if not isinstance(response, dict) or set(response) != {"claims"}:
        raise ValueError("Summary response must contain exactly claims")
    claims = response["claims"]
    if not isinstance(claims, list) or not claims:
        raise ValueError("Summary claims must be a non-empty list")
    cleaned_claims, cited_ids = [], []
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {"text", "evidence"}:
            raise ValueError("Each claim must contain exactly text and evidence")
        text = " ".join(_nonblank(claim["text"], "claim text").split())
        references = claim["evidence"]
        if not isinstance(references, list) or not references:
            raise ValueError("Every claim must contain at least one evidence reference")
        clean_evidence = []
        for reference in references:
            if not isinstance(reference, dict) or set(reference) != {
                "inspection_id", "violation_id", "field", "quote",
            }:
                raise ValueError("Evidence must contain inspection_id, violation_id, field and quote")
            inspection_id = _nonblank(reference["inspection_id"], "evidence inspection_id")
            if inspection_id not in inspections:
                raise ValueError(f"Unknown evidence inspection_id: {inspection_id}")
            inspection = inspections[inspection_id]
            field = reference["field"]
            if not isinstance(field, str) or field not in INSPECTION_FIELDS | VIOLATION_FIELDS:
                raise ValueError(f"Unsupported evidence field: {field!r}")
            violation_id = reference["violation_id"]
            if field in INSPECTION_FIELDS:
                if violation_id is not None:
                    raise ValueError("Inspection-level evidence must have violation_id=null")
                source = inspection.get(field)
            else:
                violation_id = _nonblank(violation_id, "evidence violation_id")
                violation = next((row for row in inspection["violations"]
                                  if row["violation_id"] == violation_id), None)
                if violation is None:
                    raise ValueError("Evidence violation_id does not belong to this inspection")
                source = violation.get(field)
            quote = _nonblank(reference["quote"], "evidence quote")
            if not isinstance(source, str) or quote not in source:
                raise ValueError("Evidence quote is not an exact substring of its source field")
            clean_evidence.append({
                "inspection_id": inspection_id, "violation_id": violation_id,
                "field": field, "quote": quote,
            })
            if inspection_id not in cited_ids:
                cited_ids.append(inspection_id)
        cleaned_claims.append({"text": text, "evidence": clean_evidence})
    summary = " ".join(claim["text"] for claim in cleaned_claims)
    if len(summary) > MAX_SUMMARY_CHARACTERS:
        raise ValueError("Summary exceeds the character limit")
    return {"summary": summary, "claims": cleaned_claims, "cited_inspection_ids": cited_ids}


def validate_generated_summary_result(response: Any, bundle: dict[str, Any]) -> dict[str, Any]:
    """Enforce the v3 evidence contract on new drafts and their response cache.

    The structural validator stays usable for earlier saved drafts. These
    limited output constraints reject known citation gaps, not all possible
    unsupported paraphrases; every accepted draft still needs human review.
    """
    result = validate_summary_result(response, bundle)
    if len(result["claims"]) > 3 or len(result["summary"].split()) > 90:
        raise ValueError("Summary exceeds the claim or word limit")
    inspections = {row["inspection_id"]: row for row in bundle["inspections"]}
    for claim in result["claims"]:
        text, references = claim["text"], claim["evidence"]
        groups: dict[str, list[dict[str, Any]]] = {}
        unquoted = text
        for reference in references:
            groups.setdefault(reference["inspection_id"], []).append(reference)
            for left, right in (('"', '"'), ("“", "”"), ("'", "'"), ("‘", "’")):
                unquoted = unquoted.replace(left + reference["quote"] + right, "")
        date_only = all(ref["field"] == "inspection_date" for ref in references)
        if date_only:
            if len(groups) != 1:
                raise ValueError("A date-only claim must describe one inspection")
            inspection = inspections[next(iter(groups))]
            day = inspection["inspection_date"]
            calendar = f"An inspection is recorded on {day}."
            zero_rows = f"The complete loaded record for {day} contains no violation rows."
            if text == zero_rows:
                if inspection.get("violations_complete") is not True or inspection["violations"]:
                    raise ValueError("Zero-row claims require a complete empty inspection record")
            elif text != calendar:
                raise ValueError("Dates alone cannot support inspection outcomes or findings")
            continue
        if any(all(ref["field"] == "inspection_date" for ref in refs) for refs in groups.values()):
            raise ValueError("Each inspection in a substantive claim needs non-date evidence")
        result_refs = [ref for ref in references if ref["field"] == "result_code"]
        for reference in result_refs:
            code = inspections[reference["inspection_id"]].get("result_code")
            if reference["quote"] != code or code not in text:
                raise ValueError("Inspection outcomes must quote and state the complete source result_code")
        supported_codes = {ref["quote"] for ref in result_refs}
        if set(re.findall(r"\bHE_[A-Za-z0-9_]+\b", unquoted)) - supported_codes:
            raise ValueError("An inspection result code lacks its corresponding source evidence")
        outcome_word = r"\b(?:failed|passed|failing|passing)\b"
        outcome_phrase = (r"\b(?:failed|passed|failing|passing)\s+inspections?\b"
                          r"|\binspections?\s+(?:(?:was|were|had|has)\s+)?(?:failed|passed)\b")
        if ((result_refs and re.search(outcome_word, unquoted, re.IGNORECASE))
                or re.search(outcome_phrase, unquoted, re.IGNORECASE)):
            raise ValueError("State the source inspection result_code instead of inferring pass/fail")
        supported_dates = {inspections[identifier]["inspection_date"] for identifier in groups}
        for reference in references:
            supported_dates.update(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", reference["quote"]))
        if set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text)) - supported_dates:
            raise ValueError("A date in the claim lacks corresponding inspection or quoted evidence")
    return result


class RestaurantSummarizer:
    """Generate claims for a prepared bundle, with optional versioned JSON cache."""

    def __init__(self, client: Any | None = None, cache_path: str | Path | None = None):
        self.client = client if client is not None else LLMClient(provider="mock")
        self.provider = str(self.client.provider)
        self.model = str(self.client.model)
        self.cache_path = Path(cache_path).expanduser() if cache_path else None
        self._cache = load_response_cache(self.cache_path)
        self.api_requests_this_run = 0

    def summarize_bundle(self, bundle: dict[str, Any]) -> dict[str, Any]:
        _validate_bundle(bundle)
        history = bundle["inspections"]
        metadata = {
            "license_number": bundle["license_number"], "restaurant_name": bundle["restaurant_name"],
            "provider": self.provider, "model": self.model, "prompt_version": PROMPT_VERSION,
            "source_hash": bundle["source_hash"], "inspections_used": len(history),
            "latest_inspection_date": max((row["inspection_date"] for row in history), default=None),
            "review_status": "pending",
        }
        empty = {"summary": None, "claims": [], "cited_inspection_ids": [], "cache_hit": False}
        if not history:
            return {**metadata, **empty, "status": "no_inspections"}
        if self.provider == "mock":
            return {**metadata, **empty, "status": "mock_no_summary"}
        key = hashlib.sha256(json.dumps(
            [bundle["source_hash"], self.provider, self.model, PROMPT_VERSION,
             hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()],
            ensure_ascii=False,
        ).encode("utf-8")).hexdigest()
        cached = False
        if key in self._cache:
            try:
                result = validate_generated_summary_result(self._cache[key], bundle)
            except ValueError:
                del self._cache[key]
            else:
                cached = True
        if not cached:
            self.api_requests_this_run += 1
            response = self.client.generate_json(
                system_prompt=SYSTEM_PROMPT, user_prompt=build_summary_prompt(bundle),
                max_output_tokens=1200,
            )
            result = validate_generated_summary_result(response, bundle)
            self._cache[key] = {"claims": result["claims"]}
            save_response_cache(self.cache_path, self._cache)
        return {
            **metadata, **result, "cache_hit": cached,
            "status": "fixture_only" if self.provider == "offline_fixture" else "ok",
        }
