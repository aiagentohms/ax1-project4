"""승인 메시지와 승인자가 지정한 담당자."""

from typing import Any
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool
from hyeongu.core.external_items import get_item, mark_item, plan_item
from hyeongu.core.http import ExternalError
from hyeongu.core.meetings import find_same_meetings, get_speakers, get_upload
from hyeongu.core.runs import get_run
from hyeongu.core.voices import has_unnamed
from hyeongu.integrations import slack
from hyeongu.integrations.slack_blocks import escape
from hyeongu.integrations.slack_views import EVERYONE, RENAMED, ChangeView, approval_blocks
from hyeongu.models import Extraction, Meeting, TaskChange
from hyeongu.workflow.archive import archive_note
from hyeongu.workflow.compensate import leftovers
from hyeongu.workflow.home import refresh_home

MAX_DROPPED = 10  # 이름을 보여 줄 뺀 항목 수


def apply_owners(extraction: Extraction, owners: dict[str, str], meeting: Meeting) -> Extraction:
    """승인자가 담당자를 고른 할 일을 `확정`으로 바꾼 사본. 원본은 AI 결과로 남긴다 (D4).

    `전체`를 고르면 참석자마다 하나씩 만든다 (D39). 두 번째 사람부터는 맨 뒤에 붙여,
    번호가 외부 서비스의 키인 다른 할 일의 번호가 밀리지 않게 한다.
    """
    items = list(extraction.action_items)

    for index, item in enumerate(extraction.action_items):
        chosen = owners.get(str(index + 1))
        if chosen is None:
            continue

        names = list(meeting.attendees) if chosen == EVERYONE else [chosen]
        mine, *others = [item.model_copy(update={"owner": n, "status": "확정"}) for n in names]
        items[index] = mine
        items += others

    return extraction.model_copy(update={"action_items": items})


def choice_error(
    state: dict[str, Any], owners: dict[str, str], excluded: list[str], skipped: list[str]
) -> str | None:
    """담당자 지정, 미등록, 미반영 선택이 잘못된 이유. 문제가 없으면 None."""
    extraction: Extraction = state["extraction"]
    meeting: Meeting = state["meeting"]
    unclear = {
        str(number)
        for number, item in enumerate(extraction.action_items, start=1)
        if item.status != "확정"
    }

    for number, name in owners.items():
        if number not in unclear:
            return f"담당자를 지정할 수 없는 할 일입니다: {number}"
        if name != EVERYONE and name not in meeting.attendees:
            return f"참석자가 아닌 담당자입니다: {number}"

    confirmed = {str(n) for n in range(1, len(extraction.action_items) + 1)} - unclear

    for number in excluded:
        if number not in confirmed:
            return f"미등록으로 바꿀 수 없는 할 일입니다: {number}"

    changes = {str(n) for n in range(1, len(state.get("changes", [])) + 1)}

    for number in skipped:
        if number not in changes:
            return f"없는 이전 업무 변경입니다: {number}"

    return None


def send_approval(pool: Pool, run_id: UUID, state: dict[str, Any]) -> bool:
    """승인자에게 DM으로 승인 메시지를 보낸다. 실패하면 기록만 남기고 False. 실행은 승인 대기로 남는다.

    두 번 가도 승인은 한 번만 되므로(T5), 다시 보내도 안전하다.
    """
    run = get_run(pool, run_id)
    assert run is not None
    approver = run["approver_id"]
    item, _ = plan_item(pool, run_id, slack.SERVICE, f"{run_id}:approval", {"channel": approver})
    text, blocks = draw(pool, run_id, state)

    try:
        channel, ts = slack.post_message(pool, run_id, approver, text, blocks)
    except ExternalError as e:
        log_failure(pool, run_id, e)
        return False

    mark_item(pool, item, "생성됨", ts, {"channel": channel})
    refresh_home(pool, approver)

    return True


def refresh_approval(pool: Pool, run_id: UUID, state: dict[str, Any]) -> None:
    """승인 메시지를 지금 상태로 다시 그린다. 실패해도 실행에는 영향이 없다."""
    item = get_item(pool, slack.SERVICE, f"{run_id}:approval")

    if item is None or item.external_id is None:
        return

    text, blocks = draw(pool, run_id, state)

    try:
        slack.update_message(
            pool, run_id, item.payload["channel"], item.external_id, text, blocks
        )
    except ExternalError as e:
        log_failure(pool, run_id, e)

    run = get_run(pool, run_id)
    assert run is not None
    refresh_home(pool, run["approver_id"])


