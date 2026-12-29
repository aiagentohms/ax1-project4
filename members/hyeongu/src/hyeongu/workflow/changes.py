"""이전 회의 업무의 변경을 찾고, 승인받은 것을 반영한다 (D13, D33)."""

import time
from typing import Any
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.meetings import find_same_meetings
from hyeongu.core.runs import get_run
from hyeongu.core.tasks import Task, edit_task, get_task, list_open_tasks, task_lock
from hyeongu.extraction.changes import (
    check_changes,
    check_repeats,
    find_changes_with_llm,
    split_same_meeting,
)
from hyeongu.extraction.llm import ExtractionError
from hyeongu.integrations.slack_views import APPLIED
from hyeongu.models import Extraction, Meeting, TaskChange
from hyeongu.workflow.todo import announce, reflect
from shared.schemas.result import UsageItem

NOT_CHECKED = "이전 업무 변경을 확인하지 못했습니다. 바뀐 업무가 있으면 직접 고쳐 주세요."
SKIPPED = "반영하지 않기로 했습니다."
MOVED = "그사이 업무가 바뀌어 반영하지 않았습니다."


def find_changes(
    pool: Pool, run_id: UUID, meeting: Meeting, extraction: Extraction
) -> tuple[list[TaskChange], dict[str, str], str | None]:
    """맞는 변경 제안, 다시 말한 업무, 승인자에게 보여 줄 안내. LLM이 실패해도 새 업무는 승인받을 수 있다."""
    tasks = list_open_tasks(pool, run_id)

    if not tasks:
        return [], {}, None

    same_runs = {same["run_id"] for same in find_same_meetings(pool, run_id)}

    for attempt in range(1, settings.max_attempts + 1):
        if attempt > 1:
            time.sleep(2 ** (attempt - 1))  # 2초, 4초

        try:
            proposed, call = find_changes_with_llm(
                meeting, tasks, extraction.action_items, attempt
            )
        except ExtractionError as e:
            log_call(pool, run_id, attempt, e.call, error=str(e))
            if e.retryable:
                continue
            break

        items = extraction.action_items
        changes, dropped = check_changes(proposed.changes, tasks, items, meeting)
        changes, unchanged, moved = split_same_meeting(changes, tasks, same_runs)
        again = [*unchanged, *proposed.repeats]
        repeats, not_same = check_repeats(again, changes, tasks, items, same_runs)
        log_call(pool, run_id, attempt, call, dropped=dropped + moved + not_same)

        return changes, repeats, None

    return [], {}, NOT_CHECKED


def apply_changes(
    pool: Pool, run_id: UUID, changes: list[TaskChange], skipped: list[str]
) -> dict[str, str]:
    """승인받은 변경을 반영한다. 변경 번호 → 결과.

    반영하지 못해도 새로 등록한 업무는 되돌리지 않고 경고만 남긴다.
    """
    run = get_run(pool, run_id)
    assert run is not None
    results = {}

    for number, change in enumerate(changes, start=1):
        if str(number) in skipped:
            results[str(number)] = SKIPPED
        else:
            results[str(number)] = apply_change(pool, run_id, change, run["approver_id"])

    return results


def apply_change(pool: Pool, run_id: UUID, change: TaskChange, actor: str) -> str:
    with task_lock(pool, change.run_id):
        before = get_task(pool, change.run_id, change.number)
        assert before is not None  # 업무는 지우지 않는다

        # 이 회의가 바꾼 직후 꺼졌으면 외부 반영부터 이어서 한다
        resumed = before.changed_run == run_id and before.version == change.version + 1

        if not resumed:
            if before.version != change.version:
                log_moved(pool, run_id, change, before)
                return MOVED
            edit_task(pool, before, change, run_id, actor)

        warning = reflect(pool, change.run_id, change.number)
        announce(pool, change.run_id, change.number)

    return warning or APPLIED


def default_excluded(state: dict[str, Any]) -> list[str]:
    """이전 업무와 같은 일이라, 고르지 않으면 새로 등록하지 않는 확정 할 일의 번호."""
    items = state["extraction"].action_items
    same = {change.same_as for change in state.get("changes", [])}
    same |= {int(number) for number in state.get("repeats", {})}

    return [str(n) for n, item in enumerate(items, 1) if n in same and item.status == "확정"]


def log_call(
    pool: Pool,
    run_id: UUID,
    attempt: int,
    call: UsageItem,
    error: str | None = None,
    dropped: list[str] | None = None,
) -> None:
    detail = {"llm": call.model_dump(mode="json"), "dropped": dropped or []}

    with pool.connection() as conn:
        write_log(
            conn, "find_changes", run_id=run_id, attempt=attempt, error=error, detail=detail
        )


def log_moved(pool: Pool, run_id: UUID, change: TaskChange, now: Task) -> None:
    detail = {
        "task": f"{change.run_id}:{change.number}",
        "version": change.version,
        "current_version": now.version,
    }

    with pool.connection() as conn:
        write_log(conn, "change_refused", run_id=run_id, error=MOVED, detail=detail)
