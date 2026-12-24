"""그래프를 실행하고, 노드가 끝날 때마다 상태와 감사로그를 남긴다.

명령으로 부르거나, server.py가 Slack 버튼을 받아 resume을 부른다.
"""

import logging
import sys
import time
from typing import Any
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from hyeongu.core import voices
from hyeongu.core.audit import write_log
from hyeongu.core.config import settings
from hyeongu.core.db import Pool, create_checkpointer, open_pool
from hyeongu.core.runs import change_status, create_run, get_run, get_status, run_lock
from hyeongu.integrations import calendar, drive, notion, slack
from hyeongu.workflow.approval import (
    choice_error,
    find_approval,
    refresh_approval,
    send_approval,
)
from hyeongu.workflow.archive import archive
from hyeongu.workflow.changes import default_excluded
from hyeongu.workflow.graph import build_graph
from hyeongu.workflow.home import list_users, refresh_home
from hyeongu.workflow.state import Context
from hyeongu.workflow.todo import send_tasks


logger = logging.getLogger(__name__)
ANALYZING = ("RECEIVED", "VALIDATED", "PLANNED")  # 승인 메시지를 보내기 전
WRITING = ("EXECUTING", "COMPENSATING")  # 외부 서비스에 쓰거나 되돌리는 중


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
    if cleared := update.get("cleared_owners"):
        log["detail"] = {"cleared_owners": cleared}
    if dropped := update.get("dropped"):
        log["detail"] = {"dropped": dropped}
    if update.get("changes") or update.get("repeats"):
        log["detail"] = {
            "changes": [change.model_dump(mode="json") for change in update["changes"]],
            "repeats": update["repeats"],
        }
    if results := update.get("change_results"):
        log["detail"] = {"change_results": results}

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
    slack.require_settings()


def graph_config(run_id: UUID) -> RunnableConfig:
    return {
        "configurable": {"thread_id": str(run_id)},
        "recursion_limit": settings.recursion_limit,
    }


def load_state(pool: Pool, run_id: UUID) -> dict[str, Any]:
    """체크포인트에 저장된 회의와 추출 결과."""
    graph = build_graph(create_checkpointer(pool))

    return graph.get_state(graph_config(run_id)).values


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
        # 외부 서비스 오류는 노드가 처리한다. 쓰는 중에 난 다른 예외는 사람에게 넘긴다
        writing = get_status(pool, run_id) in WRITING
        status = "MANUAL_REQUIRED" if writing else "FAILED"
        change_status(pool, run_id, status, "error", error=f"{type(e).__name__}: {e}")
        raise


def start(meeting_id: str, event_id: str, approver_id: str) -> tuple[UUID, str | None]:
    """승인 대기까지 실행하고 승인 메시지를 보낸다. 이미 받은 이벤트면 실행하지 않는다."""
    slack.require_settings()

    with open_pool() as pool:
        run_id, created = create_run(pool, event_id, meeting_id, approver_id)

        if created:
            with run_lock(pool, run_id):
                run_analysis(pool, run_id)

            send_if_waiting(pool, run_id)

        return run_id, get_status(pool, run_id)


def run_analysis(pool: Pool, run_id: UUID) -> None:
    """승인 대기까지 실행한다. 전에 하다가 꺼졌으면 끝난 노드 다음부터 한다."""
    graph = build_graph(create_checkpointer(pool))
    state = graph.get_state(graph_config(run_id))

    if not state.values and not state.next:
        run = get_run(pool, run_id)
        assert run is not None
        run_graph(pool, run_id, {"meeting_id": run["meeting_id"]})
        return

    # 노드는 끝났는데 runs의 상태를 바꾸기 전에 꺼졌으면 상태부터 맞춘다
    if "meeting" in state.values and get_status(pool, run_id) == "RECEIVED":
        change_status(pool, run_id, "VALIDATED", "continue")
    after_verify = (("find_changes",), ("wait_approval",))
    if state.next in after_verify and get_status(pool, run_id) == "VALIDATED":
        change_status(pool, run_id, "PLANNED", "continue")

    if state.next:
        run_graph(pool, run_id, None)
    else:
        change_status(pool, run_id, state.values["status"], "continue")


def send_if_waiting(pool: Pool, run_id: UUID) -> bool:
    """승인 대기면 승인 메시지를 보낸다. 보냈으면 True.

    메시지를 받자마자 누를 수 있으므로 run_lock을 푼 뒤에 부른다.
    노드에서 보내지 않아야 평가 실행(cli.py)이 메시지를 보내지 않는다.
    """
    if get_status(pool, run_id) != "WAITING_APPROVAL":
        return False

    return send_approval(pool, run_id, load_state(pool, run_id))


def notify(run_id: UUID) -> bool:
    """승인 대기면 승인 메시지를, 등록이 끝났으면 할 일 메시지를 다시 보낸다.

    다른 상태이거나 보내지 못하면 False.
    """
    with open_pool() as pool:
        match get_status(pool, run_id):
            case "WAITING_APPROVAL":
                return send_approval(pool, run_id, load_state(pool, run_id))
            case "SUCCEEDED":
                title = load_state(pool, run_id)["meeting"].title
                return send_tasks(pool, run_id, title, again=True)

        return False


