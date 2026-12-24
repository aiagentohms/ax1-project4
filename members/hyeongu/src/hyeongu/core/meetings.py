"""Slack 입력창으로 받은 프로젝트와 회의."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool
from hyeongu.models import Meeting, Speaker
from hyeongu.transcript import parse_transcript

DECIDER = "결정권자"  # 추출 프롬프트가 이 말로 결정권자를 찾는다
ID_PREFIX = "slack-"  # 평가셋 회의(P1, S1 …)와 구분한다


@dataclass(frozen=True)
class Person:
    name: str
    position: str = ""  # 직위. 비어 있어도 된다


@dataclass(frozen=True)
class NewMeeting:
    meeting_id: str
    project_id: UUID | None  # 단발성 회의면 None
    title: str
    date: date
    attendees: list[Person]
    decider: str | None
    approver_id: str
    file_id: str
    uploaded_by: str


@dataclass(frozen=True)
class Project:
    name: str
    channel_id: str | None
    user_ids: list[str]  # 만든 사람과 Slack에 연결한 참여자
    ended: bool


def create_project(pool: Pool, name: str, members: list[Person], user_id: str) -> UUID | None:
    """프로젝트와 참여자를 함께 저장한다. 진행 중인 것 중에 같은 이름이 있으면 None."""
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            """
            INSERT INTO projects (project_id, name, created_by) VALUES (%s, %s, %s)
            ON CONFLICT (name) WHERE ended_at IS NULL DO NOTHING
            RETURNING project_id
            """,
            (uuid4(), name, user_id),
        ).fetchone()

        if row is None:
            return None

        for order, member in enumerate(members):
            conn.execute(
                """
                INSERT INTO project_members (project_id, name, position, sort_order)
                VALUES (%s, %s, %s, %s)
                """,
                (row["project_id"], member.name, member.position, order),
            )

        return row["project_id"]


def link_members(pool: Pool, project_id: UUID, links: dict[str, str], user_id: str) -> None:
    """참여자 이름에 Slack 사용자 ID를 연결한다. 프로젝트를 만든 사람만 할 수 있다."""
    with pool.connection() as conn, conn.transaction():
        for name, slack_user_id in links.items():
            conn.execute(
                """
                UPDATE project_members m SET slack_user_id = %s
                FROM projects p
                WHERE p.project_id = m.project_id AND p.created_by = %s
                  AND m.project_id = %s AND m.name = %s
                """,
                (slack_user_id, user_id, project_id, name),
            )


def list_projects(pool: Pool, limit: int) -> list[tuple[UUID, str]]:
    """진행 중인 프로젝트. 최근에 만든 순서."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT project_id, name FROM projects
            WHERE ended_at IS NULL ORDER BY created_at DESC LIMIT %s
            """,
            (limit,),
        ).fetchall()

    return [(row["project_id"], row["name"]) for row in rows]


def list_endable_projects(pool: Pool, user_id: str, limit: int) -> list[tuple[UUID, str]]:
    """이 사람이 종료할 수 있는 프로젝트. 최근에 만든 순서."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT project_id, name FROM projects p
            WHERE ended_at IS NULL AND (
                created_by = %(user)s OR EXISTS (
                    SELECT 1 FROM project_members m
                    WHERE m.project_id = p.project_id AND m.slack_user_id = %(user)s
                )
            )
            ORDER BY created_at DESC LIMIT %(limit)s
            """,
            {"user": user_id, "limit": limit},
        ).fetchall()

    return [(row["project_id"], row["name"]) for row in rows]


def end_project(pool: Pool, project_id: UUID, user_id: str) -> str | None:
    """프로젝트를 종료하고 감사로그를 남긴다. 종료하지 않았으면 그 이유 (T5)."""
    project = get_project(pool, project_id)
    detail = {"project_id": str(project_id)}

    with pool.connection() as conn, conn.transaction():
        if user_id not in project.user_ids:
            reason = "프로젝트를 만든 사람이나 연결된 참여자만 종료할 수 있습니다."
            write_log(conn, "project_end_refused", actor=user_id, error=reason, detail=detail)
            return reason

        row = conn.execute(
            """
            UPDATE projects SET ended_at = now()
            WHERE project_id = %s AND ended_at IS NULL RETURNING project_id
            """,
            (project_id,),
        ).fetchone()

        if row is None:
            return "이미 종료한 프로젝트입니다."

        conn.execute("DELETE FROM speaker_voices WHERE project_id = %s", (project_id,))
        write_log(conn, "project_ended", actor=user_id, detail=detail)

    return None


def project_name(pool: Pool, run_id: UUID) -> str | None:
    """이 회의의 프로젝트 이름. 프로젝트 없이 올렸으면 None."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT p.name FROM runs r
            JOIN meetings m USING (meeting_id)
            JOIN projects p USING (project_id)
            WHERE r.run_id = %s
            """,
            (run_id,),
        ).fetchone()

    return row["name"] if row else None


def get_members(pool: Pool, project_id: UUID) -> list[Person]:
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT name, position FROM project_members
            WHERE project_id = %s ORDER BY sort_order
            """,
            (project_id,),
        ).fetchall()

    return [Person(row["name"], row["position"]) for row in rows]


