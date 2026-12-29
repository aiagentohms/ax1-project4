"""Basalt의 루프백 API 계약을 대체 HTTP 서버로 시험한다."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from typing import Any
import unittest

from jeonggi_workflow.integrations.llm import create_backend
from jeonggi_workflow.workflow.extract_contract import ExtractionError, Message, ModelProfile
from jeonggi_workflow.workflow.extract_validation import Draft

_MODEL = "google/gemma-4-31B-it"
_MESSAGES: list[Message] = [{"role": "system", "content": "합성 시험"}, {"role": "user", "content": "가상 발화"}]
_CONTENT = '{"action_items": [], "decisions": [], "open_items": []}'


class BasaltTests(unittest.TestCase):
    def setUp(self) -> None:
        self.health: dict[str, Any] = {"status": "ok", "service": "basalt", "loaded": True, "model": _MODEL,
                                       "max_context": 32768}
        self.health_status = 200
        self.completion_status = 200
        self.models = {"object": "list", "data": [{"id": _MODEL, "owned_by": "basalt", "context_length": 32768,
                                                     "status": {"value": "loaded"}}]}
        self.reply: dict[str, Any] = {"model": _MODEL, "choices": [{"index": 0, "finish_reason": "stop",
                      "message": {"role": "assistant", "content": _CONTENT}}],
                      "usage": {"prompt_tokens": 48, "completion_tokens": 23,
                                "completion_tokens_details": {"reasoning_tokens": 0}}}
        self.posts: list[tuple[str, dict]] = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def send_json(self, status: int, value: dict) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

            def do_GET(self) -> None:
                if self.path == "/health":
                    self.send_json(fixture.health_status, fixture.health)
                elif self.path == "/v1/models":
                    self.send_json(200, fixture.models)
                else:
                    self.send_json(404, {})

            def do_POST(self) -> None:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.posts.append((self.path, payload))
                self.send_json(fixture.completion_status, fixture.reply)

            def log_message(self, format: str, *args: object) -> None:
                return

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = Thread(target=http.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.profile = ModelProfile(alias="gemma31", runtime="basalt", model_id=_MODEL,
                                    base_url=f"http://127.0.0.1:{http.server_port}", context_tokens=32768,
                                    output_tokens=8192, think=False, temperature=0.0)

    def test_loaded_candidate_receives_only_bounded_local_request(self) -> None:
        adapter = create_backend(self.profile)
        model = adapter.resolve()
        schema = Draft.model_json_schema()
        result = adapter.complete(model, _MESSAGES, schema)
        self.assertEqual((result.content, result.input_tokens, result.output_tokens), (_CONTENT, 48, 23))
        self.assertEqual(len(self.posts), 1)
        path, data = self.posts[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual((data["model"], data["enable_thinking"], data["max_tokens"], data["temperature"], data["stream"]),
                         (_MODEL, False, 8192, 0.0, False))
        encoded = json.dumps(schema, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        self.assertEqual(data["messages"], [
            {"role": "system", "content": "합성 시험\n\n출력 JSON 스키마:\n" + encoded}, _MESSAGES[1],
        ])
        self.assertEqual(_MESSAGES[0]["content"], "합성 시험")
        self.assertNotIn("response_format", data)

    def test_not_loaded_or_mismatched_budget_never_sends_transcript(self) -> None:
        adapter = create_backend(self.profile)
        identity = adapter.resolve()
        self.health["loaded"] = False
        with self.assertRaisesRegex(ExtractionError, "basalt_model_unavailable"):
            adapter.complete(identity, _MESSAGES, Draft.model_json_schema())
        self.assertEqual(self.posts, [])
        self.health.update(loaded=True, max_context=4096)
        with self.assertRaisesRegex(ExtractionError, "basalt_context_mismatch"):
            adapter.resolve()
        self.assertEqual(self.posts, [])

    def test_length_cutoff_is_not_forwarded_as_a_completion(self) -> None:
        adapter = create_backend(self.profile)
        model = adapter.resolve()
        self.reply["choices"][0]["finish_reason"] = "length"
        with self.assertRaisesRegex(ExtractionError, "basalt_incomplete_response"):
            adapter.complete(model, _MESSAGES, Draft.model_json_schema())
        self.assertEqual(len(self.posts), 1)

    def test_only_basalt_starting_health_503_is_a_loading_signal(self) -> None:
        adapter = create_backend(self.profile)
        original_health = self.health.copy()
        self.health_status = 503
        self.health = {"service": "basalt", "status": "starting"}
        with self.assertRaisesRegex(ExtractionError, "basalt_starting"):
            adapter.resolve()
        self.assertEqual(self.posts, [])
        self.health["service"] = "fixture-other"
        with self.assertRaisesRegex(ExtractionError, "basalt_http_error"):
            adapter.resolve()
        self.health_status, self.health = 200, original_health
        self.completion_status = 503
        with self.assertRaisesRegex(ExtractionError, "basalt_http_error"):
            adapter.complete(adapter.resolve(), _MESSAGES, Draft.model_json_schema())
        self.assertEqual(len(self.posts), 1)

    def test_context_refusal_is_distinguished_without_preserving_error_body(self) -> None:
        adapter = create_backend(self.profile)
        self.completion_status = 400
        self.reply = {"error": {"type": "invalid_request_error", "message": (
            "request exceeds the context window: prompt (28000 tokens) + max tokens (8192) "
            "exceeds the context (32768); requests are never truncated. 가상 원문을 로그에 남기면 안 됩니다."
        )}}
        with self.assertRaises(ExtractionError) as refusal:
            adapter.complete(adapter.resolve(), _MESSAGES, Draft.model_json_schema())
        self.assertEqual(str(refusal.exception), "basalt_context_exceeded")
        self.reply["error"]["message"] = "가상 원문: 다른 400"
        with self.assertRaises(ExtractionError) as other:
            adapter.complete(adapter.resolve(), _MESSAGES, Draft.model_json_schema())
        self.assertEqual(str(other.exception), "basalt_http_error")
        self.assertEqual(len(self.posts), 2)

    def test_remote_addresses_are_refused_before_resolution(self) -> None:
        with self.assertRaisesRegex(ExtractionError, "basalt_loopback_required"):
            create_backend(self.profile.model_copy(update={"base_url": "https://model.invalid"}))
        self.assertEqual(self.posts, [])
