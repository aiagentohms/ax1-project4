import time
from uuid import UUID

from langgraph.runtime import Runtime
from langgraph.types import interrupt

from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.http import ExternalError, UnknownResultError
from hyeongu.core.meetings import ID_PREFIX, read_meeting
from hyeongu.core.tasks import save_tasks
from hyeongu.core.usage import as_invalid
from hyeongu.evaluation.loader import load_meeting
from hyeongu.extraction.cleaner import clean
from hyeongu.extraction.grounding import drop_unquoted, ground
from hyeongu.extraction.llm import ExtractionError, extract_with_llm
from hyeongu.extraction.verifier import VerificationError, verify
from hyeongu.integrations import calendar, notion, notion_pages
from hyeongu.workflow.approval import apply_owners
from hyeongu.workflow.changes import apply_changes, find_changes
from hyeongu.workflow.compensate import compensate
from hyeongu.workflow.state import Context, State
from hyeongu.workflow.todo import send_tasks
from shared.schemas.result import ActionItem


# 텍스트 -> 미팅 객체
def load_node(state: State, runtime: Runtime[Context]) -> dict:
    meeting_id = state["meeting_id"]

    if meeting_id.startswith(ID_PREFIX):
        meeting = read_meeting(runtime.context.pool, meeting_id)
    else:
        meeting = load_meeting(meeting_id, state.get("transcript"))

    return {"meeting": meeting}


# 미팅 객체 -> 추출 객체
def extract_node(state: State) -> dict:
    attempts = state.get("attempts", 0) + 1
    calls = state.get("calls", [])
    if attempts > 1:
        time.sleep(2 ** (attempts - 1))  # 2초, 4초

    try:
        extraction, call = extract_with_llm(state["meeting"], attempts)
    except ExtractionError as e:
        return {
            "error": str(e),
            "retryable": e.retryable,
            "attempts": attempts,
            "calls": [*calls, e.call],
        }

    return {
        "extraction": extraction,
        "error": None,
        "attempts": attempts,
        "calls": [*calls, call],
    }


# 추출 형식 검증
def verify_node(state: State) -> dict:
    extraction, meeting = state["extraction"], state["meeting"]
    dropped: list[str] = []

    if meeting.recorded and state["attempts"] >= settings.max_attempts:
        # 다시 뽑을 기회가 없으면, 근거 하나 때문에 회의 전체를 실패로 두지 않는다
        extraction, dropped = drop_unquoted(extraction, meeting)

    try:
        verify(extraction, meeting)
    except VerificationError as e:
        *previous, last = state["calls"]
        return {
            "error": str(e),
            "retryable": True,
            "calls": [*previous, as_invalid(last)],
        }

    return {"error": None, "extraction": extraction, "dropped": dropped}


# 이전 회의 업무 중에서 이번 회의에서 바뀐 것 찾기
def find_changes_node(state: State, runtime: Runtime[Context]) -> dict:
    if not state["meeting_id"].startswith(ID_PREFIX):  # 평가셋 회의에는 프로젝트가 없다
        return {"changes": [], "repeats": {}, "change_note": None}

    changes, repeats, note = find_changes(
        runtime.context.pool, runtime.context.run_id, state["meeting"], state["extraction"]
    )

    return {"changes": changes, "repeats": repeats, "change_note": note}


# 사용자의 승인을 기다리는 노드
def wait_approval_node(state: State) -> dict:
    answer = interrupt(
        {"tasks": [item.task for item in state["extraction"].action_items]}
    )

    return {
        "decision": answer["decision"],
        "owners": answer.get("owners", {}),
        "excluded": answer.get("excluded", []),
        "skipped_changes": answer.get("skipped_changes", []),
    }


def items_to_register(state: State) -> list[tuple[int, ActionItem]]:
    """승인된 할 일과 번호. 담당자를 고른 것은 넣고 `미등록`으로 바꾼 것은 뺀다."""
    extraction = apply_owners(state["extraction"], state["owners"], state["meeting"])
    excluded = state.get("excluded", [])  # 이 칸이 생기기 전에 멈춘 실행에는 없다

    return [
        (number, item)
        for number, item in enumerate(extraction.action_items, start=1)
        if item.status == "확정" and str(number) not in excluded
    ]


