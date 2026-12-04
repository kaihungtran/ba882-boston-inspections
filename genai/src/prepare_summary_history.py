"""Prepare a restaurant's traceable inspection evidence without calling a model.

The summarizer uses this same bundle for its prompt and evidence validation.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from contracts import as_text_id, normalize_history, parse_date, select_history

SCHEMA_VERSION = "summary_evidence_v1"

_VIOLATION_TEXT_FIELDS = (
    "violation_description",
    "inspector_comments",
    "violation_status",
    "violation_level",
    "fda_severity",
    "violation_code",
    "violation_code_system",
    "violation_at",
)


def evidence_hash(bundle: dict[str, Any]) -> str:
    evidence = {key: value for key, value in bundle.items() if key != "source_hash"}
    serialized = json.dumps(
        evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _optional_text(value: Any, field: str) -> str | None:
    """Keep source wording; do not interpret or combine comments or statuses."""
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string or None")
    return value


def _violation_evidence(row: dict[str, Any]) -> dict[str, Any]:
    evidence = {
        "violation_id": as_text_id(row.get("violation_id"), "violation_id"),
        "inspection_id": as_text_id(row.get("inspection_id"), "inspection_id"),
    }
    for field in _VIOLATION_TEXT_FIELDS:
        evidence[field] = _optional_text(row.get(field), field)
    source_row_id = row.get("source_row_id")
    evidence["source_row_id"] = (
        None if source_row_id is None else as_text_id(source_row_id, "source_row_id")
    )
    return evidence


def _inspection_evidence(event: dict[str, Any]) -> dict[str, Any]:
    result_fail = event.get("result_fail")
    if result_fail is not None and not isinstance(result_fail, bool):
        raise ValueError("result_fail must be a boolean or None")
    violations = [
        _violation_evidence(row) for row in event["violations"]
    ]
    # Distinct IDs remain separate even when the descriptions are identical.
    violations.sort(key=lambda row: row["violation_id"])
    return {
        "inspection_id": event["inspection_id"],
        "license_number": event["license_number"],
        "inspection_date": event["inspection_date"],
        "result_code": _optional_text(event.get("result_code"), "result_code"),
        "result_fail": result_fail,
        "violations_complete": event["violations_complete"],
        "violations": violations,
    }


def prepare_summary_history(
    inspections: Iterable[dict[str, Any]],
    violations: Iterable[dict[str, Any]],
    license_number: str,
    restaurant_name: str,
    as_of: str,
    max_inspections: int = 5,
) -> dict[str, Any]:
    """Return recent evidence for one restaurant with a reproducible fingerprint.

    The cutoff is exclusive: inspection_date must be strictly before as_of.
    Output inspections are chronological; only the latest N eligible events are
    selected. An explicit inspection ledger preserves complete zero-violation
    visits independently of the violation rows. Source statuses are evidence,
    not inferred remediation conclusions.

    There are no LLM, database, file-writing or scheduling side effects. The
    hash covers the returned package before source_hash is added, including
    comments, statuses, completeness and selection metadata. It does not claim
    to identify changes to source fields omitted from this evidence contract.
    """
    if isinstance(max_inspections, bool) or not isinstance(max_inspections, int):
        raise ValueError("max_inspections must be a positive integer")
    if max_inspections < 1:
        raise ValueError("max_inspections must be a positive integer")
    license_number = as_text_id(license_number, "license_number")
    if not isinstance(restaurant_name, str) or not restaurant_name.strip():
        raise ValueError("restaurant_name must be a non-empty string")
    cutoff = parse_date(as_of, "as_of").isoformat()
    events = normalize_history(inspections, violations)
    eligible = select_history(events, license_number, cutoff)
    selected = eligible[-max_inspections:]
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "license_number": license_number,
        "restaurant_name": restaurant_name.strip(),
        "as_of": cutoff,
        "status": "ready_for_generation" if selected else "no_inspections",
        "selection": {
            "max_inspections": max_inspections,
            "eligible_inspections": len(eligible),
            "selected_inspections": len(selected),
            "older_inspections_omitted": len(eligible) - len(selected),
        },
        "inspections": [_inspection_evidence(event) for event in selected],
    }
    bundle["source_hash"] = evidence_hash(bundle)
    return bundle
