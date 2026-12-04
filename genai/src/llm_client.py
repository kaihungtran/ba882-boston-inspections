"""Small JSON-only client. Credentials stay in server-side environment variables.

Gemini REST contract: https://ai.google.dev/api/generate-content
Mock mode never invents a classification or summary.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class ProviderUnavailable(RuntimeError):
    """A provider-wide error that should stop a batch after request retries."""


def _quota_retry_delay(error):
    seconds = (error.headers or {}).get("Retry-After", "").strip()
    if seconds.isdigit():
        return float(seconds)
    try:
        details = json.loads(error.read(32768))["error"]["details"]
    except (ValueError, TypeError, KeyError):
        return 0
    if isinstance(details, list):
        for detail in details:
            if isinstance(detail, dict) and detail.get("@type") == "type.googleapis.com/google.rpc.RetryInfo":
                delay = detail.get("retryDelay")
                if isinstance(delay, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?s", delay):
                    return float(delay[:-1])
    return 0


def load_response_cache(path: Path | None) -> dict:
    """Load the optional JSON cache used when a generator runs on its own."""
    if path is None or not path.exists():
        return {}
    cache = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cache, dict):
        raise ValueError("Response cache must be a JSON object")
    return cache


def save_response_cache(path: Path | None, cache: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class LLMClient:
    def __init__(self, provider=None, model=None, *, timeout=90, max_attempts=3):
        self.provider = provider or os.getenv("LLM_PROVIDER", "mock")
        if self.provider not in ("mock", "gemini"):
            raise ValueError("LLM_PROVIDER must be mock or gemini")
        self.model = model or os.getenv("LLM_MODEL", "") or ("no-model" if self.provider == "mock" else "")
        if self.provider == "gemini" and self.model and not re.fullmatch(r"[A-Za-z0-9._-]+", self.model):
            raise ValueError("LLM_MODEL must be a plain model identifier")
        self.timeout = timeout
        self.max_attempts = max_attempts

    @property
    def live_enabled(self):
        return (
            self.provider == "gemini" and bool(self.model)
            and bool(os.getenv("GEMINI_API_KEY"))
            and os.getenv("ALLOW_LIVE_LLM_CALLS") == "1"
        )

    def public_status(self):
        return {
            "provider": self.provider, "model": self.model,
            "live_enabled": self.live_enabled,
            "key_configured": bool(os.getenv("GEMINI_API_KEY")),
        }

    def generate_json(self, system_prompt, user_prompt, max_output_tokens=1024):
        if not self.live_enabled:
            raise RuntimeError("Live LLM is not configured. Set provider, model, API key and ALLOW_LIVE_LLM_CALLS=1 on the server.")
        if not isinstance(system_prompt, str) or not isinstance(user_prompt, str):
            raise ValueError("Prompts must be strings")
        if len(system_prompt) + len(user_prompt) > 180_000:
            raise ValueError("Evidence exceeds the local request limit; select fewer inspections without silently truncating facts.")
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "maxOutputTokens": max_output_tokens,
            },
        }
        request = Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]},
            method="POST",
        )
        for attempt in range(self.max_attempts):
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    body = json.loads(response.read())
                candidates = body.get("candidates") or []
                if not candidates:
                    raise RuntimeError("The model returned no candidate; review provider feedback.")
                candidate = candidates[0]
                if candidate.get("finishReason") not in (None, "STOP"):
                    reason = candidate.get("finishReason")
                    safe_reason = reason if reason in (
                        "MAX_TOKENS", "SAFETY", "RECITATION", "BLOCKLIST",
                        "PROHIBITED_CONTENT", "SPII", "OTHER",
                    ) else "UNKNOWN"
                    raise RuntimeError(f"Model response was incomplete: {safe_reason}")
                text = "".join(
                    part.get("text", "") for part in candidate.get("content", {}).get("parts", [])
                    if not part.get("thought")
                )
                result = json.loads(text)
                if not isinstance(result, dict):
                    raise ValueError("Expected a JSON object from the model")
                return result
            except HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_attempts:
                    delay = min(2 ** attempt, 8)
                    if exc.code == 429:
                        delay = max(delay, _quota_retry_delay(exc))
                    if delay <= self.timeout:
                        time.sleep(delay)
                        continue
                # Do not include request headers, API keys or arbitrary provider bodies.
                if exc.code == 429:
                    raise ProviderUnavailable("LLM provider HTTP error 429 (rate limit or quota reached)") from None
                if exc.code in (401, 403, 404) or exc.code >= 500:
                    raise ProviderUnavailable(f"LLM provider HTTP error {exc.code}") from None
                raise RuntimeError(f"LLM provider HTTP error {exc.code}") from None
            except (URLError, TimeoutError):
                if attempt + 1 < self.max_attempts:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise ProviderUnavailable("LLM network request failed or timed out") from None
        raise RuntimeError("LLM request did not complete")


class VertexLLMClient:
    """Google GenAI SDK adapter (as in the course notebooks).

    Uses Application Default Credentials. The original JSON validators in the
    tagging and summary modules remain authoritative.
    """

    provider = "vertex"

    def __init__(self, task=None, *, max_attempts=3):
        self.task = task
        self.model = os.getenv("LLM_MODEL", "").strip()
        if self.model and not re.fullmatch(r"[A-Za-z0-9._/@-]+", self.model):
            raise ValueError("LLM_MODEL must be a plain model identifier")
        self.project = os.getenv("GCP_PROJECT_ID", "").strip()
        self.location = os.getenv("GENAI_LOCATION", "global").strip() or "global"
        self.max_attempts = max_attempts
        self._client = None

    @property
    def live_enabled(self):
        return bool(self.model and self.project) and os.getenv("ALLOW_LIVE_LLM_CALLS") == "1"

    def public_status(self):
        # Same shape as LLMClient.public_status() so the local explorer can use either client.
        return {
            "provider": self.provider, "model": self.model,
            "live_enabled": self.live_enabled,
            "key_configured": bool(self.project),
        }

    def generate_json(self, system_prompt, user_prompt, max_output_tokens=1024):
        from google import genai
        from google.genai import errors, types

        if not self.live_enabled:
            raise RuntimeError("Live LLM calls require LLM_MODEL, GCP_PROJECT_ID and ALLOW_LIVE_LLM_CALLS=1")
        if not isinstance(system_prompt, str) or not isinstance(user_prompt, str):
            raise ValueError("Prompts must be strings")
        if len(system_prompt) + len(user_prompt) > 180_000:
            raise ValueError("Evidence exceeds the request limit")
        if self._client is None:
            self._client = genai.Client(vertexai=True, project=self.project, location=self.location)
        for attempt in range(self.max_attempts):
            try:
                result = self._client.models.generate_content(
                    model=self.model, contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt, response_mime_type="application/json",
                        max_output_tokens=max_output_tokens, temperature=0,
                        response_schema=structured_schema(self.task),
                    ),
                )
            except errors.APIError as exc:
                code = getattr(exc, "code", None)
                if code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_attempts:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                # Provider-wide problems stop a batch; a single bad request does not.
                if code in (401, 403, 404, 429) or (isinstance(code, int) and code >= 500):
                    raise ProviderUnavailable(f"LLM provider HTTP error {code}") from None
                raise RuntimeError(f"LLM provider HTTP error {code}") from None
            candidates = result.candidates or []
            reason = getattr(candidates[0], "finish_reason", None) if candidates else None
            reason = getattr(reason, "name", reason)
            if reason not in (None, "STOP", "FINISH_REASON_UNSPECIFIED"):
                raise RuntimeError(f"Model response was incomplete: {reason}")
            if not result.text:
                raise RuntimeError("The model returned no text; review provider feedback.")
            data = json.loads(result.text)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object from the model")
            return data
        raise ProviderUnavailable("LLM request did not complete")


def configured_client(task=None):
    """Select the deployed SDK or the existing REST adapter."""
    if os.getenv("LLM_PROVIDER") == "vertex":
        return VertexLLMClient(task)
    return LLMClient()


def structured_schema(task):
    """SDK response shape; semantic and exact-field checks remain in the original modules."""
    from typing import Literal

    from pydantic import BaseModel

    if task == "tagging":
        class TagResult(BaseModel):
            theme: Literal["temperature_control", "pest_control", "personal_hygiene", "cleanliness", "facilities", "other"]
            reason: str

        return TagResult
    if task == "summary":
        class Evidence(BaseModel):
            inspection_id: str
            violation_id: str | None
            field: Literal["inspection_date", "result_code", "violation_description", "inspector_comments", "violation_status", "violation_level", "fda_severity", "violation_code"]
            quote: str

        class Claim(BaseModel):
            text: str
            evidence: list[Evidence]

        class SummaryResult(BaseModel):
            claims: list[Claim]

        return SummaryResult
    return None
