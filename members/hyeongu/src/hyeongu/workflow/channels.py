"""프로젝트마다 하나씩 두는 Slack 채널. 만들지 못해도 회의 처리는 계속한다."""

import logging
import re
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool, open_pool
from hyeongu.core.http import ExternalError, UnknownResultError
from hyeongu.core.meetings import get_project, project_channel, save_channel
from hyeongu.integrations import slack
from hyeongu.integrations.slack_views import escape, section

logger = logging.getLogger("uvicorn.error")
PREFIX = "dispatch-"


def open_channel(project_id: UUID) -> None:
    """프로젝트를 만든 직후 채널을 준비한다. 실패하면 다음 회의를 올릴 때 다시 한다."""
    try:
        with open_pool() as pool:
            ensure_channel(pool, project_id)
    except Exception:
        logger.exception("프로젝트 채널을 준비하지 못함: %s", project_id)


def ensure_channel(pool: Pool, project_id: UUID) -> str | None:
    """프로젝트 채널의 ID. 없으면 만들고 참여자를 초대한다. 만들지 못하면 None."""
    project = get_project(pool, project_id)

    if project.channel_id:
        return project.channel_id

    try:
        channel = create_channel(pool, project_id, project.name)
    except ExternalError as e:
        log(pool, None, "channel_create_failed", str(e), {"project_id": str(project_id)})
        return None

    save_channel(pool, project_id, channel)
    log(pool, None, "channel_created", None, {"project_id": str(project_id), "channel": channel})
    invite(pool, None, channel, project.user_ids)

    return channel


def create_channel(pool: Pool, project_id: UUID, project_name: str) -> str:
    key = str(project_id)[:8]

    try:
        return create_or_find(pool, channel_name(project_name, key), key)
    except slack.SlackError as e:
        if not e.code.startswith("invalid_name"):
            raise

    # Slack이 받지 않는 글자가 있으면 프로젝트 이름은 채널의 첫 메시지에 적는다
    channel = create_or_find(pool, f"{PREFIX}{key}", key)
    text = f"*{escape(project_name)}* 프로젝트 채널입니다."

    try:
        slack.post_message(pool, None, channel, text, [section(text)])
    except ExternalError as e:
        log(pool, None, "channel_intro_failed", str(e), {"channel": channel})

    return channel


def create_or_find(pool: Pool, name: str, key: str) -> str:
    """채널을 만든다. 이미 만들었거나 만들었는지 모르면 찾아본다 (T6).

    이름 끝의 key가 프로젝트마다 달라서, 찾은 채널은 이 프로젝트의 것이다.
    """
    try:
        return slack.create_channel(pool, name)
    except UnknownResultError:
        found = slack.find_channel(pool, PREFIX, key)
        if found is None:
            raise
    except slack.SlackError as e:
        if e.code != "name_taken":
            raise
        found = slack.find_channel(pool, PREFIX, key)
        if found is None:
            raise

    return found


def channel_name(project_name: str, key: str) -> str:
    """`결제 개편` → `dispatch-결제-개편-3f2a91bc`. Slack 제한은 80자다."""
    name = re.sub(r"[\W_]+", "-", project_name.lower())[:60].strip("-")

    return f"{PREFIX}{name}-{key}" if name else f"{PREFIX}{key}"


def invite(pool: Pool, run_id: UUID | None, channel: str, user_ids: list[str]) -> None:
    """이미 들어온 사람은 건너뛴다. 초대하지 못한 사람은 감사로그에 남긴다."""
    try:
        failed = slack.invite_users(pool, run_id, channel, list(dict.fromkeys(user_ids)))
    except ExternalError as e:
        log(pool, run_id, "channel_invite_failed", str(e), {"channel": channel})
        return

    if failed:
        detail = {"channel": channel, "users": failed}
        log(pool, run_id, "channel_invite_failed", "일부를 초대하지 못했습니다.", detail)


def channel_for(pool: Pool, run_id: UUID) -> str:
    """이 실행의 메시지를 보낼 채널. 프로젝트 채널이 없으면 기본 채널."""
    _, _, default = slack.require_settings()

    return project_channel(pool, run_id) or default


def log(pool: Pool, run_id: UUID | None, action: str, error: str | None, detail: dict) -> None:
    with pool.connection() as conn:
        write_log(conn, action, run_id=run_id, error=error, detail=detail)
