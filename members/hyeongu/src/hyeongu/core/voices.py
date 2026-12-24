"""프로젝트 참여자의 목소리 특징을 기억하고, 다음 회의에서 누구인지 알아본다 (D38).

분석할 때 이름 없이 넣어 두고, 승인해서 등록을 끝내면 승인자가 확인한 이름을 붙인다.
녹음은 저장하지 않는다. settings.voice_memory를 켜야 동작한다.
"""

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg import Connection

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool

# 실제 회의 3개로 잰 값: 같은 사람은 가장 낮아도 0.82, 다른 사람은 가장 높아도 0.49였다
LIMIT = 0.65
MARGIN = 0.1  # 두 번째로 비슷한 사람과 이만큼은 차이가 나야 한다

Vector = Sequence[float]


@dataclass(frozen=True)
class Voices:
    """회의 하나에서 만든 화자마다의 특징."""

    model: str
    by_label: Mapping[str, Vector]  # 화자A → 길이를 1로 맞춘 특징


def save_voices(pool: Pool, project_id: UUID, meeting_id: str, voices: Voices) -> None:
    """이름 없이 넣어 둔다. 이어서 하느라 다시 불러도 한 번만 남는다 (T4)."""
    with pool.connection() as conn, conn.transaction():
        for label, vector in voices.by_label.items():
            conn.execute(
                """
                INSERT INTO speaker_voices (meeting_id, label, project_id, model, vector)
                VALUES (%s, %s, %s, %s, %s) ON CONFLICT (meeting_id, label) DO NOTHING
                """,
                (meeting_id, label, project_id, voices.model, list(vector)),
            )


def recognize(
    pool: Pool, project_id: UUID, attendees: Collection[str], voices: Voices
) -> dict[str, str]:
    """기억한 참석자의 목소리와 비슷한 화자 → 이름. 확실하지 않은 화자는 넣지 않는다."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT name, vector FROM speaker_voices
            WHERE project_id = %s AND model = %s AND name = ANY(%s)
            """,
            (project_id, voices.model, list(attendees)),
        ).fetchall()

    known: dict[str, list[Vector]] = {}
    for row in rows:
        known.setdefault(row["name"], []).append(row["vector"])

    memory = {name: average(vectors) for name, vectors in known.items()}
    found = {label: closest(vector, memory) for label, vector in voices.by_label.items()}

    return {label: name for label, name in found.items() if name}


def closest(voice: Vector, memory: Mapping[str, Vector]) -> str | None:
    scores = sorted(((dot(voice, known), name) for name, known in memory.items()), reverse=True)

    if not scores or scores[0][0] < LIMIT:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < MARGIN:
        return None

    return scores[0][1]


def dot(a: Vector, b: Vector) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def average(vectors: Sequence[Vector]) -> Vector:
    return unit([sum(values) for values in zip(*vectors, strict=True)])


def unit(vector: Vector) -> Vector:
    size = math.sqrt(dot(vector, vector))
    if not math.isfinite(size) or size == 0:
        raise ValueError("목소리 특징이 아닙니다.")

    return [value / size for value in vector]


def remember(pool: Pool, run_id: UUID) -> None:
    """승인한 회의의 목소리에, 승인자가 확인한 이름을 붙인다. 이름 없는 화자의 것은 지운다."""
    with pool.connection() as conn, conn.transaction():
        rows = conn.execute(
            """
            UPDATE speaker_voices v SET name = member.name
            FROM runs r
            JOIN meetings m USING (meeting_id)
            CROSS JOIN LATERAL jsonb_array_elements(m.speakers) AS speaker
            JOIN project_members member
              ON member.project_id = m.project_id AND member.name = speaker->>'name'
            WHERE r.run_id = %s AND v.meeting_id = m.meeting_id
              AND v.label = speaker->>'label' AND NOT member.voice_off
            RETURNING v.label
            """,
            (run_id,),
        ).fetchall()
        delete_unnamed(conn, run_id)

        if rows:
            labels = sorted(row["label"] for row in rows)
            write_log(conn, "voices_remembered", run_id=run_id, detail={"labels": labels})


def has_unnamed(pool: Pool, run_id: UUID) -> bool:
    """승인하면 이름을 붙일 목소리가 있는지."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM speaker_voices JOIN runs USING (meeting_id)
            WHERE run_id = %s AND name IS NULL LIMIT 1
            """,
            (run_id,),
        ).fetchone()

    return row is not None


def discard(pool: Pool, run_id: UUID) -> None:
    """승인하지 않은 회의의 목소리를 지운다."""
    with pool.connection() as conn:
        delete_unnamed(conn, run_id)


def delete_unnamed(conn: Connection[Any], run_id: UUID) -> None:
    conn.execute(
        """
        DELETE FROM speaker_voices WHERE name IS NULL
          AND meeting_id = (SELECT meeting_id FROM runs WHERE run_id = %s)
        """,
        (run_id,),
    )


def list_voices(pool: Pool) -> list[tuple[str, str, int, bool]]:
    """프로젝트 이름, 사람, 기억한 회의 수, 기억하지 않기로 했는지."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT p.name AS project, m.name, m.voice_off,
                   count(DISTINCT v.meeting_id) AS meetings
            FROM project_members m
            JOIN projects p USING (project_id)
            LEFT JOIN speaker_voices v ON v.project_id = m.project_id AND v.name = m.name
            WHERE p.ended_at IS NULL
            GROUP BY p.project_id, p.name, p.created_at, m.name, m.voice_off, m.sort_order
            HAVING m.voice_off OR count(v.meeting_id) > 0
            ORDER BY p.created_at DESC, m.sort_order
            """
        ).fetchall()

    return [(r["project"], r["name"], r["meetings"], r["voice_off"]) for r in rows]


def set_voice(pool: Pool, project: str, name: str, on: bool) -> bool:
    """끄면 그 사람의 목소리를 지우고 다시 저장하지 않는다. 없는 사람이면 False.

    승인을 기다리는 회의의 목소리는 누구 것인지 확실하지 않으므로, 끌 때 프로젝트 전체를 지운다.
    """
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            UPDATE project_members m SET voice_off = %s
            FROM projects p
            WHERE p.project_id = m.project_id AND p.ended_at IS NULL
              AND p.name = %s AND m.name = %s
            RETURNING m.project_id
            """,
            (not on, project, name),
        ).fetchone()

        if row is None:
            return False

        if not on:
            conn.execute(
                "DELETE FROM speaker_voices WHERE project_id = %s AND (name = %s OR name IS NULL)",
                (row["project_id"], name),
            )
        detail = {"project_id": str(row["project_id"]), "name": name}
        write_log(conn, "voice_on" if on else "voice_off", detail=detail)

    return True
