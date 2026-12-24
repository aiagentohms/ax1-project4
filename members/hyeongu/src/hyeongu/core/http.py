"""외부 API 호출. timeout, 재시도, 오류 구분, 감사로그를 한곳에서 처리한다."""

import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx

from hyeongu.core.audit import write_log
from hyeongu.core.config import settings
from hyeongu.core.db import Pool

MAX_WAIT = 30  # 429가 이보다 오래 기다리라고 하면 포기한다(초)

client = httpx.Client(timeout=settings.external_timeout)

# 연결하기 전에 난 오류라 요청이 상대에게 가지 않았다
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class ExternalError(Exception):
    """외부 서비스 작업을 끝내지 못했다. HTTP 응답을 받았으면 status에 코드가 있다."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UnknownResultError(ExternalError):
    """쓰기 요청이 처리됐는지 알 수 없다. 다시 보내지 말고 조회해야 한다 (T6)."""


class ChangedError(ExternalError):
    """외부의 지금 값이 우리가 쓴 값과 다르다. 사람이 고쳤을 수 있어 덮어쓰거나 지우지 않는다."""


def read_json(response: httpx.Response) -> Any:
    return response.json() if response.content else {}  # 삭제는 본문이 없다


def call(
    pool: Pool | None,
    run_id: UUID | None,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json: dict[str, Any] | None = None,
    content: bytes | None = None,
    timeout: httpx.Timeout | None = None,
    write: bool,
    read: Callable[[httpx.Response], Any] = read_json,
) -> Any:
    """요청을 보내고 응답 JSON을 돌려준다. 시도할 때마다 감사로그를 남긴다.

    파일처럼 JSON이 아닌 응답은 read로 읽는 방법을 바꾸고, 파일을 보낼 때는 content에 넣는다.
    큰 파일처럼 오래 걸리는 요청만 timeout을 따로 준다.
    DB를 쓰지 않는 평가 실행은 pool이 None이고, 감사로그를 남기지 않는다.

    write=True면 처리되지 않은 것이 확실할 때(429, 연결 실패)만 다시 보낸다.
    """
    request = f"{method} {httpx.URL(url).path}"
    options: dict[str, Any] = {"timeout": timeout} if timeout else {}

    for attempt in range(1, settings.external_max_attempts + 1):
        began = time.perf_counter()
        status: int | None = None
        body: Any = None
        error: str | None = None
        not_sent = False
        wait = 2.0 ** (attempt - 1)  # 1초, 2초

        try:
            response = client.request(
                method, url, headers=headers, json=json, content=content, **options
            )
            status = response.status_code
            if status == 429:
                not_sent = True
                wait = retry_after(response.headers, wait)
            body = read(response)
            if is_rate_limited(status, body):
                not_sent = True
            if not response.is_success:
                error = describe(status, body)
        except httpx.HTTPError as e:
            error = f"{type(e).__name__}: {e}"
            not_sent = isinstance(e, NOT_SENT)
        except ValueError:
            error = f"HTTP {status}: 응답을 읽을 수 없습니다."

        if pool:
            with pool.connection() as conn:
                write_log(
                    conn,
                    "external_call",
                    run_id=run_id,
                    attempt=attempt,
                    duration_ms=round((time.perf_counter() - began) * 1000),
                    error=error,
                    detail={"request": request, "http_status": status, "write": write},
                )

        if error is None:
            return body

        message = f"{request}: {error}"

        if status is not None and 400 <= status < 500 and not not_sent:
            raise ExternalError(message, status)
        if write and not not_sent:
            raise UnknownResultError(message, status)
        if attempt == settings.external_max_attempts or wait > MAX_WAIT:
            raise ExternalError(message, status)

        time.sleep(wait)

    raise ValueError("external_max_attempts는 1 이상이어야 합니다.")


def is_rate_limited(status: int, body: Any) -> bool:
    """Google은 요청이 너무 많을 때 429 대신 403을 보내기도 한다."""
    if status != 403 or not isinstance(body, dict) or not isinstance(body.get("error"), dict):
        return False

    reasons = {e.get("reason") for e in body["error"].get("errors", [])}

    return bool(reasons & {"rateLimitExceeded", "userRateLimitExceeded"})


def describe(status: int, body: Any) -> str:
    """Notion은 message, Google은 error.message에 이유를 적는다."""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    message = body.get("message") if isinstance(body, dict) else None

    return f"HTTP {status}: {message or '설명 없음'}"


def retry_after(headers: httpx.Headers, default: float) -> float:
    try:
        return max(float(headers["Retry-After"]), 0)
    except (KeyError, ValueError):
        return default
