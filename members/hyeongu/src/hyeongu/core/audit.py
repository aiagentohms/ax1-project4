"""감사로그. 추가만 하고 고치거나 지우지 않는다."""

import re
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb

# API 키, 토큰, 이메일, DB 주소의 비밀번호
SECRET = re.compile(
    r"\b(?:sk|pk|xox[a-z]|xapp|ntn|secret)[-_][\w*-]{6,}"
    r"|[\w.+-]+@[\w-]+\.[\w.]+"
    r"|(?<=://)[^\s/@]+:[^\s/@]+(?=@)"
)


def mask(value: Any) -> Any:
    """문자열 안의 민감정보를 가린다. 목록과 dict는 안쪽까지 본다."""
    if isinstance(value, str):
        return SECRET.sub("***", value)
    if isinstance(value, dict):
        return {k: mask(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]

    return value


def write_log(
    conn: Connection[Any],
    action: str,
    *,
    run_id: UUID | None = None,
    event_id: str | None = None,
    node: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    actor: str | None = None,
    attempt: int | None = None,
    duration_ms: int | None = None,
    error: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (
            action, run_id, event_id, node, from_status, to_status,
            actor, attempt, duration_ms, error, detail
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            action,
            run_id,
            event_id,
            node,
            from_status,
            to_status,
            actor,
            attempt,
            duration_ms,
            mask(error),
            Jsonb(mask(detail or {})),
        ),
    )
