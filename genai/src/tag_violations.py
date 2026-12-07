"""Classify distinct violation descriptions with a validated, versioned cache.

The default mock client produces no classification. Offline examples and
scripted model responses belong in tests, never in the generation pipeline.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

from contracts import THEMES, canonicalize_description
from llm_client import LLMClient, load_response_cache, save_response_cache

PROMPT_DIR = Path(__file__).resolve().parents[1] / "prompts"

# Active prompt: the version string is part of every cache key and output row.
# v2 follows tag_labeling_guide.md (decisions of 2026-12-02). Never edit a prompt or
# its overrides after tags exist under that version; add a new version instead (the
# local SQLite tag store keys on the version string, not on the prompt hash).
PROMPT_VERSION = "tagging_v2"


def load_prompt(version: str) -> str:
    return (PROMPT_DIR / f"{version}.txt").read_text(encoding="utf-8").strip()


def _overrides_path(version: str) -> Path:
    return PROMPT_DIR / f"{version}_overrides.csv"


def load_overrides(version: str) -> dict[str, dict[str, str]]:
    """Fixed themes for titles whose meaning the text cannot convey (see the guide).

    Keyed by normalized description; each entry carries its evidence. Optional per version.
    """
    path = _overrides_path(version)
    if not path.exists():
        return {}
    result: dict[str, dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = canonicalize_description(row["violation_description"])
            if key != row["description_key"] or key in result:
                raise ValueError(f"{path.name}: bad or duplicate description_key {row['description_key']!r}")
            if row["theme"] not in THEMES or not row["evidence"].strip():
                raise ValueError(f"{path.name}: {key!r} needs an allowed theme and evidence")
            result[key] = {"theme": row["theme"], "evidence": row["evidence"].strip(),
                           "violation_code": row.get("violation_code", "")}
    return result


def tagging_spec_sha256(version: str) -> str:
    """Fingerprint of everything that decides a tag: the prompt, plus overrides if any.

    Without an overrides file this equals the plain prompt hash used before.
    """
    text = load_prompt(version)
    path = _overrides_path(version)
    if path.exists():
        text += "\n\n" + path.read_text(encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


SYSTEM_PROMPT = load_prompt(PROMPT_VERSION)
OVERRIDES = load_overrides(PROMPT_VERSION)
PROMPT_SHA256 = tagging_spec_sha256(PROMPT_VERSION)


def build_tagging_prompt(description: str) -> str:
    canonicalize_description(description)
    return "Classify this violation description:\n" + json.dumps(
        {"violation_description": " ".join(description.split())}, ensure_ascii=False,
    )


def validate_tagging_result(data: Any) -> dict[str, str]:
    if not isinstance(data, dict) or set(data) != {"theme", "reason"}:
        raise ValueError("Tagging response must contain exactly theme and reason")
    theme, reason = data["theme"], data["reason"]
    if not isinstance(theme, str) or theme not in THEMES:
        raise ValueError(f"Unsupported theme: {theme!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Tagging reason must be a non-empty string")
    return {"theme": theme, "reason": reason.strip()}


class ViolationTagger:
    """Tag one description or a batch; optionally persist the response cache."""

    def __init__(self, client: Any | None = None, cache_path: str | Path | None = None,
                 overrides: dict[str, dict[str, str]] | None = None):
        self.client = client if client is not None else LLMClient(provider="mock")
        self.overrides = OVERRIDES if overrides is None else overrides
        self.provider = str(self.client.provider)
        self.model = str(self.client.model)
        self.cache_path = Path(cache_path).expanduser() if cache_path else None
        self._cache: dict[str, dict[str, str]] = {}
        for key, record in load_response_cache(self.cache_path).items():
            try:
                self._cache[key] = validate_tagging_result(record)
            except ValueError:
                continue
        self.api_requests_this_run = 0

    def _cache_key(self, description: str) -> str:
        fingerprint = json.dumps(
            [self.provider, self.model, PROMPT_VERSION, PROMPT_SHA256, canonicalize_description(description)],
            ensure_ascii=False,
        )
        return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()

    def tag_one(self, description: str) -> dict[str, Any]:
        canonicalize_description(description)
        base: dict[str, Any] = {
            "violation_description": description.strip(), "provider": self.provider,
            "model": self.model, "prompt_version": PROMPT_VERSION,
        }
        if self.provider == "mock":
            return {
                **base, "theme": None, "reason": None,
                "status": "mock_no_prediction", "cache_hit": False,
            }
        override = self.overrides.get(canonicalize_description(description))
        if override:
            # A fixed, evidence-backed theme: no model call is made for these titles.
            return {
                **base, "theme": override["theme"],
                "reason": f"Fixed override ({PROMPT_VERSION}_overrides.csv): {override['evidence']}",
                "status": "fixture_only" if self.provider == "offline_fixture" else "ok",
                "cache_hit": False, "source": "override",
            }
        key = self._cache_key(description)
        cached = key in self._cache
        if not cached:
            self.api_requests_this_run += 1
            self._cache[key] = validate_tagging_result(self.client.generate_json(
                system_prompt=SYSTEM_PROMPT, user_prompt=build_tagging_prompt(description),
                max_output_tokens=256,
            ))
            save_response_cache(self.cache_path, self._cache)
        return {
            **base, **self._cache[key],
            "status": "fixture_only" if self.provider == "offline_fixture" else "ok",
            "cache_hit": cached,
        }

    def tag_many(self, descriptions: Iterable[str]) -> list[dict[str, Any]]:
        if isinstance(descriptions, (str, bytes, dict)) or descriptions is None:
            raise ValueError("descriptions must be an iterable of strings")
        return [self.tag_one(description) for description in descriptions]
