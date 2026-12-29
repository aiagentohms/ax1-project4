"""Notion 페이지 만들기, 다시 읽어 비교하기, 되돌리기 (D20).

할 일과 회의가 함께 쓴다. 칸과 본문의 모양은 notion_pages.py에 있다.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.external_items import ExternalItem, mark_item, plan_item
from hyeongu.core.http import ChangedError, ExternalError, UnknownResultError, call

API = "https://api.notion.com/v1"
VERSION = "2025-09-03"
SERVICE = "notion"
FIND_WAITS = (1, 2, 4)  # 결과를 모를 때 조회하기 전마다 기다리는 시간(초)
MAX_BLOCKS = 100  # 페이지를 만들 때 함께 보낼 수 있는 본문 줄 수
BODY = "본문"  # payload에서 본문을 담는 키. 값은 [블록 종류, 글] 목록

type Payload = dict[str, Any]


@dataclass(frozen=True)
class PageKind:
    """표 하나에 들어가는 페이지의 모양."""

    key: str  # 만들어졌는지 조회할 때 쓰는 칸
    to_properties: Callable[[Payload], dict[str, Any]]
    from_properties: Callable[[dict[str, Any]], Payload]


@dataclass(frozen=True)
class NotionSettings:
    token: str
    task_db_id: str
    meeting_db_id: str


def require_settings() -> NotionSettings:
    """Notion 설정. 하나라도 없으면 예외."""
    token, task_db_id = settings.notion_token, settings.notion_db_id
    meeting_db_id = settings.notion_meeting_db_id

    if not token or not task_db_id or not meeting_db_id:
        raise ValueError(
            "NOTION_TOKEN, NOTION_DB_ID, NOTION_MEETING_DB_ID가 필요합니다. .env를 확인하세요."
        )

    return NotionSettings(token.get_secret_value(), task_db_id, meeting_db_id)


def write_page(
    pool: Pool, run_id: UUID, kind: PageKind, source_id: str, item_key: str, payload: Payload
) -> ExternalItem:
    """페이지를 만든다. 이미 만든 것은 건너뛴다."""
    blocks = to_blocks(payload.get(BODY, []))

    if len(blocks) > MAX_BLOCKS:
        raise ExternalError(f"본문이 {len(blocks)}줄입니다. {MAX_BLOCKS}줄까지 쓸 수 있습니다.")

    item, created = plan_item(pool, run_id, SERVICE, item_key, payload)

    if item.status != "예정":
        return item

    if not created:  # 전에 쓰다가 멈췄다. 만들어졌는지부터 본다
        return mark_item(pool, item, "생성됨", wait_for_page(pool, kind, item, source_id))

    try:
        page = notion(
            pool,
            run_id,
            "POST",
            "/pages",
            write=True,
            json={
                "parent": {"type": "data_source_id", "data_source_id": source_id},
                "properties": kind.to_properties(payload),
                "children": blocks,
            },
        )
        page_id = page["id"]
    except UnknownResultError:
        page_id = wait_for_page(pool, kind, item, source_id)

    return mark_item(pool, item, "생성됨", page_id)


def check_page(pool: Pool, kind: PageKind, item: ExternalItem) -> dict[str, Any]:
    """다시 읽어 우리가 쓴 값과 같은지 본다. 다르면 예외, 같으면 읽은 페이지."""
    page = get_page(pool, item)
    compare(pool, kind, item, page)

    return page


def compare(pool: Pool, kind: PageKind, item: ExternalItem, page: dict[str, Any]) -> None:
    if page["in_trash"]:
        raise ExternalError(f"Notion 페이지가 휴지통에 있습니다: {item.external_id}")

    current = kind.from_properties(page["properties"])

    if BODY in item.payload:
        current[BODY] = read_body(pool, item)

    changed = [name for name, value in item.payload.items() if current[name] != value]

    if changed:
        raise ChangedError(
            f"Notion 값이 우리가 쓴 값과 다릅니다: {item.external_id} {', '.join(changed)}"
        )


def undo_page(pool: Pool, kind: PageKind, item: ExternalItem) -> ExternalItem:
    """휴지통으로 보낸다. 사람이 고친 페이지면 건드리지 않고 예외를 낸다."""
    if item.status != "생성됨" or item.external_id is None:
        raise ValueError(f"되돌릴 수 있는 상태가 아닙니다: {item.item_key} {item.status}")

    page = get_page(pool, item)

    if not page["in_trash"]:
        compare(pool, kind, item, page)

        try:
            notion(
                pool,
                item.run_id,
                "PATCH",
                f"/pages/{item.external_id}",
                write=True,
                json={"in_trash": True},
            )
        except UnknownResultError:
            pass  # 바로 아래에서 다시 읽어 확인한다

        if not get_page(pool, item)["in_trash"]:
            raise UnknownResultError(f"휴지통으로 가지 않았습니다: {item.external_id}")

    return mark_item(pool, item, "되돌림", item.external_id)


def find_page(pool: Pool, kind: PageKind, item: ExternalItem, source_id: str) -> str | None:
    """우리가 적어 둔 키로 페이지를 찾는다. 휴지통에 있는 것은 나오지 않는다."""
    condition = {"property": kind.key, "rich_text": {"equals": item.payload[kind.key]}}
    found = notion(
        pool,
        item.run_id,
        "POST",
        f"/data_sources/{source_id}/query",
        write=False,
        json={"filter": condition},
    )["results"]

    if len(found) > 1:
        raise ExternalError(f"같은 페이지가 {len(found)}개 있습니다: {item.item_key}")

    return found[0]["id"] if found else None


def wait_for_page(pool: Pool, kind: PageKind, item: ExternalItem, source_id: str) -> str:
    """만들어졌는지 모를 때 몇 번 조회한다. 끝까지 없으면 사람에게 넘긴다."""
    reason = ""

    for seconds in FIND_WAITS:
        time.sleep(seconds)

        try:
            if page_id := find_page(pool, kind, item, source_id):
                return page_id
        except ExternalError as e:  # 조회도 실패했으니 여전히 모른다
            reason = f" ({e})"

    raise UnknownResultError(f"Notion에 만들어졌는지 알 수 없습니다: {item.item_key}{reason}")


def data_source_id(pool: Pool, run_id: UUID, db_id: str) -> str:
    """페이지를 만들 때 부모로 쓰는 ID. 표 ID와 다르다."""
    sources = notion(pool, run_id, "GET", f"/databases/{db_id}", write=False)["data_sources"]

    if len(sources) != 1:
        raise ExternalError(f"표의 data source가 {len(sources)}개입니다. 1개여야 합니다.")

    return sources[0]["id"]


def page_url(item: ExternalItem) -> str | None:
    """페이지 주소. 아직 ID를 모르면 None."""
    if item.external_id is None:
        return None

    return f"https://www.notion.so/{item.external_id.replace('-', '')}"


def get_page(pool: Pool, item: ExternalItem) -> dict[str, Any]:
    return notion(pool, item.run_id, "GET", f"/pages/{item.external_id}", write=False)


def read_body(pool: Pool, item: ExternalItem) -> list[list[str]]:
    """본문을 [블록 종류, 글] 목록으로 읽는다. 사람이 덧붙인 줄도 그대로 나온다."""
    body: list[list[str]] = []
    path = f"/blocks/{item.external_id}/children?page_size=100"
    cursor = ""

    while True:
        found = notion(pool, item.run_id, "GET", path + cursor, write=False)

        for block in found["results"]:
            text = from_text(block[block["type"]].get("rich_text", []))
            body.append([block["type"], text])
            if block["has_children"]:  # 우리는 하위 줄을 쓰지 않는다
                body.append(["하위 줄", ""])

        if not found["has_more"]:
            return body

        cursor = f"&start_cursor={found['next_cursor']}"


def notion(
    pool: Pool,
    run_id: UUID,
    method: str,
    path: str,
    *,
    write: bool,
    json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    token = require_settings().token
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": VERSION}

    return call(pool, run_id, method, API + path, headers=headers, json=json, write=write)


def to_blocks(body: list[list[str]]) -> list[dict[str, Any]]:
    return [{"type": kind, kind: {"rich_text": to_text(text)}} for kind, text in body]


def to_text(text: str) -> list[dict[str, Any]]:
    """Notion은 텍스트 조각 하나에 2,000자까지 받는다."""
    return [{"text": {"content": text[i : i + 2000]}} for i in range(0, len(text), 2000)]


def from_text(parts: list[dict[str, Any]]) -> str:
    return "".join(part["plain_text"] for part in parts)
