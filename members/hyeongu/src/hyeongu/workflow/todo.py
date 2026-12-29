"""등록한 할 일을 Slack으로 알리고, 담당자가 바꾼 상태를 외부 서비스에 반영한다 (D27)."""

import logging
from typing import Any
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool, open_pool
from hyeongu.core.external_items import get_item, list_items, mark_item, plan_item
from hyeongu.core.http import ChangedError, ExternalError
from hyeongu.core.meetings import get_upload, project_name
from hyeongu.core.tasks import (
    CANCELED,
    Task,
    change_task,
    get_task,
    list_tasks,
    set_warning,
    task_lock,
)
from hyeongu.integrations import calendar, notion, notion_pages, slack
from hyeongu.integrations.slack_tasks import board_blocks, todo_blocks
from hyeongu.workflow.channels import channel_for
from hyeongu.workflow.home import refresh_home
from shared.schemas.result import ActionItem

logger = logging.getLogger("uvicorn.error")


def send_tasks(pool: Pool, run_id: UUID, title: str, again: bool = False) -> bool:
    """채널에 현황을, 연결된 담당자에게 DM을 보낸다. 모두 보냈으면 True.

    보내지 못해도 예외를 내지 않는다. 할 일은 이미 등록됐다.
    again=True면 이미 보냈거나 보냈는지 모르는 것도 새로 보낸다.
    """
    tasks = list_tasks(pool, run_id)

    if not tasks:
        return True

    users = dict.fromkeys(task.user_id for task in tasks if task.user_id)
    targets = [(None, channel_for(pool, run_id)), *((user, user) for user in users)]
    sent = [send(pool, run_id, title, tasks, user, to, again) for user, to in targets]

    for user_id in users:
        refresh_home(pool, user_id)

    return all(sent)


def send(
    pool: Pool,
    run_id: UUID,
    title: str,
    tasks: list[Task],
    user_id: str | None,
    to: str,
    again: bool,
) -> bool:
    """메시지 하나를 보낸다. user_id가 None이면 채널 현황."""
    payload = {"channel": to, "title": title}
    item, created = plan_item(pool, run_id, slack.SERVICE, message_key(run_id, user_id), payload)

    if not created and not again:
        # 전에 보내다가 꺼졌으면 갔는지 알 수 없다. 두 번 보내지 않는다
        return item.status == "생성됨"

    text, blocks = draw(pool, run_id, title, tasks, user_id)

    try:
        channel, ts = slack.post_message(pool, run_id, to, text, blocks)
    except ExternalError as e:
        log(pool, run_id, "task_message_failed", str(e))
        return False

    mark_item(pool, item, "생성됨", ts, {**payload, "channel": channel})

    return True


def refresh(pool: Pool, run_id: UUID, user_id: str | None) -> None:
    """보낸 메시지를 지금 상태로 다시 그린다. 실패해도 상태는 그대로다."""
    item = get_item(pool, slack.SERVICE, message_key(run_id, user_id))

    if item is None or item.external_id is None:
        return

    text, blocks = draw(pool, run_id, item.payload["title"], list_tasks(pool, run_id), user_id)

    try:
        slack.update_message(
            pool, run_id, item.payload["channel"], item.external_id, text, blocks
        )
    except ExternalError as e:
        log(pool, run_id, "task_message_failed", str(e))


def message_key(run_id: UUID, user_id: str | None) -> str:
    return f"{run_id}:board" if user_id is None else f"{run_id}:todo:{user_id}"


def draw(
    pool: Pool, run_id: UUID, title: str, tasks: list[Task], user_id: str | None
) -> tuple[str, list[dict[str, Any]]]:
    if user_id is None:
        return f"업무 현황: {title}", board_blocks(title, tasks)

    mine = [task for task in tasks if task.user_id == user_id]

    return f"내 업무 {len(mine)}개: {title}", todo_blocks(title, mine, project_name(pool, run_id))


def choose_status(
    run_id: UUID, number: int, status: str, user_id: str, response_url: str
) -> None:
    """선택 칸에서 상태를 골랐다. 처리하지 못하면 고른 사람에게만 이유를 알린다."""
    try:
        with open_pool() as pool, task_lock(pool, run_id):
            reason = update_status(pool, run_id, number, status, user_id)
    except Exception:
        logger.exception("할 일 상태를 바꾸지 못함: %s:%s", run_id, number)
        reason = "처리하다가 오류가 났습니다. 다시 골라 주세요."

    if reason and response_url:
        slack.reply_privately(response_url, reason)
    elif reason:  # 홈 탭에서 골랐다. 답을 보낼 주소가 없어 홈 탭 맨 위에 보여 준다
        with open_pool() as pool:
            refresh_home(pool, user_id, reason)


