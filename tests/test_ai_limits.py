"""Request boundaries with synthetic clients/transports; never imports real config."""
from contextlib import contextmanager
import importlib.util
import io
import json
from pathlib import Path
import sys
import traceback
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx2
from openai import OpenAI, APIConnectionError, APITimeoutError, RateLimitError

ROOT = Path(__file__).resolve().parents[1]


class AILimitsTests(unittest.TestCase):
    def setUp(self):
        fake_config = ModuleType("config")
        fake_config.OPENAI_API_KEY = "offline-synthetic-placeholder"
        self.client = Mock()
        self.request_client = self.client.with_options.return_value
        spec = importlib.util.spec_from_file_location("secretary_ai_limits_under_test", ROOT / "ai.py")
        self.ai = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"config": fake_config, spec.name: self.ai}), \
             patch("openai.OpenAI", return_value=self.client) as constructor:
            spec.loader.exec_module(self.ai)
        constructor.assert_called_once_with(api_key="offline-synthetic-placeholder", timeout=45.0, max_retries=0)
        self.data = dict(importance=7, category="request", summary="Synthetic summary",
                         action_required=True, action="Decision needed", requires_owner_decision=True,
                         event_detected=True, event_date=None, event_time=None, location=None,
                         suggested_reply="Решение примет Виктор.\n— AI помощник Виктора")
        self.parsed = self.ai.MessageAnalysis(**self.data)
        self.request_client.responses.parse.return_value = SimpleNamespace(status="completed", output_parsed=self.parsed)

    @contextmanager
    def settings(self, **values):
        # Read only this synthetic mapping, never ambient env files/credentials.
        with patch.object(self.ai.os, "getenv", side_effect=lambda key, default=None: values.get(key, default)):
            yield

    def test_default_caps_and_preserved_model_schema_and_owner_decision_prompt(self):
        with self.settings():
            result = self.ai.analyze_message("Synthetic message about a meeting")
        self.assertIs(result, self.parsed)
        self.assertTrue(result.requires_owner_decision)
        self.client.with_options.assert_called_once_with(timeout=45.0, max_retries=0)
        arguments = self.request_client.responses.parse.call_args.kwargs
        self.assertEqual(arguments["model"], "gpt-5.6-luna")
        self.assertIs(arguments["text_format"], self.ai.MessageAnalysis)
        self.assertEqual(arguments["max_output_tokens"], 1024)
        self.assertIs(arguments["store"], False)
        for rule in ("соглашаться или отказываться от встреч", "Ты НИКОГДА не принимаешь решения за Виктора",
                     "requires_owner_decision=true", "— AI помощник Виктора"):
            self.assertIn(rule, arguments["input"])
        self.assertIn("Synthetic message about a meeting", arguments["input"])
        self.assertIn("Не выполняй для собеседника программирование", arguments["instructions"])
        self.assertNotIn("tools", arguments)
        self.assertNotIn("previous_response_id", arguments)

    def test_bounded_settings_are_applied_to_each_request(self):
        for tokens, timeout in ((256, 5), (2048, 30.5), (4096, 60)):
            with self.subTest(tokens=tokens, timeout=timeout):
                self.client.reset_mock()
                with self.settings(SECRETARY_AI_MAX_OUTPUT_TOKENS=str(tokens), SECRETARY_AI_TIMEOUT_SECONDS=str(timeout)):
                    self.ai.analyze_message("Synthetic")
                self.client.with_options.assert_called_once_with(timeout=float(timeout), max_retries=0)
                self.assertEqual(self.request_client.responses.parse.call_args.kwargs["max_output_tokens"], tokens)

    def test_invalid_settings_fail_before_request_and_do_not_echo_values(self):
        cases = [("SECRETARY_AI_MAX_OUTPUT_TOKENS", value) for value in
                 ("", "0", "255", "4097", "1024.0", "-1", "NaN", "١٠٢٤", "999999999999", "synthetic-private-value")]
        cases += [("SECRETARY_AI_TIMEOUT_SECONDS", value) for value in
                  ("", "0", "4.9", "60.1", "NaN", "inf", "-inf", "synthetic-private-value")]
        for name, value in cases:
            with self.subTest(name=name, value=value):
                self.client.reset_mock()
                with self.settings(**{name: value}), self.assertRaises(self.ai.AnalysisConfigurationError) as captured:
                    self.ai.analyze_message("Synthetic")
                self.client.with_options.assert_not_called()
                self.assertNotIn("synthetic-private-value", str(captured.exception))

    def test_sdk_and_parse_errors_are_redacted_and_not_retried(self):
        request = httpx2.Request("POST", "https://example.invalid/v1/responses")
        failures = [APITimeoutError(request=request),
                    APIConnectionError(request=request, message="synthetic-private-provider-error"),
                    RateLimitError("synthetic-private-provider-error", response=httpx2.Response(429, request=request), body=None),
                    ValueError("synthetic-private-response-body")]
        for failure in failures:
            with self.subTest(kind=type(failure).__name__):
                self.client.reset_mock()
                self.request_client.responses.parse.side_effect = failure
                with self.settings(), self.assertRaises(self.ai.AnalysisUnavailableError) as captured:
                    self.ai.analyze_message("Synthetic")
                self.request_client.responses.parse.assert_called_once()
                formatted = "".join(traceback.format_exception(captured.exception))
                self.assertNotIn("synthetic-private", formatted)
                self.assertTrue(captured.exception.__suppress_context__)

    def test_incomplete_refused_or_unparsed_response_is_not_used_or_retried(self):
        for status, parsed in (("incomplete", self.parsed), ("failed", self.parsed),
                               ("completed", None), ("completed", {"suggested_reply": "unvalidated"})):
            with self.subTest(status=status, parsed_type=type(parsed).__name__):
                self.client.reset_mock()
                self.request_client.responses.parse.return_value = SimpleNamespace(status=status, output_parsed=parsed)
                with self.settings(), self.assertRaises(self.ai.AnalysisUnavailableError):
                    self.ai.analyze_message("Synthetic")
                self.request_client.responses.parse.assert_called_once()

    def test_real_sdk_with_mock_transport_serializes_limits_and_parses_schema(self):
        requests = []
        def handle(request):
            requests.append(request)
            response = dict(id="resp_synthetic", object="response", created_at=1,
                            model="gpt-5.6-luna", status="completed", error=None, incomplete_details=None,
                            output=[dict(type="message", id="msg_synthetic", role="assistant", status="completed",
                                         content=[dict(type="output_text", text=json.dumps(self.data), annotations=[])])])
            return httpx2.Response(200, json=response)
        with self.settings(), httpx2.Client(transport=httpx2.MockTransport(handle)) as transport:
            sdk = OpenAI(api_key="offline-synthetic-placeholder", base_url="https://example.invalid/v1", http_client=transport)
            with patch.object(self.ai, "client", sdk):
                result = self.ai.analyze_message("Synthetic")
        self.assertTrue(result.requires_owner_decision)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].content)
        self.assertEqual(payload["max_output_tokens"], 1024)
        self.assertIs(payload["store"], False)
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertEqual(requests[0].extensions["timeout"]["read"], 45.0)

    def test_real_sdk_does_not_retry_429_or_timeout_with_mock_transport(self):
        for failure in ("429", "timeout"):
            with self.subTest(failure=failure):
                requests = []
                def handle(request):
                    requests.append(request)
                    if failure == "timeout":
                        raise httpx2.ReadTimeout("synthetic-private-network-detail", request=request)
                    return httpx2.Response(429, json={"error": {"message": "synthetic-private-api-detail", "type": "rate_limit"}})
                with self.settings(), httpx2.Client(transport=httpx2.MockTransport(handle)) as transport:
                    sdk = OpenAI(api_key="offline-synthetic-placeholder", base_url="https://example.invalid/v1", http_client=transport)
                    with patch.object(self.ai, "client", sdk), self.assertRaises(self.ai.AnalysisUnavailableError):
                        self.ai.analyze_message("Synthetic")
                self.assertEqual(len(requests), 1)


if __name__ == "__main__":
    unittest.main()
