# -*- coding: utf-8 -*-
"""Клиент LLM без сети: urlopen подменяем."""
import io
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from curator import llm

PROVIDER = SimpleNamespace(name="test", base_url="https://llm.example/v1", model="m")
MESSAGES = [{"role": "user", "content": "привет"}]


class FakeResponse:
    def __init__(self, body):
        self.body = json.dumps(body).encode("utf-8")

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class LlmTests(unittest.TestCase):
    def test_ok_request_and_response(self):
        seen = {}

        def fake(req, timeout):
            seen["url"], seen["headers"], seen["body"], seen["timeout"] = req.full_url, req.headers, json.loads(req.data), timeout
            return FakeResponse({"choices": [{"message": {"content": "  ответ  "}}], "usage": {"prompt_tokens": 3}, "model": "m-1"})
        with mock.patch.object(llm.urllib.request, "urlopen", fake):
            text, usage, model = llm.chat(PROVIDER, MESSAGES, "k-123", 77, {"response_format": {"type": "json_object"}})
        self.assertEqual((text, usage, model), ("ответ", {"prompt_tokens": 3}, "m-1"))
        self.assertEqual(seen["url"], "https://llm.example/v1/chat/completions")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer k-123")
        self.assertEqual((seen["body"]["model"], seen["body"]["temperature"], seen["body"]["messages"], seen["body"]["response_format"]),
                         ("m", 0, MESSAGES, {"type": "json_object"}))
        self.assertEqual(seen["timeout"], 77)

    def test_http_error_never_shows_the_key(self):
        def fake(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b'{"error": "quota for k-123 exceeded"}'))
        with mock.patch.object(llm.urllib.request, "urlopen", fake):
            with self.assertRaises(llm.LlmError) as ctx:
                llm.chat(PROVIDER, MESSAGES, "k-123")
        self.assertEqual((ctx.exception.status, ctx.exception.retryable), (429, True))
        self.assertNotIn("k-123", str(ctx.exception))
        self.assertIn("429", str(ctx.exception))

    def test_network_errors_are_retryable(self):
        for error in (urllib.error.URLError("no route"), TimeoutError(), ConnectionResetError()):
            with mock.patch.object(llm.urllib.request, "urlopen", side_effect=error):
                with self.assertRaises(llm.LlmError) as ctx:
                    llm.chat(PROVIDER, MESSAGES, "k")
            self.assertTrue(ctx.exception.retryable)

    def test_empty_or_broken_answers(self):
        for body in ({"choices": [{"message": {"content": ""}}]}, {"choices": []}, {}):
            with mock.patch.object(llm.urllib.request, "urlopen", lambda req, timeout: FakeResponse(body)):
                with self.assertRaises(llm.LlmError):
                    llm.chat(PROVIDER, MESSAGES, "k")


if __name__ == "__main__":
    unittest.main()
