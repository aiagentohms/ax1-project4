"""그래프를 실행하고, 노드가 끝날 때마다 상태와 감사로그를 남긴다.

지금은 명령으로 부르고, 나중에 Slack 서버가 start, resume, continue_run을 부른다.
"""

import sys
import time
from typing import Any
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from hyeongu.core.audit import write_log
from hyeongu.core.config import settings
from hyeongu.core.db import Pool, create_checkpointer, open_pool
from hyeongu.core.runs import change_status, create_run, get_status, run_lock
from hyeongu.integrations import calendar, notion
from hyeongu.workflow.graph import build_graph
from hyeongu.workflow.state import Context


def next_status(node: str, update: dict[str, Any]) -> str | None:
    """노드가 끝난 뒤의 상태. 상태가 그대로면 None."""
    if node == "load":
        return "VALIDATED"
    if node == "verify" and update["error"] is None:
        return "PLANNED"

    return update.get("status")


def log_node(
    pool: Pool, run_id: UUID, node: str, update: dict[str, Any], duration_ms: int
) -> None:
    log: dict[str, Any] = {
        "node": node,
        "attempt": update.get("attempts"),
        "duration_ms": duration_ms,
        "error": update.get("error"),
    }
    if calls := update.get("calls"):
        log["detail"] = {"llm": calls[-1].model_dump(mode="json")}

    status = next_status(node, update)

    if status and status != get_status(pool, run_id):
        if not change_status(pool, run_id, status, "node", **log):
            raise RuntimeError(f"{node} 뒤에 {status}로 바꿀 수 없습니다.")
        return

    with pool.connection() as conn:
        write_log(conn, "node", run_id=run_id, **log)


def require_settings() -> None:
    """외부 서비스 설정이 하나라도 없으면 예외."""
    notion.require_settings()
    calendar.require_settings()


def graph_config(run_id: UUID) -> RunnableConfig:
    return {
        "configurable": {"thread_id": str(run_id)},
        "recursion_limit": settings.recursion_limit,
    }


def run_graph(pool: Pool, run_id: UUID, graph_input: Any) -> None:
    """멈추거나 끝날 때까지 실행한다."""
    graph = build_graph(create_checkpointer(pool))
    began = time.perf_counter()

    try:
        for step in graph.stream(
            graph_input,
            config=graph_config(run_id),
            context=Context(pool, run_id),
            stream_mode="updates",
        ):
            duration_ms = round((time.perf_counter() - began) * 1000)

            for node, update in step.items():
                if node == "__interrupt__":
                    change_status(pool, run_id, "WAITING_APPROVAL", "wait_approval")
                else:
                    log_node(pool, run_id, node, update or {}, duration_ms)

            began = time.perf_counter()
    except Exception as e:
        # 외부에 쓰는 중이었다면 어디까지 됐는지 모르므로 사람에게 넘긴다
        executing = get_status(pool, run_id) == "EXECUTING"
        status = "MANUAL_REQUIRED" if executing else "FAILED"
        change_status(pool, run_id, status, "error", error=f"{type(e).__name__}: {e}")
        raise


def start(meeting_id: str, event_id: str) -> tuple[UUID, str | None]:
    """이벤트를 받아 승인 대기까지 실행한다. 이미 받은 이벤트면 실행하지 않는다."""
    with open_pool() as pool:
        run_id, created = create_run(pool, event_id, meeting_id)

        if created:
            run_graph(pool, run_id, {"meeting_id": meeting_id})

        return run_id, get_status(pool, run_id)