def get_project(pool: Pool, project_id: UUID) -> Project:
    with pool.connection() as conn:
        project = conn.execute(
            """
            SELECT name, created_by, slack_channel_id, ended_at IS NOT NULL AS ended
            FROM projects WHERE project_id = %s
            """,
            (project_id,),
        ).fetchone()
        members = conn.execute(
            """
            SELECT slack_user_id FROM project_members
            WHERE project_id = %s AND slack_user_id IS NOT NULL ORDER BY sort_order
            """,
            (project_id,),
        ).fetchall()

    if project is None:
        raise ValueError(f"없는 프로젝트입니다: {project_id}")

    user_ids = [project["created_by"], *(row["slack_user_id"] for row in members)]

    return Project(project["name"], project["slack_channel_id"], user_ids, project["ended"])


def save_channel(pool: Pool, project_id: UUID, channel_id: str) -> None:
    with pool.connection() as conn:
        conn.execute(
            "UPDATE projects SET slack_channel_id = %s WHERE project_id = %s",
            (channel_id, project_id),
        )


def project_of_channel(pool: Pool, channel_id: str | None) -> tuple[UUID, str] | None:
    """이 채널을 쓰는 진행 중인 프로젝트의 ID와 이름. 없으면 None."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT project_id, name FROM projects
            WHERE slack_channel_id = %s AND ended_at IS NULL
            """,
            (channel_id,),
        ).fetchone()

    return (row["project_id"], row["name"]) if row else None


def channel_in_use(pool: Pool, channel_id: str) -> bool:
    """종료한 프로젝트의 채널도 다시 쓰지 않는다."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM projects WHERE slack_channel_id = %s", (channel_id,)
        ).fetchone()

    return row is not None


def project_channel(pool: Pool, run_id: UUID) -> str | None:
    """이 실행이 속한 프로젝트의 채널. 단발성 회의나 종료한 프로젝트면 None."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT p.slack_channel_id
            FROM runs r
            JOIN meetings m USING (meeting_id)
            JOIN projects p USING (project_id)
            WHERE r.run_id = %s AND p.ended_at IS NULL
            """,
            (run_id,),
        ).fetchone()

    return row["slack_channel_id"] if row else None


def save_meeting(pool: Pool, meeting: NewMeeting) -> None:
    """회의를 저장한다. 같은 입력창을 두 번 제출하면 처음 것만 남는다 (T4)."""
    with pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO meetings (
                meeting_id, project_id, title, held_on, attendees, decider, file_id, uploaded_by
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (meeting_id) DO NOTHING
            """,
            (
                meeting.meeting_id,
                meeting.project_id,
                meeting.title,
                meeting.date,
                # 목록으로 저장해야 참석자 순서가 유지된다
                Jsonb([{"name": p.name, "position": p.position} for p in meeting.attendees]),
                meeting.decider,
                meeting.file_id,
                meeting.uploaded_by,
            ),
        )