def resume(
    run_id: UUID,
    decision: str,
    actor: str,
    owners: dict[str, str] | None = None,
    excluded: list[str] | None = None,
    skipped_changes: list[str] | None = None,
    renamed: bool = False,
) -> tuple[bool, str | None]:
    """승인이나 거절을 반영하고 이어서 끝낸다. 받아들일 수 없으면 False.

    actor는 승인자의 Slack 사용자 ID, owners는 지정한 담당자(할 일 번호 → 이름),
    excluded는 등록하지 않을 확정 할 일의 번호. None이면 승인 메시지의 기본값을 쓴다.
    skipped_changes는 반영하지 않을 이전 업무 변경의 번호.
    renamed면 화자 이름을 고쳐 다시 분석하려고 이 분석을 거절하는 것이다.
    """
    status = "EXECUTING" if decision == "approve" else "REJECTED"

    if decision == "approve":
        require_settings()  # 설정이 없으면 승인을 받기 전에 멈춘다

    with open_pool() as pool, run_lock(pool, run_id) as locked:
        if not locked:
            refuse(pool, run_id, "approval", actor, "다른 곳에서 처리 중입니다.")
            return False, get_status(pool, run_id)

        run = get_run(pool, run_id)

        if run and run["approver_id"] != actor:
            refuse(pool, run_id, "approval", actor, "승인자가 아닙니다.")
            return False, run["status"]

        state = load_state(pool, run_id) if run else {}

        if state and excluded is None and decision == "approve":
            excluded = default_excluded(state)

        answer = {
            "decision": decision,
            "owners": owners or {},
            "excluded": excluded or [],
            "skipped_changes": skipped_changes or [],
        }

        if owners or excluded or skipped_changes:
            error = choice_error(state, owners or {}, excluded or [], skipped_changes or [])
            if error:
                refuse(pool, run_id, "approval", actor, error)
                return False, get_status(pool, run_id)

        # 그래프를 잇기 전에 상태부터 바꾼다. 동시에 눌러도 하나만 통과한다 (T5)
        accepted = change_status(
            pool,
            run_id,
            status,
            "approval",
            actor=actor,
            detail=answer | ({"renamed": True} if renamed else {}),
        )

        if accepted:
            refresh_approval(pool, run_id, state)  # 버튼부터 없앤다

            try:
                run_graph(pool, run_id, Command(resume=answer))
            finally:
                if decision == "approve":  # 거절은 위에서 이미 끝난 상태로 그렸다
                    refresh_approval(pool, run_id, load_state(pool, run_id))

            if not renamed:  # 이름을 고쳐 다시 분석할 때는 같은 목소리를 이어서 쓴다
                settle_voices(pool, run_id)
            save_to_drive(pool, run_id)

        return accepted, get_status(pool, run_id)


def continue_run(run_id: UUID, actor: str) -> tuple[bool, str | None]:
    """도중에 꺼진 실행을 이어서 한다. 이어서 할 수 없는 실행이면 False.

    ANALYZING이나 WRITING인데 잠금이 비어 있으면 처리하던 프로그램이 꺼진 것이다.
    """
    # intake.py도 이 파일을 쓰므로 여기서 가져온다
    from hyeongu.workflow.intake import continue_analysis

    require_settings()

    with open_pool() as pool:
        with run_lock(pool, run_id) as locked:
            status = get_status(pool, run_id)

            if not locked or status not in (*ANALYZING, *WRITING):
                reason = "다른 곳에서 처리 중입니다." if not locked else f"상태가 {status}입니다."
                refuse(pool, run_id, "continue", actor, reason)
                return False, status

            with pool.connection() as conn:
                write_log(conn, "continue", run_id=run_id, actor=actor)

            if status in WRITING:
                continue_writing(pool, run_id, status)
                settle_voices(pool, run_id)
                save_to_drive(pool, run_id)
                return True, get_status(pool, run_id)

            report = continue_analysis(pool, run_id)

        report()  # 승인 메시지는 잠금을 푼 뒤에 보낸다

        return True, get_status(pool, run_id)


def settle_voices(pool: Pool, run_id: UUID) -> None:
    """등록을 끝냈으면 목소리를 기억하고, 아니면 지운다. 실패해도 등록 결과는 그대로다."""
    try:
        if settings.voice_memory and get_status(pool, run_id) == "SUCCEEDED":
            voices.remember(pool, run_id)
        else:
            voices.discard(pool, run_id)
    except Exception:
        logger.exception("목소리를 저장하지 못함: %s", run_id)


def save_to_drive(pool: Pool, run_id: UUID) -> bool:
    """등록을 끝냈으면 회의 파일을 Drive에 저장하고 승인 메시지에 결과를 적는다.

    녹음은 올리는 데 오래 걸리므로 `등록 완료`를 먼저 보여 준 뒤에 부른다.
    """
    if get_status(pool, run_id) != "SUCCEEDED" or not drive.is_connected():
        return False

    saved = archive(pool, run_id)
    refresh_approval(pool, run_id, load_state(pool, run_id))

    return saved


