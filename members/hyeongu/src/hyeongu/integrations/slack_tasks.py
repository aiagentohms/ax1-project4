"""할 일 메시지의 모양: 채널의 현황과 담당자 DM."""

from typing import Any
from uuid import UUID

from hyeongu.core.tasks import CANCELED, STATUSES, Task
from hyeongu.integrations.slack_blocks import (
    MAX_BLOCKS,
    MAX_TEXT,
    Block,
    context,
    divider,
    escape,
    header,
    plain,
    section,
    source,
    with_note,
)

MAX_TASKS = 45  # 메시지 하나는 블록 50개까지
ACTION = "task_status"
DONE = "완료"
MARKS = dict(zip(STATUSES, ("⬜", "▶️", "✅", "⏸️", "🚫"), strict=True))


def board_blocks(title: str, tasks: list[Task]) -> list[Block]:
    """채널에 보내는 현황. Slack에 연결하지 않은 담당자의 할 일만 여기서 바꾼다."""
    guide = "선택 칸이 있는 업무는 여기서, 나머지는 담당자가 DM에서 바꿉니다."

    return task_blocks("업무 현황", escape(title), guide, tasks, False)


def todo_blocks(title: str, tasks: list[Task], project: str | None = None) -> list[Block]:
    """담당자 한 명에게 보내는 DM."""
    guide = "상태를 바꾸면 Notion에도 반영됩니다. 취소하면 Calendar 일정도 지웁니다."

    return task_blocks("내 업무", source(project, title), guide, tasks, True)


def task_blocks(name: str, about: str, guide: str, tasks: list[Task], is_dm: bool) -> list[Block]:
    top = [
        header(f"📋 {name} {len(tasks)}개"),
        context(f"*{about}* · {guide}"),
        divider(),
    ]
    shown = tasks[:MAX_TASKS]
    # 경고를 따로 붙이면 블록이 넘칠 때는 업무 글 안에 넣는다
    compact = len(top) + len(shown) + sum(task.warning is not None for task in shown) >= MAX_BLOCKS
    blocks = top

    for task in shown:
        block = section(describe(task, is_dm)[:MAX_TEXT])
        if is_dm or task.user_id is None:
            block |= status_menu(task)
        blocks += with_note(block, f"⚠️ {escape(task.warning)}" if task.warning else None, compact)

    if len(tasks) > MAX_TASKS:
        blocks.append(section(f"외 {len(tasks) - MAX_TASKS}개는 Notion 업무 표에서 봐 주세요."))

    return blocks


def describe(task: Task, is_dm: bool) -> str:
    """업무명과, 담당자·기한·상태를 두 줄로 적는다. DM은 본인 것이고 선택 칸에 상태가 보인다."""
    line = "~" if task.status in (DONE, CANCELED) else "*"  # 끝난 업무는 취소선
    due = f"📅 {task.due.month}/{task.due.day}" if task.due else "📅 기한 없음"
    text = f"{MARKS[task.status]} {line}{escape(task.title)}{line}\n"

    if is_dm:
        return text + due

    owner = f"<@{task.user_id}>" if task.user_id else escape(task.owner or "담당자 없음")
    text += f"👤 {owner}   {due}   {task.status}"

    if task.changed_by and task.user_id is None:  # 누구나 바꿀 수 있으므로 누가 바꿨는지 보인다
        text += f" (<@{task.changed_by}>)"

    return text


def status_menu(task: Task) -> dict[str, Any]:
    options = [
        {"text": plain(status), "value": f"{task.run_id}:{task.number}:{status}"}
        for status in STATUSES
    ]

    return {
        # 바뀔 때마다 달라야 Slack이 전에 고른 값 대신 지금 상태를 보여 준다
        "block_id": f"task:{task.number}:{task.version}",
        "accessory": {
            "type": "static_select",
            "action_id": ACTION,
            "options": options,
            "initial_option": options[STATUSES.index(task.status)],
        },
    }


def read_choice(action: dict[str, Any]) -> tuple[UUID, int, str]:
    """고른 값에서 실행 ID, 할 일 번호, 상태를 읽는다. 형식이 다르면 ValueError."""
    run_id, number, status = action["selected_option"]["value"].split(":")

    if status not in STATUSES:
        raise ValueError(f"모르는 상태: {status}")

    return UUID(run_id), int(number), status
