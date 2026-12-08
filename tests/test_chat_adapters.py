"""Verify text generation contracts against an isolated HTTP fixture."""

import json
import unittest
from threading import Event

from contract_fixture import DISCONNECT, FixtureServer, Reply
from metagraph_sdk.agents.chat import (
    ChatMessage,
    ChatResult,
    GenerationMetadata,
    MockChatModel,
    ModelError,
    OllamaModel,
    complete_with_metadata,
)


_MESSAGES = (ChatMessage("system", "Ответьте кратко"), ChatMessage("user", "Проверка"))


class OllamaAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FixtureServer()
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)

    def tearDown(self):
        self.server.assert_idle()

    def request_payload(self):
        request = self.server.requests.get_nowait()
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.target, "/api/chat")
        self.assertEqual(request.accept, "application/json")
        self.assertEqual(request.content_type, "application/json")
        return json.loads(request.body)

    def test_sends_configured_options_and_reads_generation_metadata(self):
        response = {
            "model": "qwen3:latest",
            "message": {"role": "assistant", "content": "  Готово.\n"},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 11,
            "prompt_eval_cached_count": 0,
            "eval_count": 6,
            "total_duration": 190,
            "load_duration": 20,
            "prompt_eval_duration": 80,
            "eval_duration": 70,
        }
        self.server.replies.put(Reply(200, json.dumps(response).encode("utf-8")))
        model = OllamaModel("qwen3", self.server.url, temperature=0.0, max_tokens=48)

        result = complete_with_metadata(model, _MESSAGES)

        self.assertEqual(result.content, "Готово.")
        self.assertEqual(result.metadata, GenerationMetadata(
            provider="ollama",
            model="qwen3:latest",
            prompt_eval_count=11,
            prompt_eval_cached_count=0,
            eval_count=6,
            total_duration_ns=190,
            load_duration_ns=20,
            prompt_eval_duration_ns=80,
            eval_duration_ns=70,
            done_reason="stop",
        ))
        self.assertEqual(self.request_payload(), {
            "model": "qwen3",
            "messages": [
                {"role": "system", "content": "Ответьте кратко"},
                {"role": "user", "content": "Проверка"},
            ],
            "options": {"num_predict": 48, "temperature": 0.0},
            "stream": False,
            "think": False,
        })

    def test_preserves_text_only_entry_point_and_default_options(self):
        model = OllamaModel("fixture", self.server.url)
        self.server.replies.put(Reply(200, b'{"message":{"content":"  legacy text "}}'))
        self.assertEqual(model.complete(_MESSAGES), "legacy text")
        self.assertEqual(self.request_payload()["options"], {"num_predict": 256})

    def test_sends_reproducibility_options_and_optional_response_schema(self):
        response_format = {"type": "object", "required": ["facts"]}
        self.server.replies.put(Reply(200, b'{"message":{"content":"{\\"facts\\":{}}"}}'))
        model = OllamaModel(
            "fixture", self.server.url, seed=3, num_ctx=8192, response_format=response_format,
        )
        self.assertEqual(model.complete(_MESSAGES), '{"facts":{}}')
        sent = self.request_payload()
        self.assertEqual(sent["options"], {"num_predict": 256, "seed": 3, "num_ctx": 8192})
        self.assertEqual(sent["format"], response_format)

    def test_optional_metadata_does_not_invent_invalid_counts(self):
        model = OllamaModel("fixture", self.server.url)
        self.server.replies.put(Reply(200, b'{"message":{"content":"reply"},"eval_count":true,"total_duration":-1}'))
        result = model.complete_with_metadata(_MESSAGES)
        self.request_payload()
        self.assertEqual(result.metadata, GenerationMetadata(provider="ollama", model="fixture"))

    def test_model_errors_on_http_and_protocol_failures(self):
        model = OllamaModel("fixture", self.server.url)
        cases = (
            (Reply(503, b'{"error":"unavailable"}'), "HTTP 503"),
            (Reply(201, b'{"message":{"content":"reply"}}'), "HTTP 201"),
            (Reply(200, b"not-json"), "JSON"),
            (Reply(200, b"[]"), "формат"),
            (Reply(200, b'{"error":"busy"}'), "busy"),
            (Reply(200, b'{"message":{"content":"reply"},"done":false}'), "незавершённый"),
            (Reply(200, b'{"message":{"content":" "}}'), "пустой"),
            (DISCONNECT, "соединения"),
        )
        for reply, reason in cases:
            with self.subTest(reply=reply):
                self.server.replies.put(reply)
                with self.assertRaisesRegex(ModelError, reason):
                    model.complete(_MESSAGES)
                self.request_payload()

    def test_timeout_maps_to_model_error_without_retry(self):
        release = Event()
        self.server.replies.put(release)
        try:
            with self.assertRaisesRegex(ModelError, "соединения"):
                OllamaModel("fixture", self.server.url, timeout=0.3).complete(_MESSAGES)
            self.request_payload()
        finally:
            release.set()

    def test_rejects_invalid_generation_settings_before_connecting(self):
        for params in (
            {"temperature": -1},
            {"temperature": float("nan")},
            {"max_tokens": 0},
            {"max_tokens": True},
            {"timeout": 0},
            {"timeout": float("inf")},
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                OllamaModel("fixture", self.server.url, **params)


class ChatModelCompatibilityTests(unittest.TestCase):
    def test_wraps_text_only_model(self):
        class TextModel:
            def complete(self, messages):
                return f"  {messages[-1].content}  "

        self.assertEqual(complete_with_metadata(TextModel(), _MESSAGES), ChatResult("Проверка"))

    def test_mock_reviews_execution_without_provider_metadata(self):
        model = MockChatModel()
        context = {"task": "Проверка", "plan": "1. Проверить сроки", "memory": []}
        legacy = complete_with_metadata(model, [
            ChatMessage("user", json.dumps(context)),
        ])
        self.assertEqual(legacy, ChatResult(model.complete([ChatMessage("user", json.dumps(context))])))
        self.assertNotIn("Проверен результат выполнения", legacy.content)

        context["execution"] = '{"accepted":2}'
        current = complete_with_metadata(model, [
            ChatMessage("user", json.dumps(context)),
        ])
        self.assertIn('Проверен результат выполнения: {"accepted":2}', current.content)
        self.assertIsNone(current.metadata)