def archive_again(run_id: UUID) -> bool:
    """Drive에 저장하지 못한 회의를 다시 저장한다. 이미 올린 파일은 다시 올리지 않는다."""
    with open_pool() as pool, run_lock(pool, run_id) as locked:
        return locked and save_to_drive(pool, run_id)


def continue_writing(pool: Pool, run_id: UUID, status: str) -> None:
    """쓰거나 되돌리던 실행을 끝까지 한다."""
    graph = build_graph(create_checkpointer(pool))
    state = graph.get_state(graph_config(run_id))

    try:
        if state.next == ("wait_approval",):
            # 승인 상태만 저장되고 그래프에는 전달되지 않은 채 꺼졌다
            approval = find_approval(pool, run_id)
            assert approval is not None  # EXECUTING은 승인을 저장해야만 될 수 있다
            run_graph(pool, run_id, Command(resume=approval["detail"]))
        elif state.next == ("compensate",) and status == "EXECUTING":
            # 그래프는 되돌리러 갔는데 상태를 저장하지 못했다
            change_status(pool, run_id, "COMPENSATING", "continue")
            run_graph(pool, run_id, None)
        elif state.next == ("execute",) and status == "COMPENSATING":
            # 상태는 저장했는데 그래프에는 남지 않았다. 다시 등록하지 않고 되돌린다
            failed = {"status": "COMPENSATING", "unknown": True}
            graph.update_state(graph_config(run_id), failed, as_node="execute")
            run_graph(pool, run_id, None)
        elif state.next:
            run_graph(pool, run_id, None)
        else:
            # 그래프는 끝났고 마지막 상태만 저장하지 못했다
            change_status(pool, run_id, state.values["status"], "continue")
    finally:
        refresh_approval(pool, run_id, load_state(pool, run_id))


def refusal_reason(run_id: UUID, user_id: str) -> str:
    """버튼을 눌렀지만 처리하지 않은 이유. 누른 사람에게 보여 준다."""
    with open_pool() as pool:
        run = get_run(pool, run_id)

    if run is None:
        return "없는 회의입니다."
    if run["approver_id"] != user_id:
        return "지정된 승인자만 승인하거나 거절할 수 있습니다."
    if run["status"] == "WAITING_APPROVAL":
        return "처리하지 못했습니다. 선택한 값을 확인하고 다시 눌러 주세요."

    return f"이미 처리한 회의입니다. (상태: {run['status']})"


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


def show_voices() -> None:
    """목소리를 기억한 사람과, 기억하지 않기로 한 사람."""
    with open_pool() as pool:
        rows = voices.list_voices(pool)

    print("목소리 기억:", "켜짐" if settings.voice_memory else "꺼짐 (VOICE_MEMORY)")
    for project, name, count, off in rows:
        print(project, name, "기억하지 않음" if off else f"회의 {count}개")


def cli_user() -> str:
    """명령으로 실행할 때의 승인자."""
    if not settings.slack_user_id:
        raise SystemExit("SLACK_USER_ID가 필요합니다. .env를 확인하세요.")

    return settings.slack_user_id


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["start", meeting_id]:
            print(*start(meeting_id, event_id=f"cli:{uuid4()}", approver_id=cli_user()))
        case ["start", meeting_id, event_id]:
            print(*start(meeting_id, event_id, approver_id=cli_user()))
        case ["resume", run_id, ("approve" | "reject") as decision]:
            accepted, status = resume(UUID(run_id), decision, actor=cli_user())
            print("처리함" if accepted else "처리하지 않음", status)
        case ["notify", run_id]:
            print("보냄" if notify(UUID(run_id)) else "보내지 않음")
        case ["continue", run_id]:
            accepted, status = continue_run(UUID(run_id), actor="cli")
            print("처리함" if accepted else "처리하지 않음", status)
        case ["archive", run_id]:
            print("저장함" if archive_again(UUID(run_id)) else "저장하지 않음")
        case ["home"]:
            with open_pool() as pool:
                drawn = [refresh_home(pool, user_id) for user_id in list_users(pool)]
            print(f"{len(drawn)}명 중 {sum(drawn)}명의 홈 탭을 그림")
        case ["voices"]:
            show_voices()
        case ["voice", project, name, ("on" | "off") as switch]:
            with open_pool() as pool:
                done = voices.set_voice(pool, project, name, switch == "on")
            print("바꿈" if done else "진행 중인 프로젝트에 없는 사람입니다.")
        case ["log", run_id]:
            show_log(UUID(run_id))
        case _:
            print("사용법: start <회의 ID> [이벤트 ID]")
            print("        resume <run_id> <approve|reject>")
            print("        notify <run_id>")
            print("        continue <run_id>")
            print("        archive <run_id>")
            print("        home")
            print("        voices")
            print("        voice <프로젝트 이름> <사람> <on|off>")
            print("        log <run_id>")
