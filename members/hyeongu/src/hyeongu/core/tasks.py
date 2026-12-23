"""등록한 할 일의 지금 상태. Notion과 Slack 메시지는 여기에 맞춰 고친다 (D27)."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool
from shared.schemas.result import ActionItem

TODO, CANCELED = "할 일", "취소"
STATUSES: tuple[str, ...] = (TODO, "완료", "보류", CANCELED)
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


def save_tasks(pool: Pool, run_id: UUID, items: list[tuple[int, ActionItem]]) -> None:
    """등록한 할 일을 저장한다. 담당자가 프로젝트에서 Slack에 연결됐으면 그 ID도 적는다."""
    with pool.connection() as conn, conn.transaction():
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
        users = {row["name"]: row["slack_user_id"] for row in rows}

        for number, item in items:
            conn.execute(
                """
                INSERT INTO tasks (run_id, number, title, owner, user_id, due)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, number) DO NOTHING
                """,
                (run_id, number, item.task, item.owner, users.get(item.owner or ""), item.due),
            )


def list_tasks(pool: Pool, run_id: UUID) -> list[Task]:
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT run_id, number, title, owner, user_id, due,
                   status, version, changed_by, warning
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
                updated_at = now()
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


def set_warning(pool: Pool, task: Task, warning: str | None) -> None:
    with pool.connection() as conn:
        conn.execute(
            "UPDATE tasks SET warning = %s WHERE run_id = %s AND number = %s",
            (warning, task.run_id, task.number),
        )


@contextmanager
def task_lock(pool: Pool, run_id: UUID) -> Generator[None]:
    """같은 회의의 할 일은 한 번에 하나씩 바꾼다. 먼저 온 것이 끝날 때까지 기다린다.

    채널 메시지 하나를 함께 고치므로, 동시에 고치면 옛 내용이 남을 수 있다.
    """
    key = f"tasks:{run_id}"

    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        try:
            yield
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))
