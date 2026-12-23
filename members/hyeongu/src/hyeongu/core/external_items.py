"""외부 서비스에 만든 것의 기록. 요청 전에 `예정`, 성공하면 `생성됨`으로 적는다."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool


@dataclass(frozen=True)
class ExternalItem:
    service: str
    item_key: str
    run_id: UUID
    status: str
    external_id: str | None
    payload: dict[str, Any]


def plan_item(
    pool: Pool, run_id: UUID, service: str, item_key: str, payload: dict[str, Any]
) -> tuple[ExternalItem, bool]:
    """`예정`으로 적는다. 이미 적혀 있으면 그 기록과 False를 돌려준다."""
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            INSERT INTO external_items (service, item_key, run_id, payload)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (service, item_key) DO NOTHING
            RETURNING service, item_key, run_id, status, external_id, payload
            """,
            (service, item_key, run_id, Jsonb(payload)),
        ).fetchone()

        if row:
            write_log(
                conn,
                "item_planned",
                run_id=run_id,
                detail={"service": service, "item_key": item_key, "payload": payload},
            )
            return ExternalItem(**row), True

    item = get_item(pool, service, item_key)
    assert item is not None  # 충돌했으니 반드시 있다

    return item, False


def get_item(pool: Pool, service: str, item_key: str) -> ExternalItem | None:
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT service, item_key, run_id, status, external_id, payload
            FROM external_items WHERE service = %s AND item_key = %s
            """,
            (service, item_key),
        ).fetchone()

    return ExternalItem(**row) if row else None


def list_items(pool: Pool, run_id: UUID) -> list[ExternalItem]:
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT service, item_key, run_id, status, external_id, payload
            FROM external_items WHERE run_id = %s
            """,
            (run_id,),
        ).fetchall()

    return [ExternalItem(**row) for row in rows]


def mark_item(
    pool: Pool,
    item: ExternalItem,
    status: str,
    external_id: str,
    payload: dict[str, Any] | None = None,
) -> ExternalItem:
    """상태를 바꾸고 감사로그를 함께 남긴다. payload를 주면 그 값으로 바꾼다."""
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            UPDATE external_items
            SET status = %s, external_id = %s, payload = %s, updated_at = now()
            WHERE service = %s AND item_key = %s
            RETURNING service, item_key, run_id, status, external_id, payload
            """,
            (
                status,
                external_id,
                Jsonb(item.payload if payload is None else payload),
                item.service,
                item.item_key,
            ),
        ).fetchone()
        assert row is not None

        write_log(
            conn,
            "item_created" if status == "생성됨" else "item_undone",
            run_id=item.run_id,
            detail={
                "service": item.service,
                "item_key": item.item_key,
                "external_id": external_id,
            },
        )

        return ExternalItem(**row)


def change_payload(
    pool: Pool, item: ExternalItem, payload: dict[str, Any], before: dict[str, Any]
) -> None:
    """외부에 있는 값을 고친 뒤 우리가 쓴 값도 맞춘다. before는 고치기 전에 읽은 값."""
    with pool.connection() as conn, conn.transaction():
        conn.execute(
            """
            UPDATE external_items SET payload = %s, updated_at = now()
            WHERE service = %s AND item_key = %s
            """,
            (Jsonb(payload), item.service, item.item_key),
        )
        write_log(
            conn,
            "item_changed",
            run_id=item.run_id,
            detail={
                "service": item.service,
                "item_key": item.item_key,
                "before": before,
                "after": {name: payload[name] for name in before},
            },
        )