# 사용자가 확정시 실행
def execute_node(state: State, runtime: Runtime[Context]) -> dict:
    """승인된 내용을 외부 서비스에 쓴다. 외부 서비스에서 실패하면 되돌리러 간다 (T7)."""
    try:
        register(state, runtime.context.pool, runtime.context.run_id)
    except ExternalError as e:
        unknown = isinstance(e, UnknownResultError)
        return {"status": "COMPENSATING", "error": str(e), "unknown": unknown}

    return {}


def register(state: State, pool: Pool, run_id: UUID) -> None:
    """Notion 회의 페이지 → Notion 업무 → Calendar 일정 순서로 쓰고 다시 읽어 확인한다."""
    config = notion.require_settings()
    extraction = apply_owners(state["extraction"], state["owners"], state["meeting"])
    confirmed = items_to_register(state)

    # 쓰기 전에 Notion 표 두 개와 캘린더를 모두 확인한다
    meeting_source = notion.data_source_id(pool, run_id, config.meeting_db_id)
    task_source = notion.data_source_id(pool, run_id, config.task_db_id)
    calendar.check_access(pool, run_id)

    page = notion_pages.write_meeting(
        pool, run_id, meeting_source, state["meeting"], extraction
    )
    meeting_url = notion.check_page(pool, notion_pages.MEETING, page)["url"]

    for number, item in confirmed:
        event_id = calendar.event_id(run_id, number) if item.due else ""
        page = notion_pages.write_task(
            pool, run_id, task_source, number, item, meeting_url, event_id
        )
        notion.check_page(pool, notion_pages.TASK, page)

    for number, item in confirmed:
        if item.due:  # 마감일이 없으면 Notion에만 남긴다
            calendar.check_event(pool, calendar.write_event(pool, run_id, number, item))


# 등록 결과에 따른 분기 함수
def route_execute(state: State) -> str:
    return "compensate" if state.get("status") == "COMPENSATING" else "apply_changes"


# 등록하다가 실패하면 만든 것을 되돌리기
def compensate_node(state: State, runtime: Runtime[Context]) -> dict:
    done = compensate(runtime.context.pool, runtime.context.run_id, state["unknown"])

    return {"status": "COMPENSATED" if done else "MANUAL_REQUIRED"}


# 승인받은 이전 업무 변경 반영. 실패해도 새로 등록한 것은 그대로 둔다 (D33)
def apply_changes_node(state: State, runtime: Runtime[Context]) -> dict:
    results = apply_changes(
        runtime.context.pool,
        runtime.context.run_id,
        state.get("changes", []),  # 이 칸이 생기기 전에 멈춘 실행에는 없다
        state.get("skipped_changes", []),
    )

    return {"change_results": results}


# 등록이 끝난 뒤 할 일 알리기. 보낸 메시지는 되돌릴 수 없어 맨 마지막에 둔다
def notify_node(state: State, runtime: Runtime[Context]) -> dict:
    pool, run_id = runtime.context.pool, runtime.context.run_id
    save_tasks(pool, run_id, items_to_register(state))
    send_tasks(pool, run_id, state["meeting"].title)

    return {"status": "SUCCEEDED"}


# 사용자가 취소시 실행
def reject_node(state: State) -> dict:
    return {"status": "REJECTED"}


# 사용자 선택에 따른 노드 분기 함수
def route_approval(state: State) -> str:
    return "execute" if state["decision"] == "approve" else "reject"


# LLM 호출 실패시 호출
def fail_node(state: State) -> dict:
    return {"status": "FAILED"}


# LLM 호출 성공 여부 분기 함수
def route_check(state: State) -> str:
    if state["error"] is None:
        return "find_changes"
    if state["retryable"] and state["attempts"] < settings.max_attempts:
        return "extract"

    return "fail"


# 추출 뒤 분기 함수
def route_extract(state: State) -> str:
    if state["error"] is None:
        return "clean"
    if state["retryable"] and state["attempts"] < settings.max_attempts:
        return "extract"

    return "fail"


# LLM이 놓친 항목 직접 거르기
def clean_node(state: State) -> dict:
    before = state["extraction"]
    if state["meeting"].recorded:
        before = ground(before, state["meeting"])
    after = clean(before, state["meeting"])

    # clean은 할 일을 빼거나 순서를 바꾸지 않는다
    pairs = zip(before.action_items, after.action_items, strict=True)
    cleared = {
        str(number): old.owner
        for number, (old, new) in enumerate(pairs, start=1)
        if old.owner is not None and new.owner is None
    }

    return {"extraction": after, "cleared_owners": cleared}
