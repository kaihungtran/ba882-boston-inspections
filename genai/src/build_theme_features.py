"""Build historical theme features without a mart, LLM, BigQuery or pandas.

Input tags are result rows returned by ViolationTagger.tag_many(). Only the
explicitly selected tagging version is used. Never infer labels from keywords.
"""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path
from typing import Any, Iterable

from contracts import (
    INPUT_SCHEMA_VERSION,
    THEMES,
    as_text_id,
    canonicalize_description,
    normalize_history,
    parse_date,
    select_history,
)

FEATURE_SCHEMA_VERSION = "history_theme_features_v1"
MODEL_FEATURE_COLUMNS = tuple(
    f"theme_{theme}_{suffix}"
    for theme in THEMES
    for suffix in (
        "inspection_count_90d", "inspection_count_365d",
        "latest_inspection", "days_since_last_seen",
    )
)


def _tag_lookup(
    rows: Iterable[dict[str, Any]], tag_version: dict[str, str], allow_fixtures: bool,
) -> dict[str, tuple[str, bool]]:
    if not isinstance(tag_version, dict):
        raise ValueError("tag_version must be an object")
    for field in ("provider", "model", "prompt_version"):
        if not isinstance(tag_version.get(field), str) or not tag_version[field].strip():
            raise ValueError(f"tag_version.{field} must be a non-empty string")
    if isinstance(rows, (dict, str, bytes)) or rows is None:
        raise ValueError("tags must be an iterable of tag result objects")
    lookup: dict[str, tuple[str, bool]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Every tag result must be an object")
        if any(row.get(field) != tag_version[field] for field in ("provider", "model", "prompt_version")):
            continue
        fixture = row.get("status") == "fixture_only"
        if fixture and not allow_fixtures:
            continue
        if row.get("status") not in ("ok", "fixture_only"):
            continue
        if row.get("provider") == "mock":
            continue
        if row.get("provider") == "offline_fixture" and not (fixture and allow_fixtures):
            continue
        key = canonicalize_description(row.get("violation_description"))
        theme = row.get("theme")
        if theme not in THEMES:
            raise ValueError(f"Unsupported theme: {theme!r}")
        result = (theme, fixture)
        if key in lookup and lookup[key] != result:
            raise ValueError(f"Conflicting tag results for description: {key!r}")
        lookup[key] = result
    return lookup


def _quality(events: list[dict[str, Any]]) -> dict[str, Any]:
    n_violations = sum(len(event["violations"]) for event in events)
    n_tagged = sum(event["_tagged"] for event in events)
    return {
        "inspection_count": len(events),
        "violation_count": n_violations,
        "tagged_violation_count": n_tagged,
        "untagged_violation_count": n_violations - n_tagged,
        "tag_coverage": n_tagged / n_violations if n_violations else None,
        "complete": all(event["_themes_complete"] for event in events),
    }


def build_theme_features(
    inspections: Iterable[dict[str, Any]],
    violations: Iterable[dict[str, Any]],
    tags: Iterable[dict[str, Any]],
    prediction_rows: Iterable[dict[str, Any]],
    tag_version: dict[str, str],
    *,
    allow_fixtures: bool = False,
) -> list[dict[str, Any]]:
    """One output per requested establishment/cutoff, with no target columns.

    Dates are daily cutoffs: use inspection_date < feature_as_of. Windows are
    [D-90,D) and [D-365,D). Follow-ups stay in history.
    """
    if not isinstance(allow_fixtures, bool):
        raise ValueError("allow_fixtures must be a boolean")
    events = normalize_history(inspections, violations)
    lookup = _tag_lookup(tags, tag_version, allow_fixtures)
    for event in events:
        event["_themes"] = set()
        event["_tagged"] = 0
        event["_fixture"] = False
        for violation in event["violations"]:
            description = violation.get("violation_description")
            match = lookup.get(canonicalize_description(description)) if description and description.strip() else None
            if match is not None:
                event["_themes"].add(match[0])
                event["_tagged"] += 1
                event["_fixture"] |= match[1]
        event["_themes_complete"] = (
            event["violations_complete"] and event["_tagged"] == len(event["violations"])
        )

    if isinstance(prediction_rows, (dict, str, bytes)) or prediction_rows is None:
        raise ValueError("prediction_rows must be an iterable of objects")
    predictions: dict[str, dict[str, str]] = {}
    for source in prediction_rows:
        if not isinstance(source, dict):
            raise ValueError("Every prediction row must be an object")
        row = {
            "prediction_id": as_text_id(source.get("prediction_id"), "prediction_id"),
            "license_number": as_text_id(source.get("license_number"), "license_number"),
            "feature_as_of": parse_date(source.get("feature_as_of"), "feature_as_of").isoformat(),
        }
        if row["prediction_id"] in predictions:
            raise ValueError(f"Duplicate prediction_id: {row['prediction_id']}")
        predictions[row["prediction_id"]] = row

    output = []
    for prediction in sorted(predictions.values(), key=lambda row: row["prediction_id"]):
        cutoff = parse_date(prediction["feature_as_of"], "feature_as_of")
        history = select_history(events, prediction["license_number"], prediction["feature_as_of"])
        quality = _quality(history)
        latest = history[-1] if history else None
        windows = {
            days: [event for event in history
                   if parse_date(event["inspection_date"], "inspection_date") >= cutoff - timedelta(days=days)]
            for days in (90, 365)
        }
        row: dict[str, Any] = {
            **prediction,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "tag_version": dict(tag_version),
            "time_basis": "inspection_date_only",
            "uses_fixture_tags": any(event["_fixture"] for event in history),
            "has_inspection_history": bool(history),
            "history_quality": quality,
            "window_quality": {str(days): _quality(window) for days, window in windows.items()},
        }
        for theme in THEMES:
            matches = [event for event in history if theme in event["_themes"]]
            prefix = f"theme_{theme}"
            row[f"{prefix}_prior_inspection_count"] = len(matches) if quality["complete"] else None
            row[f"{prefix}_observed_prior_inspection_count"] = len(matches)
            for days, window in windows.items():
                window_quality = row["window_quality"][str(days)]
                count = sum(theme in event["_themes"] for event in window)
                row[f"{prefix}_inspection_count_{days}d"] = count if window_quality["complete"] else None
            row[f"{prefix}_latest_inspection"] = (
                None if latest is None else
                True if theme in latest["_themes"] else
                False if latest["_themes_complete"] else None
            )
            last_match = matches[-1] if matches else None
            # An unclassified later visit could contain a more recent occurrence.
            uncertain_later = last_match is not None and any(
                not event["_themes_complete"] and event["inspection_date"] > last_match["inspection_date"]
                for event in history
            )
            row[f"{prefix}_days_since_last_seen"] = (
                (cutoff - parse_date(last_match["inspection_date"], "inspection_date")).days
                if last_match is not None and not uncertain_later else None
            )
        output.append(row)
    return output


def build_from_payload(payload: dict[str, Any], *, allow_fixtures: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("schema_version") != INPUT_SCHEMA_VERSION:
        raise ValueError(f"Expected schema_version={INPUT_SCHEMA_VERSION}")
    results = build_theme_features(
        inspections=payload["inspections"], violations=payload["violations"],
        tags=payload["tags"], prediction_rows=payload["prediction_rows"],
        tag_version=payload["tag_version"], allow_fixtures=allow_fixtures,
    )
    return {
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "model_feature_columns": list(MODEL_FEATURE_COLUMNS),
        "rows": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--allow-fixtures", action="store_true", help="Allow explicitly marked demo tags")
    args = parser.parse_args()
    payload = json.loads(args.input.read_text(encoding="utf-8"))
    result = build_from_payload(payload, allow_fixtures=args.allow_fixtures)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(result['rows'])} feature rows to {args.output}")


if __name__ == "__main__":
    main()
