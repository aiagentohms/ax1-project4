"""실행 기록. 상태는 여기 있는 함수로만 바꾼다."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from uuid import UUID, uuid4

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool

# 지금 상태에서 갈 수 있는 다음 상태. 여기 없는 이동은 거절한다
NEXT_STATUS: dict[str, set[str]] = {
    "RECEIVED": {"VALIDATED", "FAILED"},
    "VALIDATED": {"PLANNED", "FAILED"},
    "PLANNED": {"WAITING_APPROVAL", "FAILED"},
    "WAITING_APPROVAL": {"EXECUTING", "REJECTED"},
    "EXECUTING": {"SUCCEEDED", "FAILED", "COMPENSATING", "MANUAL_REQUIRED"},
    "COMPENSATING": {"COMPENSATED", "MANUAL_REQUIRED"},
}


def create_run(
    pool: Pool, event_id: str, meeting_id: str, approver_id: str
) -> tuple[UUID, bool]:
    """실행을 만든다. 이미 받은 이벤트면 기존 실행 ID와 False를 돌려준다."""
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            INSERT INTO runs (run_id, event_id, meeting_id, approver_id, status)
            VALUES (%s, %s, %s, %s, 'RECEIVED')
            ON CONFLICT (event_id) DO NOTHING
            RETURNING run_id
            """,
            (uuid4(), event_id, meeting_id, approver_id),
        ).fetchone()

        if row:
            write_log(
                conn,
                "received",
                run_id=row["run_id"],
                event_id=event_id,
                to_status="RECEIVED",
            )
            return row["run_id"], True

        row = conn.execute(
            "SELECT run_id FROM runs WHERE event_id = %s", (event_id,)
        ).fetchone()
        assert row is not None  # 충돌했으니 반드시 있다
        write_log(conn, "duplicate_event", run_id=row["run_id"], event_id=event_id)

        return row["run_id"], False


@contextmanager
def run_lock(pool: Pool, run_id: UUID) -> Generator[bool]:
    """이 실행을 처리하는 동안 잡는 잠금. 다른 곳에서 처리 중이면 False.

    프로그램이 꺼지면 DB 연결이 끊기면서 저절로 풀린다.
    """
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS locked",
            (str(run_id),),
        ).fetchone()
        locked = row is not None and row["locked"]

        try:
            yield locked
        finally:
            if locked:
                conn.execute(
                    "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (str(run_id),)
                )


def get_run(pool: Pool, run_id: UUID) -> dict[str, Any] | None:
    with pool.connection() as conn:
        return conn.execute(
            "SELECT status, approver_id, meeting_id FROM runs WHERE run_id = %s", (run_id,)
        ).fetchone()


def get_status(pool: Pool, run_id: UUID) -> str | None:
    run = get_run(pool, run_id)

    return run["status"] if run else None


def change_status(
    pool: Pool, run_id: UUID, to_status: str, action: str, **log: Any
) -> bool:
    """상태를 바꾸고 감사로그를 남긴다. 둘은 함께 저장되거나 함께 취소된다.

    갈 수 없는 상태면 바꾸지 않고, 거절한 기록만 남긴 뒤 False를 돌려준다.
    """
    with pool.connection() as conn, conn.transaction():
        # 같은 실행을 동시에 바꾸려 하면 뒤에 온 쪽은 여기서 기다린다
        row = conn.execute(
            "SELECT status FROM runs WHERE run_id = %s FOR UPDATE", (run_id,)
        ).fetchone()

        if row is None:
            detail = {**(log.pop("detail", None) or {}), "unknown_run_id": str(run_id)}
            write_log(conn, f"{action}_refused", detail=detail, **log)
            return False

        current = row["status"]
        allowed = to_status in NEXT_STATUS.get(current, set())

        if allowed:
            conn.execute(
                "UPDATE runs SET status = %s, updated_at = now() WHERE run_id = %s",
                (to_status, run_id),
            )

        write_log(
            conn,
            action if allowed else f"{action}_refused",
            run_id=run_id,
            from_status=current,
            to_status=to_status,
            **log,
        )

        return allowed
