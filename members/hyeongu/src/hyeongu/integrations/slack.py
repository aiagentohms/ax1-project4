"""Slack 메시지 보내기·고치기와 요청 서명 검증."""

import hashlib
import hmac
import time
from typing import Any
from uuid import UUID

import httpx

from hyeongu.core import http
from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.http import ExternalError

API = "https://slack.com/api"
SERVICE = "slack"
MAX_AGE = 300  # 이보다 오래된 요청은 받지 않는다(초). 훔친 요청을 다시 보내는 것을 막는다


def require_settings() -> tuple[str, str, str]:
    """봇 토큰, 서명 비밀, 채널 ID. 하나라도 없으면 예외."""
    token, secret = settings.slack_bot_token, settings.slack_signing_secret
    channel = settings.slack_channel_id

    if not token or not secret or not channel:
        raise ValueError(
            "SLACK_BOT_TOKEN, SLACK_SIGNING_SECRET, SLACK_CHANNEL_ID가 필요합니다. "
            ".env를 확인하세요."
        )

    return token.get_secret_value(), secret.get_secret_value(), channel


def post_message(
    pool: Pool, run_id: UUID, channel: str, text: str, blocks: list[dict[str, Any]]
) -> str:
    """메시지를 보내고 ts를 돌려준다. ts는 나중에 메시지를 고칠 때 쓴다."""
    body = {"channel": channel, "text": text, "blocks": blocks}

    return slack(pool, run_id, "chat.postMessage", body)["ts"]


def update_message(
    pool: Pool, run_id: UUID, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
) -> None:
    """메시지를 통째로 바꾼다."""
    body = {"channel": channel, "ts": ts, "text": text, "blocks": blocks}
    slack(pool, run_id, "chat.update", body)


def slack(pool: Pool, run_id: UUID, method: str, body: dict[str, Any]) -> dict[str, Any]:
    token, _, _ = require_settings()
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{API}/{method}"
    answer = http.call(pool, run_id, "POST", url, headers=headers, json=body, write=True)

    if not answer.get("ok"):  # Slack은 실패해도 HTTP 200을 보낸다
        raise ExternalError(f"Slack {method}: {answer.get('error', '알 수 없는 오류')}")

    return answer


def reply_privately(response_url: str, text: str) -> None:
    """버튼을 누른 사람에게만 보이는 답. 실패해도 처리 결과에는 영향이 없다.

    response_url은 주소 자체가 비밀이라 감사로그에 남기지 않는다.
    """
    if not response_url.startswith("https://hooks.slack.com/"):
        return

    body = {"response_type": "ephemeral", "replace_original": False, "text": text}

    try:
        http.client.post(response_url, json=body)
    except httpx.HTTPError:
        pass


def is_signed(body: bytes, timestamp: str, signature: str) -> bool:
    """Slack이 보낸 요청인지 서명으로 확인한다."""
    _, secret, _ = require_settings()

    try:
        age = abs(time.time() - int(timestamp))
    except ValueError:
        return False

    if age > MAX_AGE:
        return False

    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()

    return hmac.compare_digest(expected.encode(), signature.encode())
