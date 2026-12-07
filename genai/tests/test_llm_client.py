"""Exercise the Gemini REST adapter with mocked HTTP only; no live requests."""

import io
import json
import os
import sys
import traceback
import unittest
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_client import LLMClient, ProviderUnavailable

SECRET = "unit-test-only-secret-never-a-real-key"
MODEL = "test-model-v1"
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"


def response_body(value, *, finish_reason="STOP"):
    return {
        "candidates": [{
            "finishReason": finish_reason,
            "content": {"parts": [{"text": json.dumps(value)}]},
        }],
    }


def http_response(body):
    return io.BytesIO(json.dumps(body).encode("utf-8"))


def http_error(code):
    return HTTPError(
        ENDPOINT, code, f"Provider detail contains {SECRET}", {},
        io.BytesIO(f"Private provider body: {SECRET}".encode("utf-8")),
    )


class LLMClientTests(unittest.TestCase):
    def setUp(self):
        # Clear inherited credentials and intercept the sole HTTP boundary.
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.http_patch = patch("llm_client.urlopen")
        self.http = self.http_patch.start()
        self.addCleanup(self.http_patch.stop)
        self.sleep_patch = patch("llm_client.time.sleep")
        self.sleep = self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def configured(self, **options):
        os.environ.update({
            "LLM_PROVIDER": "gemini", "LLM_MODEL": MODEL,
            "GEMINI_API_KEY": SECRET, "ALLOW_LIVE_LLM_CALLS": "1",
        })
        return LLMClient(**options)

    def assert_secret_absent(self, exception):
        self.assertNotIn(SECRET, str(exception))
        rendered = "".join(traceback.format_exception(
            type(exception), exception, exception.__traceback__,
        ))
        self.assertNotIn(SECRET, rendered)

    def test_default_mock_never_accesses_http(self):
        client = LLMClient()
        self.assertEqual(client.provider, "mock")
        self.assertFalse(client.live_enabled)
        self.assertFalse(client.public_status()["key_configured"])
        with self.assertRaises(RuntimeError):
            client.generate_json("system", "evidence")
        self.http.assert_not_called()
        self.sleep.assert_not_called()

    def test_missing_key_model_or_allow_flag_blocks_before_network(self):
        for missing in ("GEMINI_API_KEY", "LLM_MODEL", "ALLOW_LIVE_LLM_CALLS"):
            with self.subTest(missing=missing):
                self.configured()
                os.environ.pop(missing)
                client = LLMClient()
                self.assertFalse(client.live_enabled)
                with self.assertRaises(RuntimeError) as caught:
                    client.generate_json("system", "evidence")
                self.assert_secret_absent(caught.exception)
        self.http.assert_not_called()

    def test_explicit_mock_is_blocked_even_with_live_environment(self):
        self.configured()
        client = LLMClient(provider="mock")
        self.assertFalse(client.live_enabled)
        with self.assertRaises(RuntimeError):
            client.generate_json("system", "evidence")
        self.http.assert_not_called()

    def test_gemini_request_has_expected_path_payload_and_header_only_key(self):
        client = self.configured(timeout=17)
        expected = {"theme": "pest_control", "reason": "Test response."}
        self.http.return_value = http_response(response_body(expected))
        self.assertEqual(client.generate_json("system instructions", "raw evidence", 256), expected)
        request = self.http.call_args.args[0]
        parsed = urlsplit(request.full_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.hostname, "generativelanguage.googleapis.com")
        self.assertEqual(parsed.path, f"/v1beta/models/{MODEL}:generateContent")
        self.assertEqual(parsed.query, "")
        self.assertEqual(request.get_method(), "POST")
        headers = {name.lower(): value for name, value in request.header_items()}
        self.assertEqual(headers["x-goog-api-key"], SECRET)
        self.assertEqual(headers["content-type"], "application/json")
        payload = json.loads(request.data)
        self.assertEqual(payload["systemInstruction"], {"parts": [{"text": "system instructions"}]})
        self.assertEqual(payload["contents"], [{
            "role": "user", "parts": [{"text": "raw evidence"}],
        }])
        self.assertEqual(payload["generationConfig"], {
            "responseMimeType": "application/json", "maxOutputTokens": 256,
        })
        self.assertNotIn(SECRET, request.full_url)
        self.assertNotIn(SECRET, request.data.decode("utf-8"))
        self.assertNotIn(SECRET, json.dumps(client.public_status()))
        self.assertEqual(self.http.call_args.kwargs, {"timeout": 17})

    def test_json_object_text_parts_are_combined_and_thought_parts_ignored(self):
        client = self.configured()
        self.http.return_value = http_response({
            "candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"thought": True, "text": "Internal text is not a JSON response."},
                {"text": '{"claims":'}, {"text": "[]}"}, {"inlineData": {}},
            ]}}],
        })
        self.assertEqual(client.generate_json("system", "evidence"), {"claims": []})

    def test_non_object_model_json_is_rejected_without_transport_retry(self):
        client = self.configured()
        for value in ([], "text", 7, None):
            with self.subTest(value=value):
                self.http.reset_mock()
                self.http.return_value = http_response(response_body(value))
                with self.assertRaises(ValueError):
                    client.generate_json("system", "evidence")
                self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_truncated_response_and_absent_candidates_are_rejected(self):
        client = self.configured()
        for body in (
            response_body({"valid": "but truncated"}, finish_reason="MAX_TOKENS"),
            {"candidates": []},
            {"promptFeedback": {"blockReason": f"Untrusted feedback {SECRET}"}},
        ):
            with self.subTest(body=body):
                self.http.reset_mock()
                self.http.return_value = http_response(body)
                with self.assertRaises(RuntimeError) as caught:
                    client.generate_json("system", "evidence")
                self.assert_secret_absent(caught.exception)
                self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_unrecognized_finish_reason_cannot_echo_provider_secrets(self):
        client = self.configured()
        self.http.return_value = http_response(response_body(
            {"valid": True}, finish_reason=f"Untrusted detail {SECRET}",
        ))
        with self.assertRaises(RuntimeError) as caught:
            client.generate_json("system", "evidence")
        self.assert_secret_absent(caught.exception)

    def test_malformed_model_json_is_rejected(self):
        client = self.configured()
        self.http.return_value = http_response({
            "candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"text": '{"unfinished":'}],
            }}],
        })
        with self.assertRaises(ValueError):
            client.generate_json("system", "evidence")
        self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_429_then_503_are_retried_with_bounded_backoff(self):
        client = self.configured(max_attempts=3)
        self.http.side_effect = [
            http_error(429), http_error(503), http_response(response_body({"ok": True})),
        ]
        self.assertEqual(client.generate_json("system", "evidence"), {"ok": True})
        self.assertEqual(self.http.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])

    def test_quota_retry_uses_provider_delay(self):
        client = self.configured()
        retry_info = {"error": {"details": [{
            "@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "12.5s",
        }]}}
        for headers, expected in (({"Retry-After": "20"}, 20), ({}, 12.5)):
            with self.subTest(headers=headers):
                self.sleep.reset_mock()
                self.http.side_effect = [HTTPError(ENDPOINT, 429, "", headers, http_response(retry_info)),
                                         http_response(response_body({"ok": True}))]
                self.assertEqual(client.generate_json("system", "evidence"), {"ok": True})
                self.sleep.assert_called_once_with(expected)

    def test_long_quota_wait_stops_the_batch_without_retrying(self):
        client = self.configured(timeout=90)
        self.http.side_effect = HTTPError(ENDPOINT, 429, "", {"Retry-After": "3600"}, io.BytesIO())
        with self.assertRaisesRegex(ProviderUnavailable, "429"):
            client.generate_json("system", "evidence")
        self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_retryable_http_errors_stop_at_max_attempts_without_leaking_key(self):
        client = self.configured(max_attempts=3)
        for code in (429, 503):
            with self.subTest(code=code):
                self.http.reset_mock()
                self.sleep.reset_mock()
                self.http.side_effect = [http_error(code) for _ in range(3)]
                with self.assertRaises(RuntimeError) as caught:
                    client.generate_json("system", "evidence")
                self.assert_secret_absent(caught.exception)
                self.assertIn(str(code), str(caught.exception))
                self.assertEqual(self.http.call_count, 3)
                self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])

    def test_nonretryable_http_failure_is_sanitized_and_not_retried(self):
        client = self.configured()
        self.http.side_effect = http_error(400)
        with self.assertRaises(RuntimeError) as caught:
            client.generate_json("system", "evidence")
        self.assert_secret_absent(caught.exception)
        self.assertEqual(self.http.call_count, 1)
        self.sleep.assert_not_called()

    def test_network_errors_retry_and_final_traceback_contains_no_key(self):
        client = self.configured(max_attempts=2)
        for error_type in (URLError, TimeoutError):
            with self.subTest(error_type=error_type):
                self.http.reset_mock()
                self.sleep.reset_mock()
                self.http.side_effect = [error_type(SECRET), error_type(SECRET)]
                with self.assertRaises(RuntimeError) as caught:
                    client.generate_json("system", "evidence")
                self.assert_secret_absent(caught.exception)
                self.assertEqual(self.http.call_count, 2)
                self.assertEqual(self.sleep.call_args_list, [call(1)])

    def test_oversized_evidence_and_invalid_prompt_types_do_not_use_http(self):
        client = self.configured()
        with self.assertRaises(ValueError):
            client.generate_json("system", "x" * 180_000)
        with self.assertRaises(ValueError):
            client.generate_json(None, "evidence")
        self.http.assert_not_called()

    def test_model_path_injection_is_rejected_before_network(self):
        self.configured()
        for model in ("models/test-model", "../test-model", "model?key=secret", "model:generateContent"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                LLMClient(provider="gemini", model=model)
        self.http.assert_not_called()


if __name__ == "__main__":
    unittest.main()
