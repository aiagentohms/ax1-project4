"""Slack 승인 메시지의 모양. DB의 지금 상태로 메시지 전체를 다시 그린다."""

from datetime import datetime
from typing import Any
from uuid import UUID

from hyeongu.core.meetings import DECIDER
from hyeongu.models import Extraction, Meeting
from shared.schemas.result import ActionItem, Note

MAX_TEXT = 2900  # section 하나는 3,000자까지
MAX_CHOICES = 35  # 메시지 하나는 블록 50개까지라, 담당자를 고를 수 있는 할 일 수를 제한한다

STATUS_TEXT = {
    "EXECUTING": "⏳ 등록하는 중",
    "SUCCEEDED": "✅ 등록했습니다",
    "REJECTED": "🚫 거절했습니다. 아무것도 등록하지 않았습니다",
    "FAILED": "❌ 실패했습니다",
    "MANUAL_REQUIRED": "⚠️ 등록하다가 멈췄습니다. 사람이 확인해야 합니다",
}


def approval_blocks(
    run_id: UUID,
    status: str,
    approver_id: str,
    meeting: Meeting,
    extraction: Extraction,
    decided_at: datetime | None,
    warning: str | None = None,
) -> list[dict[str, Any]]:
    """승인 대기면 버튼이 있고, 처리했으면 버튼 대신 결과가 있다."""
    waiting = status == "WAITING_APPROVAL"
    items = list(enumerate(extraction.action_items, start=1))
    confirmed = [item for _, item in items if item.status == "확정"]
    unclear = [(number, item) for number, item in items if item.status != "확정"]

    deciders = [name for name, role in meeting.attendees.items() if DECIDER in role]
    people = f"승인자: <@{approver_id}> · 결정권자: {escape(', '.join(deciders) or '없음')}"
    blocks = [section(f"*{escape(meeting.title)}* · {meeting.date}\n{people}")]
    blocks += list_sections(f"*등록할 할 일 {len(confirmed)}개*", confirmed)

    if unclear and waiting:
        guide = "담당자를 고른 것만 함께 등록합니다."
        blocks.append(section(f"*확인이 필요한 할 일 {len(unclear)}개*\n{guide}"))
        names = list(meeting.attendees)
        blocks += [choice(number, item, names) for number, item in unclear[:MAX_CHOICES]]

        if len(unclear) > MAX_CHOICES:
            rest = len(unclear) - MAX_CHOICES
            blocks.append(section(f"외 {rest}개는 여기서 고를 수 없습니다. 회의 페이지에 남습니다."))
    elif unclear:
        title = f"*등록하지 않은 할 일 {len(unclear)}개*"
        blocks += list_sections(title, [item for _, item in unclear])

    # 승인하면 회의 페이지에 적히므로, 할 일이 아니어도 보고 승인하게 한다
    blocks.append(note_section("결정", extraction.decisions))
    blocks.append(note_section("미결", extraction.open_items))

    if warning:  # 누르기 직전에 보이게 버튼 바로 위에 둔다
        blocks.append(section(f"⚠️ {warning}"))

    if waiting:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    button("승인", "approve", run_id, "primary"),
                    button("거절", "reject", run_id, "danger"),
                ],
            }
        )
    else:
        at = f" · {decided_at.astimezone():%m-%d %H:%M}" if decided_at else ""
        blocks.append(section(f"{STATUS_TEXT.get(status, status)} · <@{approver_id}>{at}"))

    return blocks


def list_sections(title: str, items: list[ActionItem]) -> list[dict[str, Any]]:
    """제목과 할 일 목록. 길면 section을 나눈다."""
    texts = [title]

    for item in items:
        line = f"• {describe(item)}"[:MAX_TEXT]
        if len(texts[-1]) + len(line) + 1 > MAX_TEXT:
            texts.append(line)
        else:
            texts[-1] += f"\n{line}"

    return [section(text) for text in texts]


def note_section(title: str, notes: list[Note]) -> dict[str, Any]:
    """결정이나 미결 목록. section 하나에 들어가지 않으면 나머지는 개수만 적는다."""
    text = f"*{title} {len(notes)}개*"

    for shown, note in enumerate(notes):
        line = f"\n• {escape(note.text)}"
        rest = f"\n외 {len(notes) - shown}개"
        if len(text) + len(line) + len(rest) > MAX_TEXT:
            return section(text + rest)
        text += line

    return section(text)


def choice(number: int, item: ActionItem, names: list[str]) -> dict[str, Any]:
    """담당자를 고르는 칸이 붙은 할 일. 고른 값은 승인 버튼을 누를 때 함께 온다."""
    text = f"{describe(item)}\n> {escape(item.evidence)}"[:MAX_TEXT]

    return {
        **section(text),
        "block_id": f"owner:{number}",
        "accessory": {
            "type": "static_select",
            "action_id": "owner",
            "placeholder": plain("담당자 선택"),
            "options": [{"text": plain(name[:75]), "value": name} for name in names[:100]],
        },
    }


def chosen_owners(payload: dict[str, Any]) -> dict[str, str]:
    """버튼을 누를 때 함께 온 담당자 선택. 할 일 번호 → 이름."""
    owners = {}

    for block_id, actions in payload.get("state", {}).get("values", {}).items():
        kind, _, number = block_id.partition(":")
        selected = actions.get("owner", {}).get("selected_option")
        if kind == "owner" and selected:
            owners[number] = selected["value"]

    return owners


def describe(item: ActionItem) -> str:
    due = f"{item.due.month}/{item.due.day}" if item.due else "기한 없음"

    return f"{escape(item.task)} · {escape(item.owner or '담당자 없음')} · {due}"


def button(label: str, action: str, run_id: UUID, style: str) -> dict[str, Any]:
    return {
        "type": "button",
        "text": plain(label),
        "action_id": action,
        "value": str(run_id),
        "style": style,
    }


def section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def plain(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text}


def escape(text: str) -> str:
    """대본에 있는 <, >, &가 멘션이나 링크로 바뀌지 않게 한다."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