def draw(pool: Pool, run_id: UUID, state: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """알림에 쓰는 짧은 글과 메시지 본문."""
    run = get_run(pool, run_id)
    assert run is not None
    approval = find_approval(pool, run_id)
    detail = approval["detail"] if approval else {}
    meeting: Meeting = state["meeting"]
    blocks = approval_blocks(
        run_id,
        RENAMED if detail.get("renamed") else run["status"],
        run["approver_id"],
        meeting,
        apply_owners(state["extraction"], detail.get("owners", {}), meeting),
        detail.get("excluded", []),
        approval["created_at"] if approval else None,
        warnings(pool, run_id, state) if run["status"] == "WAITING_APPROVAL" else None,
        leftovers(pool, run_id) if run["status"] == "MANUAL_REQUIRED" else [],
        ChangeView(
            state.get("changes", []),
            state.get("change_note"),
            detail.get("skipped_changes", []),
            state.get("change_results", {}),
            state.get("repeats", {}),
            sources(pool, state.get("changes", [])),
        ),
        get_speakers(pool, meeting.meeting_id) if run["status"] == "WAITING_APPROVAL" else [],
        has_unnamed(pool, run_id),
        archive_note(pool, run_id) if run["status"] == "SUCCEEDED" else None,
    )

    return f"회의 업무 승인: {meeting.title}", blocks


def sources(pool: Pool, changes: list[TaskChange]) -> dict[UUID, str]:
    """바뀌는 업무를 등록한 회의. 실행 ID → `1차 회의 (2/16)`."""
    found = {}

    for run_id in {change.run_id for change in changes}:
        if meeting := get_upload(pool, run_id):
            found[run_id] = f"{meeting.title} ({meeting.date.month}/{meeting.date.day})"

    return found


def warnings(pool: Pool, run_id: UUID, state: dict[str, Any]) -> str | None:
    """승인 버튼 위에 보여 줄 경고."""
    found = [duplicate_warning(pool, run_id), dropped_warning(state.get("dropped", []))]

    return "\n\n".join(text for text in found if text) or None


def dropped_warning(dropped: list[str]) -> str | None:
    if not dropped:
        return None

    names = [f"• {escape(name[:100])}" for name in dropped[:MAX_DROPPED]]
    if len(dropped) > MAX_DROPPED:
        names.append(f"외 {len(dropped) - MAX_DROPPED}개")
    title = f"녹음에서 근거를 찾지 못해 뺀 항목 {len(dropped)}개. 필요하면 직접 등록해 주세요."

    return "\n".join([title, *names])


def duplicate_warning(pool: Pool, run_id: UUID) -> str | None:
    """같은 대본이나 녹음을 이미 올렸으면 승인자에게 보여 줄 경고. 승인을 막지는 않는다."""
    found = find_same_meetings(pool, run_id)

    if not found:
        return None

    same = found[0]
    kind = "녹음" if same["recorded"] else "대본"
    at = f"{same['created_at'].astimezone():%m-%d %H:%M}"
    where = f"'{escape(same['project'])}' 프로젝트에서 " if same["project"] else ""

    if same["status"] == "WAITING_APPROVAL":
        return f"같은 {kind}이 {where}이미 승인을 기다리고 있습니다. ({at}에 올림) 둘 다 승인하면 업무가 중복됩니다."

    return f"같은 {kind}을 {where}이미 승인했습니다. ({at}에 올림) 승인하면 업무가 중복됩니다."


def find_approval(pool: Pool, run_id: UUID) -> dict[str, Any] | None:
    """감사로그에 남은 승인이나 거절. 받아들인 것은 실행마다 하나뿐이다."""
    with pool.connection() as conn:
        return conn.execute(
            "SELECT detail, created_at FROM audit_logs WHERE run_id = %s AND action = 'approval'",
            (run_id,),
        ).fetchone()


def log_failure(pool: Pool, run_id: UUID, error: ExternalError) -> None:
    with pool.connection() as conn:
        write_log(conn, "approval_message_failed", run_id=run_id, error=str(error))
