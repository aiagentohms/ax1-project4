"""Google Calendar에 마감 일정 쓰기, 다시 읽어 비교하기, 되돌리기 (D21).

관리자가 할 일의 마감을 한눈에 보는 용도라 담당자와 제목만 적는다.
"""

import time
from dataclasses import replace
from datetime import date, timedelta
from functools import cache, partial
from typing import Any
from urllib.parse import quote
from uuid import UUID

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials

from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.external_items import ExternalItem, change_payload, mark_item, plan_item
from hyeongu.core.http import ChangedError, ExternalError, UnknownResultError, call
from shared.schemas.result import ActionItem

API = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.events"
SERVICE = "calendar"


def require_settings() -> tuple[str, str]:
    """서비스 계정 키 파일 경로와 캘린더 ID. 없으면 예외."""
    key_file, calendar_id = settings.google_service_account_file, settings.google_calendar_id

    if not key_file or not calendar_id:
        raise ValueError(
            "GOOGLE_SERVICE_ACCOUNT_FILE과 GOOGLE_CALENDAR_ID가 필요합니다. .env를 확인하세요."
        )

    return key_file, calendar_id


def event_id(run_id: UUID, number: int) -> str:
    """일정 ID를 우리가 정한다. 같은 ID는 두 번 만들 수 없어 중복이 생기지 않는다."""
    return f"{run_id.hex}{number}"


def check_access(pool: Pool, run_id: UUID) -> None:
    """캘린더를 읽을 수 있는지 본다. 다른 서비스에 쓰기 전에 부른다."""
    calendar(pool, run_id, "GET", "?maxResults=1", write=False)


def write_event(pool: Pool, run_id: UUID, number: int, task: ActionItem) -> ExternalItem:
    """마감일에 종일 일정을 만든다. 이미 만든 것은 건너뛴다."""
    if task.due is None:
        raise ValueError("마감일이 없는 할 일은 일정으로 만들 수 없습니다.")

    payload = event_payload(task.task, task.owner, task.due)
    item, created = plan_item(pool, run_id, SERVICE, f"{run_id}:{number}", payload)

    if item.status != "예정":
        return item

    new_id = event_id(run_id, number)

    # 전에 쓰다가 멈췄으면 만들어졌는지부터 본다
    if created or not is_created(pool, run_id, new_id):
        create_event(pool, item, new_id)

    return mark_item(pool, item, "생성됨", new_id)


def event_payload(title: str, owner: str | None, due: date) -> dict[str, Any]:
    return {
        "제목": f"[{owner}] {title}" if owner else title,
        "시작": due.isoformat(),
        "끝": (due + timedelta(days=1)).isoformat(),  # 종일 일정의 끝은 다음 날
        "설명": "",  # 비워 둔다. 사람이 적은 메모가 있는지 비교할 때 쓴다
        "장소": "",
    }


def edit_event(pool: Pool, item: ExternalItem, payload: dict[str, Any]) -> None:
    """일정의 제목과 날짜를 바꾸고 다시 읽어 확인한다. 사람이 고친 일정이면 예외를 낸다."""
    if payload == item.payload:
        return

    event = get_event(pool, item)
    wanted = replace(item, payload=payload)

    try:
        compare(wanted, event)  # 바꾼 직후 꺼졌으면 이미 새 값이다
    except ChangedError:
        compare(item, event)

        try:
            # 읽은 뒤에 누가 고쳤으면 etag가 달라져 412로 거절된다
            calendar(
                pool,
                item.run_id,
                "PATCH",
                f"/{item.external_id}",
                write=True,
                json=event_body(payload),
                etag=event["etag"],
            )
        except UnknownResultError:
            pass  # 바로 아래에서 다시 읽어 확인한다 (T6)

        check_event(pool, wanted)

    before = {name: item.payload[name] for name in ("제목", "시작", "끝")}
    change_payload(pool, item, payload, before)


def event_body(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "summary": payload["제목"],
        "start": {"date": payload["시작"]},
        "end": {"date": payload["끝"]},
    }


def create_event(pool: Pool, item: ExternalItem, new_id: str) -> None:
    """결과를 모르면 조회하고, 없으면 같은 ID로 다시 보낸다 (T6)."""
    body = {"id": new_id, **event_body(item.payload)}

    for attempt in range(settings.external_max_attempts):
        try:
            calendar(pool, item.run_id, "POST", "", write=True, json=body)
            return
        except UnknownResultError:
            time.sleep(2**attempt)  # 1초, 2초, 4초
        except ExternalError as e:
            if e.status == 409:  # 앞서 보낸 요청이 처리됐다. 값은 check_event가 본다
                return
            raise

        if is_created(pool, item.run_id, new_id):
            return

    raise UnknownResultError(f"일정을 만들지 못했습니다: {item.item_key}")


