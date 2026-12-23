"""할 일 메시지의 모양: 채널의 현황과 담당자 DM."""

from typing import Any
from uuid import UUID

from hyeongu.core.tasks import STATUSES, Task
from hyeongu.integrations.slack_views import MAX_TEXT, escape, plain, section

MAX_TASKS = 45  # 메시지 하나는 블록 50개까지
ACTION = "task_status"
MARKS = dict(zip(STATUSES, ("⬜", "▶️", "✅", "⏸️", "🚫"), strict=True))


def board_blocks(title: str, tasks: list[Task]) -> list[dict[str, Any]]:
    """채널에 보내는 현황. Slack에 연결하지 않은 담당자의 할 일만 여기서 바꾼다."""
    guide = "선택 칸이 있는 업무는 여기서, 나머지는 담당자가 DM에서 바꿉니다."

    return task_blocks(f"📋 *{escape(title)}* 업무 현황 {len(tasks)}개\n{guide}", tasks, False)


def todo_blocks(title: str, tasks: list[Task]) -> list[dict[str, Any]]:
    """담당자 한 명에게 보내는 DM."""
    return task_blocks(f"📋 *{escape(title)}* 내 업무 {len(tasks)}개", tasks, True)


def task_blocks(header: str, tasks: list[Task], is_dm: bool) -> list[dict[str, Any]]:
    blocks = [section(header)]

    for task in tasks[:MAX_TASKS]:
        block = section(describe(task, is_dm)[:MAX_TEXT])
        blocks.append(block | status_menu(task) if is_dm or task.user_id is None else block)

    if len(tasks) > MAX_TASKS:
        blocks.append(section(f"외 {len(tasks) - MAX_TASKS}개는 Notion 업무 표에서 봐 주세요."))

    return blocks


def describe(task: Task, is_dm: bool) -> str:
    due = f"{task.due.month}/{task.due.day}" if task.due else "기한 없음"
    owner = f"<@{task.user_id}>" if task.user_id else escape(task.owner or "담당자 없음")
    parts = [escape(task.title), due] if is_dm else [escape(task.title), owner, due]
    text = f"{MARKS[task.status]} {' · '.join(parts)} · *{task.status}*"

    if task.changed_by and task.user_id is None:  # 누구나 바꿀 수 있으므로 누가 바꿨는지 보인다
        text += f" (<@{task.changed_by}>)"
    if task.warning:
        text += f"\n⚠️ {escape(task.warning)}"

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
