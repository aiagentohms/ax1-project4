"""공식 Slack HTTP API 호출과 요청 서명 검증."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any
from urllib.parse import urlsplit

import httpx


def verify_signature(
    secret: str, body: bytes, timestamp: str, signature: str, now: float | None = None
) -> bool:
    # https://docs.slack.dev/authentication/verifying-requests-from-slack/
    if not timestamp.isascii() or not timestamp.isdigit() or not signature.isascii():
        return False
    try:
        if abs((time.time() if now is None else now) - int(timestamp)) > 300:
            return False
    except (ValueError, TypeError):
        return False
    base = b"v0:" + timestamp.encode("ascii") + b":" + body
    expected = "v0=" + hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


class SlackFailure(Exception):
    def __init__(self, retryable: bool = False, code: str = "unknown_error"):
        super().__init__("Slack API 요청에 실패했습니다. 토큰 값과 원문은 출력하지 않습니다.")
        self.retryable = retryable
        self.code = (
            code
            if code
            in {
                "missing_scope",
                "canvas_disabled_user_team",
                "free_team_not_allowed",
                "not_allowed_token_type",
                "canvas_creation_failed",
                "internal_error",
                "ratelimited",
                "channel_not_found",
            }
            else "unknown_error"
        )


class SlackAPI:
    def __init__(self, token: str):
        self.token = token

    async def download(self, url: str, maximum: int) -> bytes:
        # https://docs.slack.dev/reference/objects/file-object/#authentication
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or target.hostname != "files.slack.com"
            or target.port not in {None, 443}
            or target.username
            or target.password
        ):
            raise ValueError("Slack 파일 다운로드 주소가 아닙니다.")
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
                async with client.stream(
                    "GET", url, headers={"Authorization": "Bearer " + self.token}
                ) as response:
                    if response.status_code != 200:
                        raise SlackFailure(
                            response.status_code == 429 or response.status_code >= 500
                        )
                    data = bytearray()
                    async for part in response.aiter_bytes():
                        data.extend(part)
                        if len(data) > maximum:
                            raise ValueError("전사본 크기 제한을 초과했습니다.")
                    return bytes(data)
        except httpx.HTTPError:
            raise SlackFailure(True) from None

    async def call(self, method: str, **payload: Any) -> dict[str, Any]:
        # 문서에 있는 메서드만 사용하며 사용자 URL로 토큰을 전송하지 않습니다.
        # https://docs.slack.dev/reference/methods/files.info/
        # https://docs.slack.dev/reference/methods/chat.postMessage/
        # https://docs.slack.dev/reference/methods/views.open/
        if method not in {
            "auth.test",
            "files.info",
            "chat.postMessage",
            "views.open",
            "views.update",
            "canvases.create",
            "canvases.edit",
            "canvases.access.set",
        }:
            raise ValueError("허용되지 않은 Slack 메서드입니다.")
        try:
            async with httpx.AsyncClient(
                timeout=15.0 if method.startswith("canvases.") else 2.0, follow_redirects=False
            ) as client:
                headers = {"Authorization": "Bearer " + self.token}
                if method == "files.info":
                    # files.info는 JSON 본문 대신 GET 쿼리 매개변수를 사용합니다.
                    response = await client.get(
                        "https://slack.com/api/" + method, headers=headers, params=payload
                    )
                else:
                    response = await client.post(
                        "https://slack.com/api/" + method, headers=headers, json=payload
                    )
            if response.status_code == 429 or response.status_code >= 500:
                raise SlackFailure(retryable=True)
            if response.status_code != 200:
                raise SlackFailure()
            result = response.json()
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise SlackFailure(
                    retryable=result.get("error") in {"internal_error", "ratelimited"}
                    if isinstance(result, dict)
                    else False,
                    code=result.get("error", "unknown_error")
                    if isinstance(result, dict)
                    else "unknown_error",
                )
            return result
        except httpx.HTTPError:
            raise SlackFailure(retryable=True) from None
        except ValueError:
            raise SlackFailure() from None
