"""Slack 승인 메시지의 모양. DB의 지금 상태로 메시지 전체를 다시 그린다."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from hyeongu.core.meetings import DECIDER
from hyeongu.integrations.slack_blocks import (
    MAX_BLOCKS,
    MAX_TEXT,
    Block,
    context,
    count,
    divider,
    escape,
    folded,
    header,
    plain,
    section,
    with_note,
)
from hyeongu.models import Extraction, Meeting, Speaker, TaskChange
from shared.schemas.result import ActionItem, Note

if TYPE_CHECKING:  # compensate.py가 slack을 쓰므로 타입으로만 가져온다
    from hyeongu.workflow.compensate import Leftover

MAX_CHOICES = 35  # 메시지 하나는 블록 50개까지라, 선택 칸을 붙이는 할 일 수를 제한한다
MAX_SPEAKERS = 10  # 이름을 고칠 수 있는 화자 수
MAX_LEFT = 30  # 되돌리지 못한 것을 하나씩 보여 주는 수
REGISTER, APPLY, SKIP = "register", "apply", "skip"
NO_OWNER = "-"  # 담당자 칸의 `미등록`. 이름과 헷갈리지 않는 값이다
EVERYONE = "*"  # 담당자 칸의 `전체`
NO_NAME = "-"  # 화자 칸의 `누구인지 모름`
APPLIED = "반영했습니다."
RENAMED = "RENAMED"  # 실행은 REJECTED이지만, 화자 이름을 고쳐 다시 분석하려고 끝낸 것이다

# 처리한 뒤의 제목과 설명
RESULTS = {
    "EXECUTING": ("⏳ 등록 중", "승인한 내용을 등록하고 있습니다."),
    "SUCCEEDED": ("✅ 등록 완료", None),
    "REJECTED": ("🚫 거절함", "아무것도 등록하지 않았습니다."),
    RENAMED: (
        "🔁 이름을 고쳐 다시 분석",
        "분석이 끝나면 새 승인 메시지를 보냅니다. 이 분석으로는 아무것도 등록하지 않았습니다.",
    ),
    "FAILED": ("❌ 실패", "아무것도 등록하지 않았습니다."),
    "COMPENSATING": ("⏳ 되돌리는 중", "등록하지 못해 만든 것을 지우고 있습니다."),
    "COMPENSATED": ("↩️ 등록 실패", "만든 것은 모두 지웠습니다. 회의를 다시 올려 주세요."),
    "MANUAL_REQUIRED": ("⚠️ 확인 필요", "등록하지 못했고, 지우지 못한 것이 남았습니다."),
}


@dataclass(frozen=True)
class ChangeView:
    """승인 메시지에 보여 줄 이전 회의 업무의 변경."""

    changes: list[TaskChange]
    note: str | None = None
    skipped: list[str] = field(default_factory=list)
    results: dict[str, str] = field(default_factory=dict)  # 반영한 뒤에만 있다
    repeats: dict[str, str] = field(default_factory=dict)  # 할 일 번호 → 이미 등록된 업무
    sources: dict[UUID, str] = field(default_factory=dict)  # 실행 ID → 업무를 등록한 회의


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
    speakers: Sequence[Speaker] = (),
    remembers: bool = False,
    archived: str | None = None,
) -> list[Block]:
    """승인 대기면 선택 칸과 버튼이 있고, 처리했으면 결과가 있다."""
    view = view or ChangeView([])

    if status == "WAITING_APPROVAL":
        return fit(
            lambda compact: waiting_blocks(
                run_id,
                approver_id,
                meeting,
                extraction,
                warning,
                view,
                speakers,
                remembers,
                compact,
            )
        )

    who = {"REJECTED": "거절", RENAMED: "이름 고침"}.get(status, "승인")
    at = f" {decided_at.astimezone():%m-%d %H:%M}" if decided_at else ""
    about = f"{meeting_line(meeting)} · {who} <@{approver_id}>{at}"

    return fit(
        lambda compact: result_blocks(
            run_id,
            status,
            about,
            extraction,
            len(meeting.attendees),
            excluded,
            left or [],
            view,
            archived,
            compact,
        )
    )


def fit(draw: Callable[[bool], list[Block]]) -> list[Block]:
    """Slack이 받는 블록 수를 넘으면 구분선과 작은 글씨를 줄여 다시 그린다."""
    blocks = draw(False)

    return blocks if count(blocks) <= MAX_BLOCKS else draw(True)


def meeting_line(meeting: Meeting) -> str:
    return f"*{escape(meeting.title)}* · {meeting.date}"


# --- 승인 대기 ---


def waiting_blocks(
    run_id: UUID,
    approver_id: str,
    meeting: Meeting,
    extraction: Extraction,
    warning: str | None,
    view: ChangeView,
    speakers: Sequence[Speaker],
    remembers: bool,
    compact: bool,
) -> list[Block]:
    deciders = [name for name, role in meeting.attendees.items() if DECIDER in role]
    people = f"승인자 <@{approver_id}> · 결정권자 {escape(', '.join(deciders) or '없음')}"
    blocks = [header("📝 승인 필요"), context(f"{meeting_line(meeting)} · {people}")]

    if speakers:
        blocks += speaker_blocks(
            run_id, speakers, list(meeting.attendees), remembers, compact
        )

    if view.note:
        blocks.append(section(f"⚠️ {view.note}"))

    if view.changes:
        title = f"🔄 이미 등록된 업무의 변경 {len(view.changes)}개"
        guide = "이전 회의에서 등록한 업무입니다. 반영하지 않을 것은 `미반영`으로 바꿔 주세요."
        blocks += part(title, guide, compact)
        for number, change in enumerate(view.changes, start=1):
            blocks += change_choice(number, change, view.sources.get(change.run_id), compact)

    items = list(enumerate(extraction.action_items, start=1))
    same = same_tasks(view)
    # 이전 업무와 같은 일은 기본값이 `미등록`이라 칸이 꼭 있어야 한다
    confirmed = group([(n, i) for n, i in items if i.status == "확정"], len(meeting.attendees), same)
    confirmed.sort(key=lambda pair: pair[0][0] not in same)
    unclear = [(number, item) for number, item in items if item.status != "확정"]
    needed = sum(numbers[0] in same for numbers, _ in confirmed)
    # 그다음 담당자 칸을 채우고, 남는 만큼 나머지 등록 칸을 붙인다
    left_room = max(MAX_CHOICES - min(len(speakers), MAX_SPEAKERS) - len(view.changes) - needed, 0)
    owner_room = min(len(unclear), left_room)
    room = needed + left_room - owner_room
    selectable = sorted(confirmed[:room], key=lambda pair: pair[0])
    fixed = [item for _, item in confirmed[room:]]

    guide = "등록하지 않을 것은 `미등록`으로 바꿔 주세요." if selectable else None
    blocks += part(f"🆕 새로 등록할 업무 {len(confirmed)}개", guide, compact)
    for numbers, item in selectable:
        notes = dict.fromkeys(same[number] for number in numbers if number in same)
        blocks += register_choice(numbers, item, "\n".join(notes), compact)

    if fixed:
        title = f"*아래 {len(fixed)}개는 여기서 뺄 수 없습니다. 승인하면 등록합니다.*"
        blocks += text_sections(title, [describe(item) for item in fixed])

    if unclear:
        title = f"❓ 확인이 필요한 업무 {len(unclear)}개"
        blocks += part(title, "담당자를 고른 것만 함께 등록합니다.", compact)
        names = list(meeting.attendees)
        for number, item in unclear[:owner_room]:
            blocks += owner_choice(number, item, names, same.get(number), compact)

        if len(unclear) > owner_room:
            rest = len(unclear) - owner_room
            blocks.append(section(f"외 {rest}개는 여기서 고를 수 없습니다. 회의 페이지에 남습니다."))

    if not compact:
        blocks.append(divider())

    # 승인하면 회의 페이지에 적히므로, 할 일이 아니어도 보고 승인할 수 있게 한다
    blocks += note_blocks(extraction, compact)

    if warning:  # 누르기 직전에 보이게 버튼 바로 위에 둔다
        blocks.append(section(f"⚠️ {warning}"))

    buttons = [
        button("승인", "approve", run_id, "primary"),
        button("거절", "reject", run_id, "danger"),
    ]

    return [*blocks, {"type": "actions", "elements": buttons}]


SOURCES = {"목소리": "🔊 목소리로 확인", "대화": "💭 대화로 짐작", "승인자": "✏️ 직접 고침"}


def speaker_blocks(
    run_id: UUID, speakers: Sequence[Speaker], names: list[str], remembers: bool, compact: bool
) -> list[Block]:
    """녹음에서 나눈 화자와 AI가 붙인 이름. 틀리면 담당자도 틀리므로 맨 위에서 고치게 한다."""
    guide = (
        "AI가 붙인 이름과, 그 사람이 한 말입니다. "
        "이름이 틀렸으면 고른 뒤 아래 버튼을 눌러 주세요. 업무를 다시 뽑습니다."
    )
    if remembers:  # 틀린 이름으로 승인하면 다음 회의도 틀린다
        guide += " 승인하면 이 이름으로 목소리를 기억합니다."
    if len(speakers) > MAX_SPEAKERS:
        guide += f" 앞의 {MAX_SPEAKERS}명만 보여 줍니다."
    blocks = part(f"🎙️ 녹음에서 나눈 화자 {len(speakers)}명", guide, compact)

    for number, speaker in enumerate(speakers[:MAX_SPEAKERS], start=1):
        options = [("누구인지 모름", NO_NAME), *((name, name) for name in names[:99])]
        options.sort(key=lambda option: option[1] != (speaker.name or NO_NAME))  # 지금 이름이 기본값
        how = f" · {SOURCES[speaker.source]}" if speaker.source in SOURCES else ""
        block = choice("speaker", number, f"*{speaker.label}*{how}", options)
        said = "\n".join(f"💬 {line}" for line in escape(speaker.quote).split("\n"))
        blocks += with_note(block, said, compact)

    again = button("이름 고쳐서 다시 분석", "rename", run_id)

    return [*blocks, {"type": "actions", "elements": [again]}]


def part(title: str, guide: str | None, compact: bool) -> list[Block]:
    """한 구역의 제목과 안내."""
    if compact:
        return [section(f"*{title}*" + (f"\n{guide}" if guide else ""))]

    return [divider(), header(title), *([context(guide)] if guide else [])]


def same_tasks(view: ChangeView) -> dict[int, str]:
    """이전 업무와 같은 일로 보이는 새 할 일의 번호 → 보여 줄 말."""
    same = {int(n): f"📌 이미 등록된 업무로 보입니다: {old}" for n, old in view.repeats.items()}

    for change in view.changes:
        if change.same_as:
            same[change.same_as] = f"📌 위에서 바뀌는 업무와 같은 일로 보입니다: {change.title}"

    return same


def change_choice(
    number: int, change: TaskChange, source: str | None, compact: bool
) -> list[Block]:
    """반영할지 고르는 칸이 붙은 이전 업무의 변경."""
    block = choice("change", number, describe_change(change), [("반영", APPLY), ("미반영", SKIP)])
    note = quote(change.evidence)

    if source:
        note = f"📌 {escape(source)}에서 등록\n{note}"

    return with_note(block, note, compact)


def group(
    items: list[tuple[int, ActionItem]], people: int, same: Collection[int] = ()
) -> list[tuple[list[int], ActionItem]]:
    """참석자 모두가 하나씩 맡은 같은 업무를 `전체` 한 줄로 묶는다 (D39). 등록은 사람마다 한다.

    일부만 이미 등록된 업무면 기본값이 서로 달라 묶지 않는다.
    """
    groups: dict[tuple[str, date | None, bool], list[tuple[int, ActionItem]]] = {}
    for number, item in items:
        groups.setdefault((item.task, item.due, number in same), []).append((number, item))

    rows = []
    for found in groups.values():
        owners = {item.owner for _, item in found} - {None}
        if people > 1 and len(owners) == len(found) == people:
            whole = found[0][1].model_copy(update={"owner": f"전체 ({people}명)"})
            rows.append(([number for number, _ in found], whole))
        else:
            rows += [([number], item) for number, item in found]

    return sorted(rows, key=lambda row: row[0])


def register_choice(
    numbers: list[int], item: ActionItem, same: str, compact: bool
) -> list[Block]:
    """등록할지 고르는 칸이 붙은 확정 할 일. 이전 업무와 같은 일이면 `미등록`이 기본값이다."""
    number = ",".join(str(number) for number in numbers)
    options = [("등록", REGISTER), ("미등록", SKIP)]
    block = choice("register", number, describe_task(item), options[::-1] if same else options)

    return with_note(block, escape(same) if same else None, compact)


def owner_choice(
    number: int, item: ActionItem, names: list[str], same: str | None, compact: bool
) -> list[Block]:
    """담당자를 고르는 칸이 붙은 할 일. 담당자를 고르면 등록한다."""
    everyone = [(f"전체 ({len(names)}명, 한 명씩 등록)", EVERYONE)] if len(names) > 1 else []
    options = [("미등록", NO_OWNER), *everyone, *((name, name) for name in names[:98])]
    note = (f"{escape(same)}\n" if same else "") + quote(item.evidence)

    return with_note(choice("owner", number, describe_task(item), options), note, compact)


# --- 처리한 뒤 ---


def result_blocks(
    run_id: UUID,
    status: str,
    about: str,
    extraction: Extraction,
    people: int,
    excluded: list[str],
    left: "list[Leftover]",
    view: ChangeView,
    archived: str | None,
    compact: bool,
) -> list[Block]:
    title, text = RESULTS.get(status, (status, None))
    problems = failed_changes(view) if status == "SUCCEEDED" else []

    if problems:
        title = f"⚠️ 등록 완료, 변경 {len(problems)}개는 확인 필요"

    blocks = [header(title), context(about)]

    if text:
        blocks.append(section(text))

    if status in ("EXECUTING", "COMPENSATING"):  # 곧 결과로 바뀐다
        return blocks
    if status == "MANUAL_REQUIRED":
        return blocks + leftover_blocks(run_id, left, compact)

    items = list(enumerate(extraction.action_items, start=1))

    if status != "SUCCEEDED":  # 등록한 것이 없다
        blocks += folded_tasks("분석한 업무", [item for _, item in group(items, people)])
        blocks += folded_changes("이미 등록된 업무의 변경", view.changes)
        return blocks + note_blocks(extraction, compact)

    if view.note:
        blocks.append(section(f"⚠️ {view.note}"))

    for change, reason in problems:
        blocks += with_note(section(describe_change(change)), f"⚠️ {escape(reason)}", compact)

    done = [(n, i) for n, i in items if i.status == "확정" and str(n) not in excluded]
    rest = [pair for pair in items if pair not in done]
    applied = [c for n, c in numbered(view) if view.results.get(n) == APPLIED]
    skipped = [c for n, c in numbered(view) if n in view.skipped]
    blocks += folded_tasks("등록한 업무", [item for _, item in group(done, people)], opened=True)
    blocks += folded_changes("반영한 변경", applied)
    blocks += folded_changes("반영하지 않은 변경", skipped)
    blocks += folded_tasks("등록하지 않은 업무", [item for _, item in group(rest, people)])
    blocks += note_blocks(extraction, compact)

    return [*blocks, context(archived)] if archived else blocks


def numbered(view: ChangeView) -> list[tuple[str, TaskChange]]:
    return [(str(number), change) for number, change in enumerate(view.changes, start=1)]


def failed_changes(view: ChangeView) -> list[tuple[TaskChange, str]]:
    """승인했지만 다 반영하지 못한 변경과 그 이유."""
    return [
        (change, view.results[number])
        for number, change in numbered(view)
        if number not in view.skipped and view.results.get(number, APPLIED) != APPLIED
    ]


def folded_tasks(title: str, items: list[ActionItem], opened: bool = False) -> list[Block]:
    tasks = [describe_task(item) for item in items]

    return [folded(f"{title} {len(tasks)}개", tasks, opened)] if tasks else []


def folded_changes(title: str, changes: list[TaskChange]) -> list[Block]:
    texts = [describe_change(change) for change in changes]

    return [folded(f"{title} {len(texts)}개", texts)] if texts else []


def leftover_blocks(run_id: UUID, left: "list[Leftover]", compact: bool) -> list[Block]:
    """되돌리지 못한 것과 직접 지우는 방법 (T8)."""
    if not left:
        return []

    blocks = part(f"🔎 확인할 것 {len(left)}개", None, compact)

    for item in left[:MAX_LEFT]:
        title = escape(item.title[:100])
        name = f"<{item.url}|{title}>" if item.url else title
        place = f"Calendar 일정 · {item.day}" if item.day else "Notion 페이지"
        blocks.append(section(f"*{name}*\n{place} · {item.reason}"))

    if len(left) > MAX_LEFT:
        blocks.append(section(f"외 {len(left) - MAX_LEFT}개"))

    steps = [
        "1. Notion은 링크를 열어 페이지를 휴지통으로 옮깁니다. 링크가 없으면 표의 `run_id` 칸에서 "
        f"`{run_id}`를 찾습니다.",
        "2. Calendar는 적힌 날짜에서 같은 제목의 일정을 지웁니다.",
        "3. 모두 지운 뒤 회의를 다시 올립니다.",
    ]

    return [*blocks, folded("직접 지우는 방법", steps, opened=True, gap="\n")]


# --- 함께 쓰는 것 ---


def note_blocks(extraction: Extraction, compact: bool) -> list[Block]:
    """접어 둔 결정과 미결. compact면 접지 않고 section 하나씩만 쓴다."""
    blocks: list[Block] = []

    for title, notes in (("결정", extraction.decisions), ("미결", extraction.open_items)):
        if not notes:
            blocks.append(context(f"{title} 없음"))
        elif compact:
            blocks.append(note_section(title, notes))
        else:
            lines = [f"• {escape(note.text)}" for note in notes]
            blocks.append(folded(f"{title} {len(notes)}개", lines, gap="\n"))

    return blocks


def note_section(title: str, notes: list[Note]) -> Block:
    """결정이나 미결 목록. section 하나에 들어가지 않으면 나머지는 개수만 적는다."""
    text = f"*{title} {len(notes)}개*"

    for shown, note in enumerate(notes):
        line = f"\n• {escape(note.text)}"
        rest = f"\n외 {len(notes) - shown}개"
        if len(text) + len(line) + len(rest) > MAX_TEXT:
            return section(text + rest)
        text += line

    return section(text)


def text_sections(title: str, lines: list[str]) -> list[Block]:
    """제목과 한 줄짜리 목록. 길면 section을 나눈다."""
    texts = [title]

    for content in lines:
        line = f"• {content}"[:MAX_TEXT]
        if len(texts[-1]) + len(line) + 1 > MAX_TEXT:
            texts.append(line)
        else:
            texts[-1] += f"\n{line}"

    return [section(text) for text in texts]


def describe(item: ActionItem) -> str:
    """`설문 올리기 · 구본혁 · 2/24`처럼 한 줄로 적는다."""
    return f"{escape(item.task)} · {escape(item.owner or '담당자 없음')} · {day(item.due)}"


def describe_task(item: ActionItem) -> str:
    """업무명과, 담당자·기한을 두 줄로 적는다."""
    return f"*{escape(item.task)}*\n{owner_and_due(item.owner, item.due)}"


def describe_change(change: TaskChange) -> str:
    """업무명과, `📅 기한 ~2/26~ → *3/2*`처럼 바뀌는 값을 두 줄로 적는다."""
    title = f"*{escape(change.title)}*"

    if change.cancel:
        return f"{title}\n🚫 *취소*   {owner_and_due(change.owner, change.due)}"

    who = escape(change.new_owner or "담당자 없음")
    if change.new_owner != change.owner:
        who = f"담당자 ~{escape(change.owner or '없음')}~ → *{who}*"

    due = day(change.new_due)
    if change.new_due != change.due:
        due = f"기한 ~{day(change.due) if change.due else '없음'}~ → *{due}*"

    return f"{title}\n👤 {who}   📅 {due}"


def owner_and_due(owner: str | None, due: date | None) -> str:
    return f"👤 {escape(owner or '담당자 없음')}   📅 {day(due)}"


def quote(evidence: str) -> str:
    return f"💬 “{escape(evidence)}”"


def day(value: date | None) -> str:
    return f"{value.month}/{value.day}" if value else "기한 없음"


def choice(kind: str, number: int | str, text: str, options: list[tuple[str, str]]) -> Block:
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


def chosen_speakers(payload: dict[str, Any]) -> dict[str, str]:
    """화자 칸에 골라져 있는 이름. 화자 번호(1부터) → 이름이나 NO_NAME."""
    return chosen_values(payload, "speaker")


def chosen_excluded(payload: dict[str, Any]) -> list[str]:
    """`미등록`으로 바꾼 확정 할 일의 번호."""
    chosen = chosen_values(payload, "register")

    return [n for numbers, value in chosen.items() if value == SKIP for n in numbers.split(",")]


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


def button(label: str, action: str, run_id: UUID, style: str | None = None) -> dict[str, Any]:
    return {
        "type": "button",
        "text": plain(label),
        "action_id": action,
        "value": str(run_id),
        **({"style": style} if style else {}),
    }
