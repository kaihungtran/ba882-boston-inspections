"""Local, mart-independent input contracts. No model or warehouse dependencies."""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable

THEMES = (
    "temperature_control", "pest_control", "personal_hygiene",
    "cleanliness", "facilities", "other",
)
INPUT_SCHEMA_VERSION = "genai_history_input_v1"


def as_text_id(value: Any, field: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{field} must be a non-empty string or integer ID")
    result = str(value).strip()
    if not result:
        raise ValueError(f"{field} must be non-empty")
    return result


def parse_date(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO date: YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {field}: {value!r}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must use YYYY-MM-DD")
    return parsed


def canonicalize_description(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("violation_description must be a non-empty string")
    # Same text equivalence rule as the supplied tag_violations.py.
    return " ".join(value.split()).casefold()


def _records(value: Iterable[dict[str, Any]], field: str) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes, dict)) or value is None:
        raise ValueError(f"{field} must be an iterable of objects")
    result = list(value)
    if not all(isinstance(row, dict) for row in result):
        raise ValueError(f"Every {field} row must be an object")
    return result


def normalize_history(
    inspections: Iterable[dict[str, Any]],
    violations: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Join a complete inspection ledger to separately identified observations.

    Repeated identical IDs are idempotent; conflicting versions fail closed.
    A missing violations_complete flag means unknown, never "no violations".
    Source-row revisions must be resolved by the future mart adapter.
    """
    events: dict[str, dict[str, Any]] = {}
    license_days: dict[tuple[str, str], str] = {}
    for source in _records(inspections, "inspections"):
        if "violations" in source:
            raise ValueError("Pass violation details separately, not inside the inspection ledger")
        row = dict(source)
        row["inspection_id"] = as_text_id(row.get("inspection_id"), "inspection_id")
        row["license_number"] = as_text_id(row.get("license_number"), "license_number")
        row["inspection_date"] = parse_date(row.get("inspection_date"), "inspection_date").isoformat()
        complete = row.get("violations_complete", False)
        if not isinstance(complete, bool):
            raise ValueError("violations_complete must be a boolean")
        row["violations_complete"] = complete
        row["violations"] = []
        daily_key = (row["license_number"], row["inspection_date"])
        existing_id = license_days.get(daily_key)
        if existing_id is not None and existing_id != row["inspection_id"]:
            raise ValueError("Daily contract requires one inspection per license/date; resolve event grain first")
        license_days[daily_key] = row["inspection_id"]
        previous = events.get(row["inspection_id"])
        if previous is not None and previous != row:
            raise ValueError(f"Conflicting inspection_id: {row['inspection_id']}")
        events[row["inspection_id"]] = row

    observations: dict[str, dict[str, Any]] = {}
    for source in _records(violations, "violations"):
        row = dict(source)
        for field in ("violation_id", "inspection_id", "license_number"):
            row[field] = as_text_id(row.get(field), field)
        event = events.get(row["inspection_id"])
        if event is None:
            raise ValueError(f"Unknown inspection_id: {row['inspection_id']}")
        if row["license_number"] != event["license_number"]:
            raise ValueError("Violation and inspection belong to different establishments")
        if "inspection_date" in row:
            observed_date = parse_date(row["inspection_date"], "violation inspection_date")
            if observed_date.isoformat() != event["inspection_date"]:
                raise ValueError("Violation inspection_date conflicts with its inspection")
        for field in (
            "violation_description", "inspector_comments", "violation_status",
            "violation_level", "fda_severity", "violation_code",
        ):
            value = row.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{field} must be a string or null")
        previous = observations.get(row["violation_id"])
        if previous is not None and previous != row:
            raise ValueError(f"Conflicting violation_id: {row['violation_id']}; resolve revisions first")
        observations[row["violation_id"]] = row
    for row in observations.values():
        events[row["inspection_id"]]["violations"].append(row)
    for event in events.values():
        event["violations"].sort(key=lambda row: row["violation_id"])
    return sorted(
        events.values(),
        key=lambda row: (row["license_number"], row["inspection_date"], row["inspection_id"]),
    )


def select_history(
    events: Iterable[dict[str, Any]], license_number: str, as_of: str,
) -> list[dict[str, Any]]:
    license_number = as_text_id(license_number, "license_number")
    cutoff = parse_date(as_of, "as_of")
    return sorted(
        [
            event for event in events
            if event["license_number"] == license_number
            and parse_date(event["inspection_date"], "inspection_date") < cutoff
        ],
        key=lambda row: (row["inspection_date"], row["inspection_id"]),
    )