def check_event(pool: Pool, item: ExternalItem) -> dict[str, Any]:
    """다시 읽어 우리가 쓴 값과 같은지 본다. 다르면 예외, 같으면 읽은 일정."""
    event = get_event(pool, item)
    compare(item, event)

    return event


def compare(item: ExternalItem, event: dict[str, Any]) -> None:
    if event["status"] == "cancelled":
        raise ExternalError(f"지워진 일정입니다: {item.external_id}")

    current = {
        "제목": event.get("summary", ""),
        "시작": event["start"].get("date"),  # 시간이 있는 일정으로 바꾸면 없다
        "끝": event["end"].get("date"),
        "설명": event.get("description", ""),
        "장소": event.get("location", ""),
    }
    changed = [name for name, value in item.payload.items() if current[name] != value]

    if changed:
        raise ChangedError(
            f"일정이 우리가 쓴 값과 다릅니다: {item.external_id} {', '.join(changed)}"
        )


def undo_event(pool: Pool, item: ExternalItem) -> ExternalItem:
    """일정을 지운다. 사람이 고친 일정이면 건드리지 않고 예외를 낸다."""
    if item.status != "생성됨" or item.external_id is None:
        raise ValueError(f"되돌릴 수 있는 상태가 아닙니다: {item.item_key} {item.status}")

    event = get_event(pool, item)

    if event["status"] != "cancelled":
        compare(item, event)

        try:
            # 읽은 뒤에 누가 고쳤으면 etag가 달라져 412로 거절된다
            calendar(
                pool,
                item.run_id,
                "DELETE",
                f"/{item.external_id}",
                write=True,
                etag=event["etag"],
            )
        except UnknownResultError:
            pass  # 바로 아래에서 다시 읽어 확인한다

        if get_event(pool, item)["status"] != "cancelled":
            raise UnknownResultError(f"일정이 지워지지 않았습니다: {item.external_id}")

    return mark_item(pool, item, "되돌림", item.external_id)


def restore_event(pool: Pool, item: ExternalItem) -> ExternalItem:
    """지운 일정을 같은 ID로 되살린다. 우리가 쓴 값과 같은지 다시 읽어 확인한다."""
    event = get_event(pool, item)

    if event["status"] == "cancelled":
        try:
            calendar(
                pool,
                item.run_id,
                "PATCH",
                f"/{item.external_id}",
                write=True,
                json={"status": "confirmed"},
                etag=event["etag"],
            )
        except UnknownResultError:
            pass  # 바로 아래에서 다시 읽어 확인한다 (T6)

    check_event(pool, item)
    assert item.external_id is not None  # 만든 적이 있는 일정만 되살린다

    return mark_item(pool, item, "생성됨", item.external_id)


def is_created(pool: Pool, run_id: UUID, target_id: str) -> bool:
    """앞서 보낸 쓰기가 처리됐는지 본다. 조회도 실패하면 결과를 모르는 것이다."""
    try:
        return find_event(pool, run_id, target_id) is not None
    except ExternalError as e:
        raise UnknownResultError(f"일정이 만들어졌는지 알 수 없습니다: {e}") from e


def find_event(pool: Pool, run_id: UUID, target_id: str) -> dict[str, Any] | None:
    try:
        return calendar(pool, run_id, "GET", f"/{target_id}", write=False)
    except ExternalError as e:
        if e.status == 404:
            return None
        raise


def get_event(pool: Pool, item: ExternalItem) -> dict[str, Any]:
    """지운 일정도 읽힌다. status가 cancelled로 온다."""
    return calendar(pool, item.run_id, "GET", f"/{item.external_id}", write=False)


def calendar(
    pool: Pool,
    run_id: UUID,
    method: str,
    path: str,
    *,
    write: bool,
    json: dict[str, Any] | None = None,
    etag: str | None = None,
) -> dict[str, Any]:
    _, calendar_id = require_settings()
    url = f"{API}/calendars/{quote(calendar_id, safe='')}/events{path}"
    headers = {"Authorization": f"Bearer {access_token()}"}

    if etag:
        headers["If-Match"] = etag

    return call(pool, run_id, method, url, headers=headers, json=json, write=write)


def access_token() -> str:
    """서비스 계정 키로 받은 토큰. 만료되면 새로 받는다."""
    try:
        credentials = load_credentials()
        if not credentials.valid:
            credentials.refresh(partial(Request(), timeout=int(settings.external_timeout)))
    except (GoogleAuthError, OSError, ValueError) as e:
        raise ExternalError(f"Google 토큰을 받지 못했습니다: {type(e).__name__}") from e

    return credentials.token


@cache
def load_credentials() -> Credentials:
    key_file, _ = require_settings()

    return Credentials.from_service_account_file(key_file, scopes=[SCOPE])