def resume(run_id: UUID, decision: str, actor: str) -> tuple[bool, str | None]:
    """승인이나 거절을 반영하고 이어서 끝낸다. 이미 처리한 실행이면 False."""
    status = "EXECUTING" if decision == "approve" else "REJECTED"

    if decision == "approve":
        require_settings()  # 설정이 없으면 승인을 받기 전에 멈춘다

    with open_pool() as pool, run_lock(pool, run_id) as locked:
        if not locked:
            refuse(pool, run_id, "approval", actor, "다른 곳에서 처리 중입니다.")
            return False, get_status(pool, run_id)

        # 그래프를 잇기 전에 상태부터 바꾼다. 동시에 눌러도 하나만 통과한다 (T5)
        accepted = change_status(
            pool, run_id, status, "approval", actor=actor, detail={"decision": decision}
        )

        if accepted:
            run_graph(pool, run_id, Command(resume={"decision": decision}))

        return accepted, get_status(pool, run_id)


def continue_run(run_id: UUID, actor: str) -> tuple[bool, str | None]:
    """쓰는 도중 꺼진 실행을 이어서 끝낸다. 이어서 할 수 없는 실행이면 False.

    EXECUTING인데 잠금이 비어 있으면 처리하던 프로그램이 꺼진 것이다.
    """
    require_settings()

    with open_pool() as pool, run_lock(pool, run_id) as locked:
        status = get_status(pool, run_id)

        if not locked or status != "EXECUTING":
            reason = "다른 곳에서 처리 중입니다." if not locked else f"상태가 {status}입니다."
            refuse(pool, run_id, "continue", actor, reason)
            return False, status

        with pool.connection() as conn:
            write_log(conn, "continue", run_id=run_id, actor=actor)

        graph = build_graph(create_checkpointer(pool))
        state = graph.get_state(graph_config(run_id))

        if state.next == ("wait_approval",):
            # 승인 상태만 저장되고 그래프에는 전달되지 않은 채 꺼졌다
            run_graph(pool, run_id, Command(resume=saved_approval(pool, run_id)))
        elif state.next:
            run_graph(pool, run_id, None)
        else:
            # 그래프는 끝났고 마지막 상태만 저장하지 못했다
            change_status(pool, run_id, state.values["status"], "continue")

        return True, get_status(pool, run_id)


def saved_approval(pool: Pool, run_id: UUID) -> dict[str, Any]:
    """감사로그에 남은 승인 내용. EXECUTING은 승인을 저장해야만 될 수 있다."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT detail FROM audit_logs WHERE run_id = %s AND action = 'approval'",
            (run_id,),
        ).fetchone()
    assert row is not None

    return row["detail"]


def refuse(pool: Pool, run_id: UUID, action: str, actor: str, reason: str) -> None:
    """상태를 바꾸지 않고 거절한 기록만 남긴다."""
    with pool.connection() as conn:
        known = get_status(pool, run_id) is not None
        write_log(
            conn,
            f"{action}_refused",
            run_id=run_id if known else None,
            actor=actor,
            error=reason,
            detail=None if known else {"unknown_run_id": str(run_id)},
        )


def show_log(run_id: UUID) -> None:
    with open_pool() as pool, pool.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE run_id = %s ORDER BY id", (run_id,)
        ).fetchall()

    for row in rows:
        at = row["created_at"].astimezone().isoformat(timespec="milliseconds")
        step = row["node"] or ""
        change = f"{row['from_status'] or ''} → {row['to_status']}" if row["to_status"] else ""
        call = row["detail"].get("request", "")
        print(at, row["action"], step, change, call, row["actor"] or "", row["error"] or "")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["start", meeting_id]:
            print(*start(meeting_id, event_id=f"cli:{uuid4()}"))
        case ["start", meeting_id, event_id]:
            print(*start(meeting_id, event_id))
        case ["resume", run_id, ("approve" | "reject") as decision]:
            accepted, status = resume(UUID(run_id), decision, actor="cli")
            print("처리함" if accepted else "처리하지 않음", status)
        case ["continue", run_id]:
            accepted, status = continue_run(UUID(run_id), actor="cli")
            print("처리함" if accepted else "처리하지 않음", status)
        case ["log", run_id]:
            show_log(UUID(run_id))
        case _:
            print("사용법: start <회의 ID> [이벤트 ID]")
            print("        resume <run_id> <approve|reject>")
            print("        continue <run_id>")
            print("        log <run_id>")
