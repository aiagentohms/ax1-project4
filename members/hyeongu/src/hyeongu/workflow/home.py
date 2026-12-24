"""홈 탭을 지금 상태로 다시 그린다 (D40). 승인할 회의나 업무가 바뀔 때마다 부른다."""

import logging
from uuid import uuid4

from hyeongu.core.db import Pool, wait_lock
from hyeongu.core.http import ExternalError
from hyeongu.core.tasks import OPEN, Task
from hyeongu.integrations import slack
from hyeongu.integrations.slack_home import MAX_WAITING, WaitingMeeting, home_blocks

logger = logging.getLogger("uvicorn.error")


def refresh_home(pool: Pool, user_id: str, notice: str | None = None) -> bool:
    """실패해도 예외를 내지 않는다. 같은 내용이 DM에도 있다. notice는 맨 위에 보여 줄 안내."""
    try:
        # 동시에 그리면 옛 내용이 나중에 도착해 남을 수 있다
        with wait_lock(pool, f"home:{user_id}"):
            blocks = home_blocks(
                list_waiting(pool, user_id), list_my_tasks(pool, user_id), notice, uuid4().hex[:8]
            )
            slack.publish_home(pool, user_id, blocks)
    except slack.SlackError as e:
        if e.code != "not_enabled":  # 앱 설정에서 홈 탭을 켜지 않았으면 DM만 쓴다
            logger.warning("홈 탭을 그리지 못함: %s", e)
        return False
    except Exception:
        logger.exception("홈 탭을 그리지 못함")
        return False

    return True


def list_waiting(pool: Pool, user_id: str) -> list[WaitingMeeting]:
    """이 사람의 승인을 기다리는 회의. 승인 메시지를 보낸 것만, 최근 것부터."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT coalesce(m.title, r.meeting_id) AS title, p.name AS project, m.held_on,
                   i.external_id AS ts, i.payload->>'channel' AS channel
            FROM runs r
            JOIN external_items i ON i.service = %s AND i.item_key = r.run_id || ':approval'
            LEFT JOIN meetings m USING (meeting_id)
            LEFT JOIN projects p USING (project_id)
            WHERE r.approver_id = %s AND r.status = 'WAITING_APPROVAL'
              AND i.external_id IS NOT NULL
            ORDER BY r.created_at DESC
            """,
            (slack.SERVICE, user_id),
        ).fetchall()

    return [
        WaitingMeeting(
            row["title"],
            row["project"],
            row["held_on"],
            link_to(pool, row["channel"], row["ts"]) if number < MAX_WAITING else None,
        )
        for number, row in enumerate(rows)
    ]


def link_to(pool: Pool, channel: str, ts: str) -> str | None:
    try:
        return slack.message_link(pool, channel, ts)
    except ExternalError:
        return None  # 사람이 메시지를 지웠다


def list_my_tasks(pool: Pool, user_id: str) -> list[tuple[Task, str | None, str]]:
    """이 사람이 맡았고 아직 끝나지 않은 업무, 프로젝트 이름, 회의 이름. 기한이 가까운 것부터.

    종료한 프로젝트의 업무는 뺀다. 프로젝트 없이 올린 회의의 업무는 넣는다.
    """
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT t.run_id, t.number, t.title, t.owner, t.user_id, t.due,
                   t.status, t.version, t.changed_by, t.warning, t.changed_run,
                   p.name AS project, coalesce(m.title, r.meeting_id) AS meeting
            FROM tasks t
            JOIN runs r USING (run_id)
            LEFT JOIN meetings m USING (meeting_id)
            LEFT JOIN projects p USING (project_id)
            WHERE t.user_id = %s AND t.status = ANY(%s) AND p.ended_at IS NULL
            ORDER BY t.due NULLS LAST, r.created_at, t.number
            """,
            (user_id, list(OPEN)),
        ).fetchall()

    found = []

    for row in rows:
        project, meeting = row.pop("project"), row.pop("meeting")
        found.append((Task(**row), project, meeting))

    return found


def list_users(pool: Pool) -> list[str]:
    """홈 탭에 보여 줄 것이 있는 사람."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT approver_id AS user_id FROM runs WHERE status = 'WAITING_APPROVAL'
            UNION SELECT user_id FROM tasks WHERE user_id IS NOT NULL
            """
        ).fetchall()

    return [row["user_id"] for row in rows]
