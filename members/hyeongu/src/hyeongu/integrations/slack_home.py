"""Slack 앱의 홈 탭 모양: 승인할 회의와, 모든 회의의 내 업무 (D40)."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from hyeongu.core.tasks import Task
from hyeongu.integrations.slack_blocks import (
    MAX_TEXT,
    Block,
    context,
    divider,
    escape,
    header,
    plain,
    section,
    source,
)
from hyeongu.integrations.slack_tasks import describe, status_menu

MAX_WAITING = 10
MAX_TASKS = 40  # 홈 탭은 블록 100개까지다. 업무 하나에 두 개를 쓸 수 있다


@dataclass(frozen=True)
class WaitingMeeting:
    title: str
    project: str | None
    held_on: date | None
    link: str | None  # 승인 메시지 주소


def home_blocks(
    waiting: Sequence[WaitingMeeting],
    tasks: Sequence[tuple[Task, str | None, str]],
    notice: str | None = None,
    drawn: str = "",
) -> list[Block]:
    """tasks는 업무, 프로젝트 이름, 회의 이름. drawn은 그릴 때마다 다른 값이다.

    block_id가 같으면 Slack이 반영하지 못한 선택을 그대로 보여 주므로 drawn을 넣어 바꾼다.
    """
    blocks = [section(f"⚠️ {escape(notice)}")] if notice else []

    if waiting:
        blocks.append(header(f"📝 승인할 회의 {len(waiting)}개"))
        blocks += [waiting_block(number, w) for number, w in enumerate(waiting[:MAX_WAITING])]
        if len(waiting) > MAX_WAITING:
            blocks.append(context(f"외 {len(waiting) - MAX_WAITING}개는 메시지 탭에서 봐 주세요."))
        blocks.append(divider())

    blocks.append(header(f"📋 내 업무 {len(tasks)}개"))
    guide = "모든 회의에서 맡은 업무입니다. 완료하거나 취소한 업무는 여기서 빠지고, 회의별 DM에는 남습니다."
    blocks.append(context(guide if tasks else "아직 끝나지 않은 업무가 없습니다."))

    for task, project, meeting in tasks[:MAX_TASKS]:
        text = f"{describe(task, True)}   🗂️ {source(project, meeting)}"
        block_id = f"home:{task.run_id}:{task.number}:{drawn}"
        blocks.append(section(text[:MAX_TEXT]) | status_menu(task) | {"block_id": block_id})
        if task.warning:
            blocks.append(context(f"⚠️ {escape(task.warning)}"))

    if len(tasks) > MAX_TASKS:
        blocks.append(context(f"외 {len(tasks) - MAX_TASKS}개는 Notion 업무 표에서 봐 주세요."))

    return blocks


def waiting_block(number: int, meeting: WaitingMeeting) -> Block:
    block = section(
        f"*{source(meeting.project, meeting.title)}*\n📅 {meeting.held_on or '날짜 없음'}"
    )

    if meeting.link:
        block["accessory"] = {
            "type": "button",
            "text": plain("메시지 열기"),
            "url": meeting.link,
            "action_id": f"open_approval:{number}",
        }

    return block
