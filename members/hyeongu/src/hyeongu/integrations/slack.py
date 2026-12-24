"""Slack 메시지, 입력창, 채널, 파일 내려받기와 요청 서명 검증."""

import hashlib
import hmac
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx

from hyeongu.core import http
from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.http import ExternalError, UnknownResultError

API = "https://slack.com/api"
FILE_HOST = "files.slack.com"
SERVICE = "slack"
MAX_AGE = 300  # 이보다 오래된 요청은 받지 않는다(초). 훔친 요청을 다시 보내는 것을 막는다


class SlackError(ExternalError):
    """Slack이 요청을 거절했다. code는 `name_taken` 같은 Slack 오류 이름."""

    def __init__(self, message: str, code: str, answer: dict[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.answer = answer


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
    pool: Pool, run_id: UUID | None, channel: str, text: str, blocks: list[dict[str, Any]]
) -> tuple[str, str]:
    """메시지를 보내고 채널 ID와 ts를 돌려준다. 둘 다 나중에 메시지를 고칠 때 쓴다.

    channel에 사용자 ID를 넣으면 DM으로 간다. 고칠 때는 돌려받은 DM 채널 ID를 써야 한다.
    """
    body = {"channel": channel, "text": text, "blocks": blocks}
    answer = slack(pool, run_id, "chat.postMessage", body)

    return answer["channel"], answer["ts"]


def update_message(
    pool: Pool, run_id: UUID, channel: str, ts: str, text: str, blocks: list[dict[str, Any]]
) -> None:
    """메시지를 통째로 바꾼다."""
    body = {"channel": channel, "ts": ts, "text": text, "blocks": blocks}
    slack(pool, run_id, "chat.update", body)


def delete_message(pool: Pool, run_id: UUID, channel: str, ts: str) -> None:
    slack(pool, run_id, "chat.delete", {"channel": channel, "ts": ts})


def message_link(pool: Pool, channel: str, ts: str) -> str:
    """누르면 그 메시지로 가는 주소."""
    params = {"channel": channel, "message_ts": ts}

    return get(pool, None, "chat.getPermalink", params)["permalink"]


def publish_home(pool: Pool, user_id: str, blocks: list[dict[str, Any]]) -> None:
    """이 사람의 홈 탭을 통째로 바꾼다."""
    view = {"type": "home", "blocks": blocks}
    slack(pool, None, "views.publish", {"user_id": user_id, "view": view})


def open_view(pool: Pool, trigger_id: str, view: dict[str, Any]) -> None:
    """입력창을 연다. trigger_id는 누른 뒤 3초 동안만 쓸 수 있다."""
    slack(pool, None, "views.open", {"trigger_id": trigger_id, "view": view})


def update_view(pool: Pool, view_id: str, view: dict[str, Any]) -> None:
    """열려 있는 입력창을 바꾼다. block_id가 같은 칸은 입력한 값이 남는다."""
    slack(pool, None, "views.update", {"view_id": view_id, "view": view})


def create_channel(pool: Pool, name: str) -> str:
    """공개 채널을 만들고 ID를 돌려준다. 만든 봇은 채널에 들어가 있다."""
    return slack(pool, None, "conversations.create", {"name": name})["channel"]["id"]


def bot_user_id(pool: Pool) -> str:
    return get(pool, None, "auth.test", {})["user_id"]


def find_channel(pool: Pool, name: str) -> tuple[str, str] | None:
    """이 이름을 쓰는 공개 채널의 ID와 만든 사용자. 보관한 채널은 뺀다."""
    params = {"types": "public_channel", "exclude_archived": "true", "limit": "200"}

    while True:
        answer = get(pool, None, "conversations.list", params)

        for channel in answer["channels"]:
            if channel["name"] == name:
                return channel["id"], channel["creator"]

        cursor = answer.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            return None
        params = {**params, "cursor": cursor}


def archive_channel(pool: Pool, channel: str) -> None:
    """채널을 보관한다. 이미 보관했거나 지운 채널이면 그대로 둔다."""
    try:
        slack(pool, None, "conversations.archive", {"channel": channel})
    except UnknownResultError:  # 다시 보내지 않고 보관됐는지 본다 (T6)
        info = get(pool, None, "conversations.info", {"channel": channel})
        if not info["channel"]["is_archived"]:
            raise
    except SlackError as e:
        if e.code not in ("already_archived", "channel_not_found"):
            raise


def invite_users(
    pool: Pool, run_id: UUID | None, channel: str, user_ids: list[str]
) -> dict[str, str]:
    """채널에 초대한다. 초대하지 못한 사람 → 이유. 이미 들어온 사람은 뺀다."""
    body = {"channel": channel, "users": ",".join(user_ids), "force": True}

    try:
        answer = slack(pool, run_id, "conversations.invite", body)
    except SlackError as e:
        if e.code == "already_in_channel":
            return {}
        if not e.answer.get("errors"):
            raise
        answer = e.answer

    return {
        error.get("user", "?"): error["error"]
        for error in answer.get("errors", [])
        if error["error"] != "already_in_channel"
    }


def download_file(
    pool: Pool, run_id: UUID, file_id: str, check: Callable[[str, int], None]
) -> tuple[str, bytes]:
    """입력창에 올린 파일의 이름과 내용. 이름과 크기를 check로 본 뒤에 내려받는다."""
    token, _, _ = require_settings()
    headers = {"Authorization": f"Bearer {token}"}
    file = get(pool, run_id, "files.info", {"file": file_id})["file"]
    check(file["name"], file.get("size", 0))
    link = file["url_private_download"]

    if httpx.URL(link).host != FILE_HOST:  # 다른 곳에 봇 토큰을 보내지 않는다
        raise ExternalError("Slack이 준 파일 주소가 아닙니다.")

    data = http.call(pool, run_id, "GET", link, headers=headers, write=False, read=read_file)

    check(file["name"], len(data))

    return file["name"], data


def read_file(response: httpx.Response) -> bytes:
    # 권한이 없으면 오류 코드 대신 로그인 화면(HTML)을 보낸다
    if response.headers.get("Content-Type", "").startswith("text/html"):
        raise ValueError("로그인 화면")

    return response.content


def get(
    pool: Pool, run_id: UUID | None, method: str, params: dict[str, str]
) -> dict[str, Any]:
    token, _, _ = require_settings()
    headers = {"Authorization": f"Bearer {token}"}
    url = str(httpx.URL(f"{API}/{method}", params=params))

    return checked(method, http.call(pool, run_id, "GET", url, headers=headers, write=False))


def slack(pool: Pool, run_id: UUID | None, method: str, body: dict[str, Any]) -> dict[str, Any]:
    token, _, _ = require_settings()
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{API}/{method}"

    return checked(
        method, http.call(pool, run_id, "POST", url, headers=headers, json=body, write=True)
    )


def checked(method: str, answer: dict[str, Any]) -> dict[str, Any]:
    if not answer.get("ok"):  # Slack은 실패해도 HTTP 200을 보낸다
        hints = answer.get("response_metadata", {}).get("messages", [])
        code = answer.get("error", "알 수 없는 오류")
        reason = " / ".join([code, *hints])
        raise SlackError(f"Slack {method}: {reason}", code, answer)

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
