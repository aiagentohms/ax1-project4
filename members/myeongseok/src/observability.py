"""원문 없이 운영 추출 지표만 Langfuse에 보내며 관측 실패는 업무와 분리한다."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import uuid4

from dotenv import dotenv_values

from .workflow import MEMBER, Reply, cost_usd

logger = logging.getLogger(__name__)
_parent: ContextVar[tuple[str, str] | None] = ContextVar("dispatch_observation", default=None)


@dataclass(frozen=True)
class TraceSettings:
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    base_url: str
    environment: str = "dispatch-local"

    @classmethod
    def load(cls, path: Path = MEMBER / ".env") -> TraceSettings | None:
        values = dotenv_values(path, interpolate=False)
        enabled = (values.get("LANGFUSE_ENABLED") or "false").strip().lower()
        if enabled == "false":
            return None
        if enabled != "true":
            raise ValueError("LANGFUSE_ENABLED는 true 또는 false로 설정합니다.")
        public = (values.get("LANGFUSE_PUBLIC_KEY") or "").strip()
        secret = (values.get("LANGFUSE_SECRET_KEY") or "").strip()
        base = (values.get("LANGFUSE_BASE_URL") or "").strip().rstrip("/")
        url = urlsplit(base)
        local = url.hostname in {"127.0.0.1", "localhost", "::1"}
        # 새 Cloud는 Public Key 필드에 프로젝트 ID도 사용한다.
        # https://langfuse.com/docs/administration/rbac
        public_valid = public.startswith("pk-lf-") or bool(
            re.fullmatch(r"[a-z][a-z0-9]{19,49}", public)
        )
        if (
            not public_valid
            or not secret.startswith("sk-lf-")
            or not url.hostname
            or (url.scheme != "https" and not (local and url.scheme == "http"))
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Langfuse 키와 프로젝트 리전의 주소를 확인합니다.")
        environment = (values.get("LANGFUSE_ENVIRONMENT") or "dispatch-local").strip()
        if (
            not environment
            or len(environment) > 50
            or not all(c.isascii() and (c.isalnum() or c in "-_") for c in environment)
        ):
            raise ValueError("환경 이름은 영문·숫자·하이픈·밑줄 50자 이내로 설정합니다.")
        return cls(public, secret, base, environment)


def make_client(settings: TraceSettings) -> Any:
    # 공식 SDK 수동 계측: 자동 OpenAI/LangChain 콜백으로 원문을 수집하지 않는다.
    # https://python.reference.langfuse.com/langfuse
    from langfuse import Langfuse
    from opentelemetry.sdk.trace import TracerProvider

    return Langfuse(
        public_key=settings.public_key,
        secret_key=settings.secret_key,
        base_url=settings.base_url,
        environment=settings.environment,
        timeout=3,
        debug=False,
        sample_rate=1.0,
        flush_at=20,
        flush_interval=5,
        tracer_provider=TracerProvider(),
    )


class Observation:
    def __init__(self, telemetry: Telemetry, raw: Any = None):
        self.telemetry, self.raw = telemetry, raw
        self.metadata: dict[str, Any] = {}

    def update(self, **fields: Any) -> None:
        if "metadata" in fields:
            self.metadata.update(fields["metadata"])
            fields["metadata"] = dict(self.metadata)
        if self.raw is not None:
            try:
                self.raw.update(**fields)
            except Exception:
                self.telemetry.dropped()

    def reply(self, reply: Reply) -> None:
        """응답 본문 없이 사용량을 기록한다. 캐시 입력은 총 입력과 중복 합산하지 않는다."""
        try:
            usage = {}
            if reply.input_tokens is not None and reply.input_tokens >= 0:
                usage["input"] = reply.input_tokens
            if reply.output_tokens is not None and reply.output_tokens >= 0:
                usage["output"] = reply.output_tokens
            cost = cost_usd(reply)
            self.update(
                model=reply.model,
                usage_details=usage,
                **({"cost_details": {"total": cost}} if cost is not None else {}),
                metadata={
                    "cached_input_tokens": reply.cached_tokens,
                    "response_complete": reply.complete,
                    "cost_basis": "dispatch-fixed-rate-estimate",
                },
            )
        except Exception:
            self.telemetry.dropped()


class Telemetry:
    def __init__(self, client: Any = None, *, state: str = "disabled"):
        self.client, self.state = client, state
        self.failures = 0

    @classmethod
    def load(cls, path: Path = MEMBER / ".env") -> Telemetry:
        try:
            settings = TraceSettings.load(path)
            if settings is None:
                return cls()
            return cls(make_client(settings), state="configured")
        except Exception:
            # 예외 원문에는 키·URL·응답이 포함될 수 있어 기록하지 않는다.
            logger.warning("Langfuse 설정 또는 초기화 실패. 업무 처리는 계속합니다.")
            return cls(state="unavailable")

    def dropped(self) -> None:
        self.failures += 1
        if self.failures == 1:
            logger.warning("Langfuse 지표 기록 실패. 업무 재실행이나 LLM 재호출은 하지 않습니다.")

    @contextmanager
    def span(
        self, name: str, *, generation: bool = False, metadata: dict[str, Any] | None = None
    ) -> Iterator[Observation]:
        parent = _parent.get()
        trace_id = parent[0] if parent else uuid4().hex
        context = {"trace_id": trace_id}
        if parent:
            context["parent_span_id"] = parent[1]
        raw = None
        if self.client is not None:
            try:
                raw = self.client.start_observation(
                    name=name,
                    as_type="generation" if generation else "span",
                    trace_context=context,
                    metadata=metadata or {},
                )
                span_id = raw.id
            except Exception:
                raw = None
                self.dropped()
        observation = Observation(self, raw)
        token = _parent.set((trace_id, span_id) if raw is not None else parent)
        started = time.monotonic()
        outcome = "success"
        try:
            yield observation
        except BaseException as exc:
            outcome = "error"
            # 예외 메시지·스택은 전송하지 않고 오류 종류만 기록한다.
            observation.update(level="ERROR", status_message=type(exc).__name__)
            raise
        finally:
            observation.update(
                metadata={
                    **(metadata or {}),
                    "outcome": outcome,
                    "duration_ms": round((time.monotonic() - started) * 1000, 3),
                }
            )
            _parent.reset(token)
            if raw is not None:
                try:
                    raw.end()
                except Exception:
                    self.dropped()

    @contextmanager
    def extraction(self, intake: str, generation: str) -> Iterator[Observation]:
        # 이름·Slack ID 대신 접수 식별자의 해시만 보낸다.
        digest = hashlib.sha256((intake + ":" + generation).encode()).hexdigest()[:24]
        with self.span("dispatch.extraction", metadata={"run_hash": digest}) as observation:
            yield observation

    def shutdown(self) -> None:
        if self.client is not None:
            try:
                self.client.shutdown()
            except Exception:
                self.dropped()
