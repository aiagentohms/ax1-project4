"""등록한 할 일의 지금 상태. Notion과 Slack 메시지는 여기에 맞춰 고친다 (D27)."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool, wait_lock
from hyeongu.models import TaskChange
from shared.schemas.result import ActionItem

TODO, CANCELED = "시작 전", "취소"
STATUSES: tuple[str, ...] = (TODO, "진행 중", "완료", "보류", CANCELED)
OPEN: tuple[str, ...] = (TODO, "진행 중", "보류")  # 다음 회의에서 바꿀 수 있는 상태
SYNCING = "Notion과 Calendar에 반영하는 중입니다."


@dataclass(frozen=True)
class Task:
    run_id: UUID
    number: int
    title: str
    owner: str | None
    user_id: str | None  # 담당자의 Slack 사용자 ID. 연결하지 않았으면 None
    due: date | None
    status: str
    version: int  # 바뀔 때마다 1씩 커진다
    changed_by: str | None
    warning: str | None  # 외부 서비스에 반영하지 못한 이유
    changed_run: UUID | None = None  # 마지막으로 바꾼 것이 다음 회의면 그 실행 ID


def save_tasks(pool: Pool, run_id: UUID, items: list[tuple[int, ActionItem]]) -> None:
    """등록한 할 일을 저장한다. 담당자가 프로젝트에서 Slack에 연결됐으면 그 ID도 적는다."""
    with pool.connection() as conn, conn.transaction():
        users = slack_users(conn, run_id)

        for number, item in items:
            conn.execute(
                """
                INSERT INTO tasks (run_id, number, title, owner, user_id, due)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, number) DO NOTHING
                """,
                (run_id, number, item.task, item.owner, users.get(item.owner or ""), item.due),
            )


def slack_users(conn: Connection[DictRow], run_id: UUID) -> dict[str, str]:
    """이 회의의 프로젝트에서 Slack에 연결한 사람. 이름 → Slack 사용자 ID."""
    rows = conn.execute(
        """
        SELECT pm.name, pm.slack_user_id
        FROM runs r
        JOIN meetings m USING (meeting_id)
        JOIN project_members pm USING (project_id)
        WHERE r.run_id = %s AND pm.slack_user_id IS NOT NULL
        """,
        (run_id,),
    ).fetchall()

    return {row["name"]: row["slack_user_id"] for row in rows}


def list_open_tasks(pool: Pool, run_id: UUID) -> list[Task]:
    """같은 프로젝트의 이전 회의에서 등록했고 아직 끝나지 않은 업무.

    회의 날짜가 더 늦은 회의의 업무는 뺀다. 지난 회의를 나중에 올릴 수도 있다.
    """
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT t.run_id, t.number, t.title, t.owner, t.user_id, t.due,
                   t.status, t.version, t.changed_by, t.warning, t.changed_run
            FROM runs r
            JOIN meetings m USING (meeting_id)
            JOIN meetings old ON old.project_id = m.project_id AND old.held_on <= m.held_on
            JOIN runs old_run ON old_run.meeting_id = old.meeting_id AND old_run.run_id <> r.run_id
            JOIN tasks t ON t.run_id = old_run.run_id
            WHERE r.run_id = %s AND t.status = ANY(%s)
            ORDER BY old.held_on, old_run.created_at, t.number
            """,
            (run_id, list(OPEN)),
        ).fetchall()

    return [Task(**row) for row in rows]


def list_tasks(pool: Pool, run_id: UUID) -> list[Task]:
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT run_id, number, title, owner, user_id, due,
                   status, version, changed_by, warning, changed_run
            FROM tasks WHERE run_id = %s ORDER BY number
            """,
            (run_id,),
        ).fetchall()

    return [Task(**row) for row in rows]


def get_task(pool: Pool, run_id: UUID, number: int) -> Task | None:
    return next((task for task in list_tasks(pool, run_id) if task.number == number), None)


def change_task(pool: Pool, task: Task, status: str, actor: str) -> None:
    """상태를 바꾸고 감사로그를 함께 남긴다. 외부 서비스에는 아직 반영하지 않았다."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE tasks
            SET status = %s, version = version + 1, changed_by = %s, warning = %s,
                changed_run = NULL, updated_at = now()
            WHERE run_id = %s AND number = %s
            """,
            (status, actor, SYNCING, task.run_id, task.number),
        )
        write_log(
            conn,
            "task_changed",
            run_id=task.run_id,
            actor=actor,
            detail={"number": task.number, "from": task.status, "to": status},
        )


def edit_task(pool: Pool, task: Task, change: TaskChange, run_id: UUID, actor: str) -> None:
    """다음 회의에서 승인한 변경을 저장한다. run_id는 그 회의의 실행 ID. 바꾸기 전 값도 남긴다."""
    status = CANCELED if change.cancel else task.status

    with pool.connection() as conn, conn.transaction():
        user_id = task.user_id
        if change.new_owner != task.owner:
            user_id = slack_users(conn, task.run_id).get(change.new_owner or "")

        conn.execute(
            """
            UPDATE tasks
            SET owner = %s, user_id = %s, due = %s, status = %s, version = version + 1,
                changed_by = %s, changed_run = %s, warning = %s, updated_at = now()
            WHERE run_id = %s AND number = %s
            """,
            (
                change.new_owner,
                user_id,
                change.new_due,
                status,
                actor,
                run_id,
                SYNCING,
                task.run_id,
                task.number,
            ),
        )
        write_log(
            conn,
            "task_edited",
            run_id=run_id,
            actor=actor,
            detail={
                "task": f"{task.run_id}:{task.number}",
                "before": values(task.owner, task.due, task.status),
                "after": values(change.new_owner, change.new_due, status),
                "evidence": change.evidence,
            },
        )


def values(owner: str | None, due: date | None, status: str) -> dict[str, str | None]:
    return {"owner": owner, "due": due.isoformat() if due else None, "status": status}


def set_warning(pool: Pool, task: Task, warning: str | None) -> None:
    with pool.connection() as conn:
        conn.execute(
            "UPDATE tasks SET warning = %s WHERE run_id = %s AND number = %s",
            (warning, task.run_id, task.number),
        )


def task_lock(pool: Pool, run_id: UUID) -> AbstractContextManager[None]:
    """같은 회의의 할 일은 한 번에 하나씩 바꾼다.

    채널 메시지 하나를 함께 고치므로, 동시에 고치면 옛 내용이 남을 수 있다.
    """
    return wait_lock(pool, f"tasks:{run_id}")
