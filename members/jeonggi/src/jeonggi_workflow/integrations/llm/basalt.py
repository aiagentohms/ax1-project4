"""로컬 Basalt에서 선택한 모델만 호출한다."""
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
import json
import re
from typing import Any
from urllib.parse import urlsplit

from ...workflow.extract_contract import Completion, ExtractionError, Message, ModelIdentity, ModelProfile

_LOCAL_URL = re.compile(r"http://(?:127\.0\.0\.1|\[::1\]):([0-9]{1,5})/?")
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_CONTEXT_ERROR = re.compile(
    r"request exceeds the context window: prompt \([0-9]+ tokens\) "
    r"(?:\+ max tokens \([0-9]+\) exceeds the context|leaves no room to answer in the context) "
    r"\([0-9]+\); requests are never truncated"
)


def _context_refusal(body: bytes) -> bool:
    # Basalt v0.11의 알려진 거절 형식만 구분하고 응답 본문은 로그나 예외에 넣지 않는다.
    # https://github.com/jesdga95/basalt/blob/v0.11.0/serve/prompt.py
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and _CONTEXT_ERROR.match(message) is not None


class BasaltBackend:
    def __init__(self, profile: ModelProfile) -> None:
        match = _LOCAL_URL.fullmatch(profile.base_url)
        if match is None or not 1 <= int(match[1]) <= 65535:
            raise ExtractionError("basalt_loopback_required")
        if profile.think is not None and type(profile.think) is not bool:
            raise ExtractionError("basalt_think_unsupported")
        self._profile = profile
        self._host = urlsplit(profile.base_url).hostname or "127.0.0.1"
        self._port = int(match[1])

    def _read(self, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        # HTTPConnection은 환경 프록시나 HTTP 리디렉션에 원문을 넘기지 않는다.
        connection = HTTPConnection(self._host, self._port, timeout=self._profile.timeout_seconds)
        try:
            connection.request("POST" if raw is not None else "GET", path, body=raw,
                               headers={"Content-Type": "application/json"} if raw is not None else {})
            with connection.getresponse() as response:
                checking_start = path == "/health" and data is None and response.status == HTTPStatus.SERVICE_UNAVAILABLE
                if response.status != HTTPStatus.OK and not checking_start:
                    if (path == "/v1/chat/completions" and response.status == HTTPStatus.BAD_REQUEST
                            and _context_refusal(response.read(4096))):
                        raise ExtractionError("basalt_context_exceeded")
                    raise ExtractionError("basalt_http_error")
                body = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ExtractionError("basalt_response_too_large")
            payload = json.loads(body)
        except (OSError, HTTPException) as error:
            raise ExtractionError("basalt_unreachable") from error
        except (ValueError, RecursionError) as error:
            raise ExtractionError("basalt_invalid_response") from error
        finally:
            connection.close()
        if checking_start:
            # Basalt v0.11 모델 등록 전 /health의 503은 준비 중이다. 추출 POST의 실패와 구분한다.
            if isinstance(payload, dict) and payload.get("service") == "basalt" and payload.get("status") == "starting":
                raise ExtractionError("basalt_starting")
            raise ExtractionError("basalt_http_error")
        if not isinstance(payload, dict) or payload.get("error"):
            raise ExtractionError("basalt_invalid_response")
        return payload

    def resolve(self) -> ModelIdentity:
        # https://github.com/jesdga95/basalt/blob/v0.11.0/docs/api.md
        health = self._read("/health")
        model = self._profile.model_id
        if health.get("service") != "basalt" or health.get("loaded") is not True or health.get("model") != model:
            raise ExtractionError("basalt_model_unavailable")
        if health.get("max_context") != self._profile.context_tokens:
            raise ExtractionError("basalt_context_mismatch")
        rows = self._read("/v1/models").get("data")
        matches = [row for row in rows if isinstance(row, dict) and row.get("id") == model] if isinstance(rows, list) else []
        if len(matches) != 1 or matches[0].get("owned_by") != "basalt" or matches[0].get("status") != {"value": "loaded"}:
            raise ExtractionError("basalt_model_unavailable")
        if matches[0].get("context_length") != self._profile.context_tokens:
            raise ExtractionError("basalt_context_mismatch")
        return ModelIdentity("basalt-local", model)

    def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion:
        if self.resolve() != identity:
            raise ExtractionError("basalt_model_changed")
        # https://github.com/jesdga95/basalt/blob/v0.11.0/docs/configuration/sampling.md
        # 시험 실행기와 동일하게 스키마를 시스템 메시지에 붙인다. 출력은 문법 강제 없이 공유 검증기로 검사한다.
        schema_text = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        request_messages = [
            {**message, "content": message["content"] + "\n\n출력 JSON 스키마:\n" + schema_text}
            if message["role"] == "system" else message
            for message in messages
        ]
        thinking = self._profile.think is True
        reply = self._read("/v1/chat/completions", {
            "model": identity.model, "messages": request_messages, "stream": False, "enable_thinking": thinking,
            "max_tokens": self._profile.output_tokens, "temperature": self._profile.temperature,
        })
        # 모델 불일치도 관측하되 계측 실패가 응답 검증에 영향을 주지 않게 한다.
        try:
            from ...observation import report_metrics
            from .inference_metrics import basalt_metrics

            metrics = basalt_metrics(identity.model, reply)
            report_metrics(metrics)
        except Exception:
            pass
        if reply.get("model") != identity.model:
            raise ExtractionError("basalt_model_changed")
        choices = reply.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ExtractionError("basalt_invalid_response")
        if choices[0].get("finish_reason") != "stop":
            raise ExtractionError("basalt_incomplete_response")
        message = choices[0].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("tool_calls"):
            raise ExtractionError("basalt_invalid_response")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ExtractionError("basalt_invalid_response")
        usage = reply.get("usage")
        if not isinstance(usage, dict):
            raise ExtractionError("basalt_invalid_response")
        used, count = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if (type(used) is not int or type(count) is not int or not 0 < count <= self._profile.output_tokens
                or not 0 < used or used + count > self._profile.context_tokens):
            raise ExtractionError("basalt_invalid_usage")
        details = usage.get("completion_tokens_details")
        thought = details.get("reasoning_tokens") if isinstance(details, dict) else None
        if not thinking and (message.get("reasoning_content") or (type(thought) is int and thought > 0)):
            raise ExtractionError("basalt_think_mismatch")
        return Completion(content, used, count)
