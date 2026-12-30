"""명시적으로 등록된 로컬 모델만 사용하는 Ollama 어댑터."""
from http.client import HTTPException
import json
import re
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ...workflow.extract_contract import Completion, ExtractionError, Message, ModelIdentity, ModelProfile

_LOCAL_URL = re.compile(r"http://(?:127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?/?")
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 루프백에서 다른 주소로 원문이 전달되지 않게 한다.
        return None


def _unsigned(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _label(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.+-]{1,40}", value) else None


def _remote(obj: dict[str, Any]) -> bool:
    # https://github.com/ollama/ollama/blob/main/docs/openapi.yaml 의 ModelSummary/ShowResponse
    return bool(obj.get("remote_host") or obj.get("remote_model"))


class OllamaBackend:
    def __init__(self, profile: ModelProfile) -> None:
        match = _LOCAL_URL.fullmatch(profile.base_url)
        if match is None or (match[1] is not None and not 1 <= int(match[1]) <= 65535):
            raise ExtractionError("ollama_loopback_required")
        if re.search(r"(?:[-:]cloud)(?:$|:)", profile.model_id, re.IGNORECASE):
            raise ExtractionError("ollama_model_not_local")
        self._profile = profile
        self._base = profile.base_url.rstrip("/")
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _read(self, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        request = Request(self._base + path, data=raw, headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(request, timeout=self._profile.timeout_seconds) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ExtractionError("ollama_response_too_large")
            payload = json.loads(body)
        except HTTPError as error:
            error.close()
            raise ExtractionError("ollama_http_error") from error
        except (OSError, HTTPException) as error:
            raise ExtractionError("ollama_unreachable") from error
        except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
            raise ExtractionError("ollama_invalid_response") from error
        if not isinstance(payload, dict) or payload.get("error"):
            raise ExtractionError("ollama_invalid_response")
        return payload

    def _manifest(self) -> tuple[dict[str, Any], str]:
        # https://docs.ollama.com/api/tags
        models = self._read("/api/tags").get("models")
        if not isinstance(models, list):
            raise ExtractionError("ollama_invalid_catalog")
        requested = self._profile.model_id
        fits = [row for row in models if isinstance(row, dict) and (row.get("model") or row.get("name")) == requested]
        if len(fits) != 1:
            raise ExtractionError("ollama_model_unavailable" if not fits else "ollama_model_ambiguous")
        item = fits[0]
        if _remote(item):
            raise ExtractionError("ollama_model_not_local")
        digest = item.get("digest")
        if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None or not _unsigned(item.get("size")):
            raise ExtractionError("ollama_model_identity_missing")
        return item, digest

    def resolve(self) -> ModelIdentity:
        item, digest = self._manifest()
        # https://docs.ollama.com/api-reference/show-model-details
        detail = self._read("/api/show", {"model": self._profile.model_id, "verbose": False})
        if _remote(detail):
            raise ExtractionError("ollama_model_not_local")
        model_details = detail.get("details") or item.get("details")
        caps = detail.get("capabilities")
        if (not isinstance(model_details, dict) or model_details.get("format") != "gguf"
                or not isinstance(caps, list) or "completion" not in caps):
            raise ExtractionError("ollama_local_text_model_required")
        if self._profile.think is not None:
            thinking = detail.get("thinking")
            allowed = thinking.get("values") if isinstance(thinking, dict) else None
            choice = self._profile.think
            if not isinstance(allowed, list) or not any(type(value) is type(choice) and value == choice for value in allowed):
                raise ExtractionError("ollama_think_unsupported")
        return ModelIdentity("local", self._profile.model_id, digest, _label(model_details.get("parameter_size")),
                             _label(model_details.get("quantization_level")))

    def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion:
        if identity.model != self._profile.model_id or identity.version != self._manifest()[1]:
            raise ExtractionError("ollama_model_changed")
        # https://docs.ollama.com/api/chat · https://docs.ollama.com/modelfile
        # 자동 자르기 금지는 https://github.com/ollama/ollama/blob/main/api/types.go 의 ChatRequest를 따른다.
        data: dict[str, Any] = {
            "model": identity.model, "messages": messages, "format": schema, "stream": False,
            "truncate": False, "shift": False,
            "options": {"temperature": self._profile.temperature, "num_ctx": self._profile.context_tokens,
                        "num_predict": self._profile.output_tokens},
        }
        if self._profile.think is not None:
            data["think"] = self._profile.think
        reply = self._read("/api/chat", data)
        if _remote(reply):
            raise ExtractionError("ollama_model_not_local")
        if reply.get("model") != identity.model:
            raise ExtractionError("ollama_model_changed")
        if reply.get("done") is not True or reply.get("done_reason") not in (None, "", "stop"):
            raise ExtractionError("ollama_incomplete_response")
        message = reply.get("message")
        if (not isinstance(message, dict) or message.get("role") != "assistant" or message.get("tool_calls")
                or not isinstance(message.get("content"), str) or not message["content"].strip()):
            raise ExtractionError("ollama_invalid_response")
        if identity.version != self._manifest()[1]:
            raise ExtractionError("ollama_model_changed")
        load_ns = _unsigned(reply.get("load_duration"))
        return Completion(message["content"], _unsigned(reply.get("prompt_eval_count")), _unsigned(reply.get("eval_count")),
                          None if load_ns is None else load_ns // 1_000_000)
