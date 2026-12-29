"""등록하다가 실패했을 때 이미 만든 것을 되돌린다 (T7, T8)."""

from dataclasses import dataclass
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool
from hyeongu.core.external_items import ExternalItem, list_items, mark_item
from hyeongu.core.http import ChangedError, ExternalError
from hyeongu.integrations import calendar, notion, notion_pages

UNKNOWN = "만들어졌는지 확인하지 못했습니다."
CHANGED = "사람이 고친 것이라 지우지 않았습니다."
FAILED = "지우지 못했습니다."
UNTOUCHED = "아직 지우지 않았습니다."


@dataclass(frozen=True)
class Leftover:
    """되돌리지 못해 사람이 확인해야 하는 것."""

    service: str
    title: str
    reason: str
    url: str | None  # Notion 페이지 주소
    day: str | None  # Calendar 일정의 날짜


def compensate(pool: Pool, run_id: UUID, unknown: bool) -> bool:
    """만든 것을 Calendar 일정 → Notion 업무 → 회의 페이지 순서로 지운다. 모두 지웠으면 True.

    하나를 지우지 못해도 나머지는 끝까지 시도한다. Slack 메시지는 되돌리지 않는다.
    `예정`인 것도 찾아본다. 만든 직후 꺼졌으면 만들고도 `예정`으로 남아 있다.
    unknown은 마지막 쓰기가 처리됐는지 모르는지. False면 찾아서 없는 것은 만들어지지 않았다.
    """
    done = True

    for item in sorted(external_only(pool, run_id), key=undo_order):
        try:
            if item.status == "예정":
                found = find(pool, item)
                if found is None and not unknown:
                    continue
                if found is None:
                    raise ExternalError(UNKNOWN)
                item = mark_item(pool, item, "생성됨", found)
            undo(pool, item)
        except ExternalError as e:
            done = False
            log_failure(pool, item, e)

    return done


def external_only(pool: Pool, run_id: UUID) -> list[ExternalItem]:
    """Notion과 Calendar에 남아 있거나 남아 있을 수 있는 것."""
    return [
        item
        for item in list_items(pool, run_id)
        if item.service in (notion.SERVICE, calendar.SERVICE) and item.status != "되돌림"
    ]


def is_meeting(item: ExternalItem) -> bool:
    return item.item_key.endswith(":meeting")


def undo_order(item: ExternalItem) -> tuple[bool, bool, str]:
    return item.service != calendar.SERVICE, is_meeting(item), item.item_key


def find(pool: Pool, item: ExternalItem) -> str | None:
    """만들어졌는지 모르는 것을 한 번 더 찾는다."""
    if item.service == calendar.SERVICE:
        target = calendar.event_id(item.run_id, int(item.item_key.rsplit(":", 1)[1]))
        return target if calendar.find_event(pool, item.run_id, target) else None

    config = notion.require_settings()
    db_id = config.meeting_db_id if is_meeting(item) else config.task_db_id
    source_id = notion.data_source_id(pool, item.run_id, db_id)

    return notion.find_page(pool, page_kind(item), item, source_id)


def undo(pool: Pool, item: ExternalItem) -> None:
    if item.service == calendar.SERVICE:
        calendar.undo_event(pool, item)
    else:
        notion.undo_page(pool, page_kind(item), item)


def page_kind(item: ExternalItem) -> notion.PageKind:
    return notion_pages.MEETING if is_meeting(item) else notion_pages.TASK


def log_failure(pool: Pool, item: ExternalItem, error: ExternalError) -> None:
    if item.status == "예정":
        reason = UNKNOWN
    else:
        reason = CHANGED if isinstance(error, ChangedError) else FAILED

    detail = {"service": item.service, "item_key": item.item_key, "reason": reason}

    with pool.connection() as conn:
        write_log(conn, "undo_failed", run_id=item.run_id, error=str(error), detail=detail)


def leftovers(pool: Pool, run_id: UUID) -> list[Leftover]:
    """MANUAL_REQUIRED로 끝난 실행이 외부에 남긴 것."""
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT detail FROM audit_logs
            WHERE run_id = %s AND action = 'undo_failed' ORDER BY id
            """,
            (run_id,),
        ).fetchall()
        tried = conn.execute(
            "SELECT 1 FROM audit_logs WHERE run_id = %s AND to_status = 'COMPENSATING'",
            (run_id,),
        ).fetchone()

    reasons = {(row["detail"]["service"], row["detail"]["item_key"]): row["detail"] for row in rows}
    left = []

    for item in sorted(external_only(pool, run_id), key=undo_order):
        failure = reasons.get((item.service, item.item_key))

        if item.status == "예정" and tried and failure is None:
            continue  # 되돌릴 때 찾아봤고, 만들어지지 않은 것이 확실하다

        default = UNKNOWN if item.status == "예정" else UNTOUCHED
        left.append(
            Leftover(
                item.service,
                item.payload["제목"],
                failure["reason"] if failure else default,
                notion.page_url(item) if item.service == notion.SERVICE else None,
                item.payload.get("시작"),
            )
        )

    return left