def update_status(
    pool: Pool, run_id: UUID, number: int, status: str, user_id: str
) -> str | None:
    """권한을 확인하고 상태를 바꾼다. 바꾸지 않았으면 그 이유."""
    task = get_task(pool, run_id, number)

    if task is None:
        return "없는 업무입니다."

    # 연결하지 않은 담당자는 본인인지 확인할 수 없어 채널에 있는 누구나 바꿀 수 있다
    if task.user_id and task.user_id != user_id:
        log(pool, run_id, "task_change_refused", "담당자가 아닙니다.", user_id, number)
        return "담당자만 바꿀 수 있습니다."

    if task.status == status and task.warning is None:
        return None  # 같은 요청이 두 번 왔다 (T4)

    change_task(pool, task, status, user_id)
    reflect(pool, run_id, number)
    refresh(pool, run_id, None)

    if task.user_id:
        refresh(pool, run_id, task.user_id)
        refresh_home(pool, task.user_id)

    return None


def reflect(pool: Pool, run_id: UUID, number: int) -> str | None:
    """저장한 업무를 외부 서비스에 반영한다. 반영하지 못한 것이 있으면 보여 줄 말."""
    task = get_task(pool, run_id, number)
    assert task is not None

    warning = sync(pool, task)
    set_warning(pool, task, warning)

    return warning


def sync(pool: Pool, task: Task) -> str | None:
    """Notion과 Calendar를 업무의 지금 값에 맞춘다. 맞추지 못한 것이 있으면 보여 줄 말."""
    failed = []

    try:
        sync_page(pool, task)
    except ChangedError as e:
        log(pool, task.run_id, "task_sync_failed", str(e), number=task.number)
        failed.append("사람이 고친 Notion 칸은 그대로 두었습니다. 직접 바꿔 주세요.")
    except ExternalError as e:
        log(pool, task.run_id, "task_sync_failed", str(e), number=task.number)
        failed.append("Notion에 반영하지 못했습니다.")

    try:
        sync_event(pool, task)
    except ExternalError as e:
        log(pool, task.run_id, "task_sync_failed", str(e), number=task.number)
        failed.append(
            "Calendar 일정에 반영하지 못했습니다. 사람이 고친 일정이면 직접 바꿔 주세요."
        )

    return " ".join(failed) or None


def sync_page(pool: Pool, task: Task) -> None:
    page = get_item(pool, notion.SERVICE, f"{task.run_id}:{task.number}")

    if page is None:
        return

    wanted = {
        "상태": task.status,
        "담당자": task.owner,
        "마감일": task.due.isoformat() if task.due else None,
        "calendar_event_id": calendar.event_id(task.run_id, task.number) if task.due else "",
    }
    notion_pages.change_task(pool, page, wanted)


def sync_event(pool: Pool, task: Task) -> None:
    """취소면 일정을 지우고, 아니면 일정이 있게 하고 제목과 날짜를 맞춘다."""
    event = get_item(pool, calendar.SERVICE, f"{task.run_id}:{task.number}")

    if task.status == CANCELED:
        if event and event.status == "생성됨":
            calendar.undo_event(pool, event)
        return

    if task.due is None:
        return

    if event is None or event.status == "예정":  # 기한이 없던 업무에 기한이 생겼다
        item = ActionItem(
            task=task.title, owner=task.owner, due=task.due, status="확정", evidence="-"
        )
        event = calendar.write_event(pool, task.run_id, task.number, item)
        calendar.check_event(pool, event)
    elif event.status == "되돌림":
        event = calendar.restore_event(pool, event)

    calendar.edit_event(pool, event, calendar.event_payload(task.title, task.owner, task.due))


def announce(pool: Pool, run_id: UUID, number: int) -> None:
    """다음 회의에서 업무가 바뀌었다. 보낸 메시지를 모두 고치고, 새 담당자에게는 DM을 보낸다."""
    refresh(pool, run_id, None)
    prefix = message_key(run_id, "")
    users = [
        item.item_key.removeprefix(prefix)
        for item in list_items(pool, run_id)
        if item.item_key.startswith(prefix)
    ]

    for user_id in users:
        refresh(pool, run_id, user_id)

    task = get_task(pool, run_id, number)
    meeting = get_upload(pool, run_id)

    if task and task.user_id and task.user_id not in users and meeting:
        user_id = task.user_id
        send(pool, run_id, meeting.title, list_tasks(pool, run_id), user_id, user_id, False)
        users.append(user_id)

    for user_id in users:
        refresh_home(pool, user_id)


def log(
    pool: Pool,
    run_id: UUID,
    action: str,
    error: str,
    actor: str | None = None,
    number: int | None = None,
) -> None:
    detail = {"number": number} if number else None

    with pool.connection() as conn:
        write_log(conn, action, run_id=run_id, actor=actor, error=error, detail=detail)
