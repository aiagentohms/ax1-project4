"""프로젝트마다 하나씩 두는 Slack 채널. 만들지 못해도 회의 처리는 계속한다."""

import logging
import re
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool, open_pool, wait_lock
from hyeongu.core.http import ExternalError, UnknownResultError
from hyeongu.core.meetings import (
    channel_in_use,
    get_project,
    project_channel,
    save_channel,
)
from hyeongu.integrations import slack
from hyeongu.integrations.slack_blocks import escape, section
from hyeongu.workflow.home import refresh_home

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
    if channel := get_project(pool, project_id).channel_id:
        return channel

    # 한 번에 하나씩 만든다. 이름이 같아지는 프로젝트 둘이 채널 하나를 함께 쓰지 않게 한다
    with wait_lock(pool, "project_channels"):
        project = get_project(pool, project_id)

        if project.channel_id:  # 기다리는 동안 다른 요청이 만들었다
            return project.channel_id
        if project.ended:
            return None

        try:
            channel = create_channel(pool, project_id, project.name)
        except ExternalError as e:
            log(pool, None, "channel_create_failed", str(e), {"project_id": str(project_id)})
            return None

        save_channel(pool, project_id, channel)

    log(pool, None, "channel_created", None, {"project_id": str(project_id), "channel": channel})
    invite(pool, None, channel, project.user_ids)

    return channel


def close_channel(project_id: UUID, user_id: str) -> None:
    """종료한 프로젝트의 업무를 홈 탭에서 빼고 채널을 보관한다.

    보관하지 못하면 종료한 사람에게 DM으로 알린다.
    """
    with open_pool() as pool:
        # 채널을 만드는 중이면 끝날 때까지 기다렸다가 보관한다
        with wait_lock(pool, "project_channels"):
            project = get_project(pool, project_id)

        for member in project.user_ids:
            refresh_home(pool, member)

        if project.channel_id is None:
            return

        detail = {"project_id": str(project_id), "channel": project.channel_id}

        try:
            slack.archive_channel(pool, project.channel_id)
            log(pool, None, "channel_archived", None, detail)
        except ExternalError as e:
            log(pool, None, "channel_archive_failed", str(e), detail)
            text = (
                f"*{escape(project.name)}* 프로젝트는 종료했지만 채널을 보관하지 못했습니다. "
                f"<#{project.channel_id}> 채널을 직접 보관해 주세요."
            )
            try:
                slack.post_message(pool, None, user_id, text, [section(text)])
            except ExternalError as e:
                log(pool, None, "channel_archive_notice_failed", str(e), detail)


def create_channel(pool: Pool, project_id: UUID, project_name: str) -> str:
    """`dispatch-결제-개편`. 다른 채널이 쓰는 이름이면 뒤에 프로젝트 ID를 붙인다."""
    key = str(project_id)[:8]
    name = channel_name(project_name)

    try:
        if name and (channel := create_or_find(pool, name)):
            return channel
        if name:
            return create_with_key(pool, f"{name}-{key}")
    except slack.SlackError as e:
        if not e.code.startswith("invalid_name"):
            raise

    # Slack이 받지 않는 글자가 있으면 프로젝트 이름은 채널의 첫 메시지에 적는다
    channel = create_with_key(pool, f"{PREFIX}{key}")
    text = f"*{escape(project_name)}* 프로젝트 채널입니다."

    try:
        slack.post_message(pool, None, channel, text, [section(text)])
    except ExternalError as e:
        log(pool, None, "channel_intro_failed", str(e), {"channel": channel})

    return channel


def create_with_key(pool: Pool, name: str) -> str:
    if channel := create_or_find(pool, name):
        return channel

    raise ExternalError(f"다른 채널이 쓰는 이름입니다: {name}")


def create_or_find(pool: Pool, name: str) -> str | None:
    """채널을 만든다. 이미 있거나 만들었는지 모르면 찾아본다 (T6).

    찾은 채널은 우리 봇이 만들었고 다른 프로젝트가 쓰지 않을 때만 쓴다. 아니면 None.
    """
    try:
        return slack.create_channel(pool, name)
    except UnknownResultError:
        found = slack.find_channel(pool, name)
        if found is None:
            raise
    except slack.SlackError as e:
        if e.code != "name_taken":
            raise
        found = slack.find_channel(pool, name)
        if found is None:  # 보관했거나 비공개인 채널이 이름을 쓰고 있다
            return None

    channel, creator = found
    is_ours = creator == slack.bot_user_id(pool) and not channel_in_use(pool, channel)

    return channel if is_ours else None


def channel_name(project_name: str) -> str | None:
    """`결제 개편` → `dispatch-결제-개편`. 쓸 수 있는 글자가 없으면 None.

    Slack 제한은 80자다. 뒤에 ID를 붙일 자리를 남긴다.
    """
    name = re.sub(r"[\W_]+", "-", project_name.lower())[:60].strip("-")

    return f"{PREFIX}{name}" if name else None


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
