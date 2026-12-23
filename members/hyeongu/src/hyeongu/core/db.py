"""PostgreSQL 연결 풀, 테이블 준비, 체크포인터."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from hyeongu.core.config import settings

type Pool = ConnectionPool[Connection[DictRow]]

SCHEMA = Path(__file__).with_name("schema.sql")

# DB에서 State를 꺼낼 때 복원해도 되는 우리 클래스
serde = JsonPlusSerializer(
    allowed_msgpack_modules=[
        ("hyeongu.models", "Meeting"),
        ("hyeongu.models", "Utterance"),
        ("hyeongu.models", "Extraction"),
        ("shared.schemas.result", "UsageItem"),
    ]
)


@contextmanager
def open_pool() -> Generator[Pool]:
    """연결 풀을 열고 우리 테이블을 준비한다."""
    database_url = settings.database_url

    if not database_url:
        raise ValueError("DATABASE_URL이 없습니다. .env를 확인하세요.")

    with ConnectionPool(
        conninfo=database_url.get_secret_value(),
        connection_class=Connection[DictRow],  # 타입 검사기에 알려 주는 용도
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    ) as pool:
        with pool.connection() as conn, conn.transaction():
            # 두 프로세스가 동시에 켜져도 테이블은 한 번에 하나씩 만든다
            conn.execute("SELECT pg_advisory_xact_lock(4001)")
            conn.execute(SCHEMA.read_bytes(), prepare=False)  # SQL 여러 개라 끈다

        yield pool


@contextmanager
def wait_lock(pool: Pool, key: str) -> Generator[None]:
    """같은 key를 쓰는 일은 한 번에 하나씩 한다. 먼저 온 것이 끝날 때까지 기다린다."""
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
        try:
            yield
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))


def create_checkpointer(pool: Pool) -> PostgresSaver:
    """LangGraph가 실행 상태를 저장할 곳. 테이블은 라이브러리가 만든다."""
    saver = PostgresSaver(conn=pool, serde=serde)
    saver.setup()

    return saver