def get_upload(pool: Pool, run_id: UUID) -> NewMeeting | None:
    """Slack에서 올린 회의. 평가셋 회의로 시작한 실행이면 None."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT m.*, r.approver_id
            FROM runs r JOIN meetings m USING (meeting_id) WHERE r.run_id = %s
            """,
            (run_id,),
        ).fetchone()

    if row is None:
        return None

    return NewMeeting(
        meeting_id=row["meeting_id"],
        project_id=row["project_id"],
        title=row["title"],
        date=row["held_on"],
        attendees=[Person(person["name"], person["position"]) for person in row["attendees"]],
        decider=row["decider"],
        approver_id=row["approver_id"],
        file_id=row["file_id"],
        uploaded_by=row["uploaded_by"],
    )


def save_transcript(
    pool: Pool, meeting_id: str, transcript: str, speakers: Sequence[Speaker] = ()
) -> None:
    """대본과, 녹음이면 화자에 붙인 이름을 저장한다."""
    with pool.connection() as conn:
        conn.execute(
            "UPDATE meetings SET transcript = %s, speakers = %s WHERE meeting_id = %s",
            (transcript, Jsonb([asdict(speaker) for speaker in speakers]), meeting_id),
        )


def get_speakers(pool: Pool, meeting_id: str) -> list[Speaker]:
    """녹음에서 나눈 화자. 대본을 올린 회의와 평가셋 회의는 비어 있다."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT speakers FROM meetings WHERE meeting_id = %s", (meeting_id,)
        ).fetchone()

    return [Speaker(**speaker) for speaker in row["speakers"]] if row else []


def attendee_roles(attendees: Sequence[Person], decider: str | None) -> dict[str, str]:
    return {p.name: role_text(p.position, p.name == decider) for p in attendees}


def get_transcript(pool: Pool, meeting_id: str) -> str | None:
    """저장한 대본. 아직 파일을 읽지 않았으면 None."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT transcript FROM meetings WHERE meeting_id = %s", (meeting_id,)
        ).fetchone()

    return row["transcript"] if row else None


def read_meeting(pool: Pool, meeting_id: str) -> Meeting:
    """추출에 쓰는 회의. 평가셋에서 읽은 것과 같은 모양이다."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT * FROM meetings WHERE meeting_id = %s", (meeting_id,)
        ).fetchone()

    if row is None or row["transcript"] is None:
        raise ValueError(f"대본이 저장된 회의가 아닙니다: {meeting_id}")

    people = [Person(person["name"], person["position"]) for person in row["attendees"]]
    attendees = attendee_roles(people, row["decider"])

    return Meeting(
        meeting_id=meeting_id,
        title=row["title"],
        date=row["held_on"],
        attendees=attendees,
        utterances=parse_transcript(row["transcript"], attendees),
        recorded=bool(row["speakers"]),
    )


def find_same_meetings(pool: Pool, run_id: UUID) -> list[dict[str, Any]]:
    """대본이 똑같은 앞선 실행. 거절, 실패, 되돌림으로 끝난 것은 빼고 최근 것부터.

    녹음은 올릴 때마다 AI가 화자 이름을 다르게 붙일 수 있어, 이름을 빼고 비교한다.
    """
    with pool.connection() as conn:
        return conn.execute(
            r"""
            SELECT other.run_id, other.status, other.created_at, mine.speakers <> '[]' AS recorded,
                   projects.name AS project
            FROM runs me
            JOIN meetings mine ON mine.meeting_id = me.meeting_id
            JOIN meetings same ON same.transcript = mine.transcript OR (
                mine.speakers <> '[]' AND same.speakers <> '[]'
                AND regexp_replace(same.transcript, '^(\[[^]]*\]) [^:]*:', '\1', 'gn')
                  = regexp_replace(mine.transcript, '^(\[[^]]*\]) [^:]*:', '\1', 'gn')
            )
            JOIN runs other ON other.meeting_id = same.meeting_id
            LEFT JOIN projects ON projects.project_id = same.project_id
            WHERE me.run_id = %s
              AND other.created_at < me.created_at
              AND other.status NOT IN ('REJECTED', 'FAILED', 'COMPENSATED')
            ORDER BY other.created_at DESC
            """,
            (run_id,),
        ).fetchall()


def role_text(position: str, is_decider: bool) -> str:
    """평가셋의 역할과 같은 모양. 예: `팀장, 결정권자`"""
    return ", ".join(part for part in (position, DECIDER if is_decider else "") if part)
