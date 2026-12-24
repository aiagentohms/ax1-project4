"""Slack 승인 메시지의 모양. DB의 지금 상태로 메시지 전체를 다시 그린다."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from hyeongu.core.meetings import DECIDER
from hyeongu.models import Extraction, Meeting, TaskChange
from shared.schemas.result import ActionItem, Note

if TYPE_CHECKING:  # compensate.py가 slack을 쓰므로 타입으로만 가져온다
    from hyeongu.workflow.compensate import Leftover

MAX_TEXT = 2900  # section 하나는 3,000자까지
MAX_CHOICES = 35  # 메시지 하나는 블록 50개까지라, 선택 칸을 붙이는 할 일 수를 제한한다
REGISTER, APPLY, SKIP = "register", "apply", "skip"
NO_OWNER = "-"  # 담당자 칸의 `미등록`. 이름과 헷갈리지 않는 값이다

STATUS_TEXT = {
    "EXECUTING": "⏳ 등록하는 중",
    "SUCCEEDED": "✅ 등록했습니다",
    "REJECTED": "🚫 거절했습니다. 아무것도 등록하지 않았습니다",
    "FAILED": "❌ 실패했습니다",
    "COMPENSATING": "⏳ 등록하지 못해 되돌리는 중",
    "COMPENSATED": "↩️ 등록하지 못했습니다. 만든 것은 모두 지웠습니다. 회의를 다시 올려 주세요",
    "MANUAL_REQUIRED": "⚠️ 등록하지 못했습니다. 사람이 확인해야 합니다",
}


@dataclass(frozen=True)
class ChangeView:
    """승인 메시지에 보여 줄 이전 회의 업무의 변경."""

    changes: list[TaskChange]
    note: str | None = None
    skipped: list[str] = field(default_factory=list)
    results: dict[str, str] = field(default_factory=dict)  # 반영한 뒤에만 있다
    repeats: dict[str, str] = field(default_factory=dict)  # 할 일 번호 → 이미 등록된 업무


def approval_blocks(
    run_id: UUID,
    status: str,
    approver_id: str,
    meeting: Meeting,
    extraction: Extraction,
    excluded: list[str],
    decided_at: datetime | None,
    warning: str | None = None,
    left: "list[Leftover] | None" = None,
    view: ChangeView | None = None,
) -> list[dict[str, Any]]:
    """승인 대기면 버튼이 있고, 처리했으면 버튼 대신 결과가 있다."""
    view = view or ChangeView([])
    same = {int(n): f"이미 등록된 업무로 보입니다: {old}" for n, old in view.repeats.items()}
    for n, change in enumerate(view.changes, start=1):
        if change.same_as:
            same[change.same_as] = f"위의 이전 업무 변경 {n}번과 같은 일로 보입니다."
    waiting = status == "WAITING_APPROVAL"
    items = list(enumerate(extraction.action_items, start=1))
    skipped = [item for number, item in items if str(number) in excluded]
    items = [(number, item) for number, item in items if str(number) not in excluded]
    confirmed = [(number, item) for number, item in items if item.status == "확정"]
    unclear = [(number, item) for number, item in items if item.status != "확정"]

    deciders = [name for name, role in meeting.attendees.items() if DECIDER in role]
    people = f"승인자: <@{approver_id}> · 결정권자: {escape(', '.join(deciders) or '없음')}"
    blocks = [section(f"*{escape(meeting.title)}* · {meeting.date}\n{people}")]
    title = f"*등록할 업무 {len(confirmed)}개*"
    blocks += change_blocks(view, waiting)
    # 이전 업무와 같은 일은 기본값이 `미등록`이라 칸이 꼭 있어야 한다
    confirmed.sort(key=lambda pair: pair[0] not in same)
    needed = sum(number in same for number, _ in confirmed)
    # 그다음 담당자 칸을 채우고, 남는 만큼 나머지 등록 칸을 붙인다
    left_room = MAX_CHOICES - len(view.changes) - needed
    owner_room = min(len(unclear), left_room)
    room = needed + left_room - owner_room if waiting else 0
    selectable, fixed = sorted(confirmed[:room]), [item for _, item in confirmed[room:]]

    if selectable:
        blocks.append(section(f"{title}\n뺄 것은 `미등록`으로 바꿔 주세요."))
        blocks += [register_choice(number, item, same.get(number)) for number, item in selectable]
        title = f"*아래 {len(fixed)}개는 여기서 뺄 수 없습니다. 승인하면 등록합니다.*"

    if fixed or not selectable:
        blocks += list_sections(title, fixed)

    if unclear and waiting:
        guide = "담당자를 고른 것만 함께 등록합니다."
        blocks.append(section(f"*확인이 필요한 업무 {len(unclear)}개*\n{guide}"))
        names = list(meeting.attendees)
        blocks += [owner_choice(n, item, names, same.get(n)) for n, item in unclear[:owner_room]]

        if len(unclear) > owner_room:
            rest = len(unclear) - owner_room
            blocks.append(section(f"외 {rest}개는 여기서 고를 수 없습니다. 회의 페이지에 남습니다."))
    elif unclear or skipped:
        unregistered = skipped + [item for _, item in unclear]
        blocks += list_sections(f"*등록하지 않은 업무 {len(unregistered)}개*", unregistered)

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

        if left:
            blocks.append(leftover_section(run_id, left))

    return blocks


def change_blocks(view: ChangeView, waiting: bool) -> list[dict[str, Any]]:
    """이전 회의 업무의 변경. 승인 대기면 하나씩 반영할지 고른다."""
    blocks = [section(f"⚠️ {view.note}")] if view.note else []

    if not view.changes:
        return blocks

    title = f"*이전 회의 업무 변경 {len(view.changes)}개*"
    numbered = list(enumerate(view.changes, start=1))

    if waiting:
        guide = "반영하지 않을 것은 `미반영`으로 바꿔 주세요."
        options = [("반영", APPLY), ("미반영", SKIP)]
        blocks.append(section(f"{title}\n{guide}"))
        return blocks + [
            choice("change", n, f"{n}. {describe_change(c)}\n> {escape(c.evidence)}", options)
            for n, c in numbered
        ]

    lines = []
    for number, change in numbered:
        result = "미반영" if str(number) in view.skipped else view.results.get(str(number))
        lines.append(describe_change(change) + (f"\n   _{escape(result)}_" if result else ""))

    return blocks + text_sections(title, lines)


def describe_change(change: TaskChange) -> str:
    """`포스터 시안 · 홍나래 · 기한 12/26 → 12/30`처럼 바뀌는 값을 보여 준다."""
    owner, new_owner = change.owner or "담당자 없음", change.new_owner or "담당자 없음"
    title = escape(change.title)

    if change.cancel:
        return f"{title} · {escape(owner)} · {day(change.due)} · *취소*"

    who = escape(owner)
    if new_owner != owner:
        who = f"*담당자 {who} → {escape(new_owner)}*"

    due = day(change.due)
    if change.new_due != change.due:
        due = f"*기한 {due if change.due else '없음'} → {day(change.new_due)}*"

    return f"{title} · {who} · {due}"


def day(value: date | None) -> str:
    return f"{value.month}/{value.day}" if value else "기한 없음"


def leftover_section(run_id: UUID, left: "list[Leftover]") -> dict[str, Any]:
    """되돌리지 못한 것과 직접 지우는 방법 (T8)."""
    guide = (
        "\n*직접 지우는 방법*\n"
        "1. Notion은 링크를 열어 페이지를 휴지통으로 옮깁니다. 링크가 없으면 표의 `run_id` 칸에서 "
        f"`{run_id}`를 찾습니다.\n"
        "2. Calendar는 적힌 날짜에서 같은 제목의 일정을 지웁니다.\n"
        "3. 모두 지운 뒤 회의를 다시 올립니다."
    )
    text = f"*확인할 것 {len(left)}개*"

    for shown, item in enumerate(left):
        title = escape(item.title[:100])
        name = f"<{item.url}|{title}>" if item.url else title
        place = f"Calendar {item.day}" if item.day else "Notion"
        line = f"\n• {place} · {name} · {item.reason}"
        rest = f"\n외 {len(left) - shown}개"
        if len(text) + len(line) + len(rest) + len(guide) > MAX_TEXT:
            text += rest
            break
        text += line

    return section(text + guide)


def list_sections(title: str, items: list[ActionItem]) -> list[dict[str, Any]]:
    """제목과 할 일 목록. 길면 section을 나눈다."""
    return text_sections(title, [describe(item) for item in items])


def text_sections(title: str, lines: list[str]) -> list[dict[str, Any]]:
    texts = [title]

    for content in lines:
        line = f"• {content}"[:MAX_TEXT]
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


def register_choice(number: int, item: ActionItem, same: str | None = None) -> dict[str, Any]:
    """등록할지 고르는 칸이 붙은 확정 할 일. 이전 업무와 같은 일이면 `미등록`이 기본값이다."""
    options = [("등록", REGISTER), ("미등록", SKIP)]

    if same is None:
        return choice("register", number, describe(item), options)

    text = f"{describe(item)}\n_{escape(same)}_"

    return choice("register", number, text, options[::-1])


def owner_choice(
    number: int, item: ActionItem, names: list[str], same: str | None = None
) -> dict[str, Any]:
    """담당자를 고르는 칸이 붙은 할 일. 담당자를 고르면 등록한다."""
    note = f"\n_{escape(same)}_" if same else ""
    text = f"{describe(item)}{note}\n> {escape(item.evidence)}"
    options = [("미등록", NO_OWNER), *((name, name) for name in names[:99])]

    return choice("owner", number, text, options)


def choice(kind: str, number: int, text: str, options: list[tuple[str, str]]) -> dict[str, Any]:
    """선택 칸이 붙은 할 일. 첫 선택지가 기본값이고, 고른 값은 승인 버튼을 누를 때 함께 온다."""
    menu = [{"text": plain(label[:75]), "value": value} for label, value in options]

    return {
        **section(text[:MAX_TEXT]),
        "block_id": f"{kind}:{number}",
        "accessory": {
            "type": "static_select",
            "action_id": kind,
            "options": menu,
            "initial_option": menu[0],
        },
    }


def chosen_owners(payload: dict[str, Any]) -> dict[str, str]:
    """고른 담당자. 할 일 번호 → 이름."""
    chosen = chosen_values(payload, "owner")

    return {number: name for number, name in chosen.items() if name != NO_OWNER}


def chosen_excluded(payload: dict[str, Any]) -> list[str]:
    """`미등록`으로 바꾼 확정 할 일의 번호."""
    chosen = chosen_values(payload, "register")

    return [number for number, value in chosen.items() if value == SKIP]


def chosen_skipped_changes(payload: dict[str, Any]) -> list[str]:
    """`미반영`으로 바꾼 이전 업무 변경의 번호."""
    chosen = chosen_values(payload, "change")

    return [number for number, value in chosen.items() if value == SKIP]


def chosen_values(payload: dict[str, Any], kind: str) -> dict[str, str]:
    """버튼을 누를 때 함께 온 선택 칸의 값. 할 일 번호 → 값."""
    values = {}

    for block_id, actions in payload.get("state", {}).get("values", {}).items():
        block_kind, _, number = block_id.partition(":")
        selected = actions.get(kind, {}).get("selected_option")
        if block_kind == kind and selected:
            values[number] = selected["value"]

    return values


def describe(item: ActionItem) -> str:
    return f"{escape(item.task)} · {escape(item.owner or '담당자 없음')} · {day(item.due)}"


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
