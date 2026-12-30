"""승인한 전용 Notion 데이터 소스에만 항목을 보관합니다."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .service_config import ServiceFailure, notion_id

# 다중 데이터 소스를 지원하는 안정 버전에 고정합니다.
# https://developers.notion.com/guides/get-started/upgrade-guide-2025-09-03
VERSION = "2025-09-03"
STAMP_FIELD = "등록 시각(한국시간)"
CREATED_FIELD = "Notion 생성 시각"
PROPERTY_TYPES = {
    "항목명": "title",
    "구분": "select",
    "담당자": "rich_text",
    "Slack ID": "rich_text",
    "기한": "date",
    "상태": "select",
    "근거": "rich_text",
    "회의 ID": "rich_text",
    "항목 ID": "rich_text",
    STAMP_FIELD: "rich_text",
    CREATED_FIELD: "created_time",
}


def kst_stamp(value: datetime, *, seconds_known: bool = True) -> str:
    if value.tzinfo is None:
        raise ValueError("등록 시각에는 시간대가 필요합니다.")
    local = value.astimezone(ZoneInfo("Asia/Seoul"))
    if seconds_known:
        return local.strftime("%Y년 %m월 %d일 %H시 %M분 %S초 (KST)")
    return local.strftime("%Y년 %m월 %d일 %H시 %M분 (KST · 초 미확인)")


def rich(text: str | None) -> list[dict[str, Any]]:
    return [{"type": "text", "text": {"content": text}}] if text else []


def schema() -> dict[str, Any]:
    properties = {name: {kind: {}} for name, kind in PROPERTY_TYPES.items()}
    properties["구분"] = {
        "select": {"options": [{"name": name} for name in ("할 일", "결정", "미결")]}
    }
    properties["상태"] = {
        "select": {"options": [{"name": name} for name in ("등록됨", "검토 중", "완료", "취소")]}
    }
    properties[STAMP_FIELD]["description"] = (
        "새 항목의 첫 Notion 생성 요청 시각(한국시간·초 단위). 기존 항목은 Notion 생성 시각 기준이며 초 미확인으로 표시."
    )
    return properties


class NotionAPI:
    def __init__(self, token: str, source: str):
        self.token, self.source = token, notion_id(source)

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        # https://developers.notion.com/reference/post-page
        # https://developers.notion.com/reference/query-a-data-source
        mutating = method != "GET" and not path.endswith("/query")
        try:
            with httpx.Client(timeout=15, follow_redirects=False) as client:
                response = client.request(
                    method,
                    "https://api.notion.com/v1/" + path,
                    headers={"Authorization": "Bearer " + self.token, "Notion-Version": VERSION},
                    **kwargs,
                )
            if response.status_code not in {200, 201}:
                raise ServiceFailure(
                    response.status_code == 429 or response.status_code >= 500,
                    mutating and response.status_code >= 500,
                )
            result = response.json()
            if not isinstance(result, dict):
                raise ServiceFailure(manual=mutating)
            return result
        except httpx.HTTPError:
            raise ServiceFailure(True, mutating) from None
        except ValueError:
            raise ServiceFailure(manual=mutating) from None

    def check(self) -> None:
        # https://developers.notion.com/reference/retrieve-a-data-source
        properties = self.request("GET", "data_sources/" + self.source).get("properties", {})
        if any(
            properties.get(name, {}).get("type") != kind for name, kind in PROPERTY_TYPES.items()
        ):
            raise ValueError("Notion 데이터 소스의 필드 이름·자료형이 승인한 구성과 다릅니다.")

    def find(self, key: str) -> dict[str, Any] | None:
        result = self.request(
            "POST",
            f"data_sources/{self.source}/query",
            json={"filter": {"property": "항목 ID", "rich_text": {"equals": key}}, "page_size": 2},
        )
        rows = result.get("results", [])
        if len(rows) > 1 or result.get("has_more"):
            raise ServiceFailure(manual=True)
        return rows[0] if rows else None

    def ensure(self, item: dict[str, Any], may_create: bool) -> str:
        existing = self.find(item["key"])
        if existing:
            properties = existing.get("properties", {})

            def content(name: str, kind: str = "rich_text") -> str:
                return "".join(
                    t.get("plain_text", t.get("text", {}).get("content", ""))
                    for t in properties.get(name, {}).get(kind, [])
                )

            if (
                existing.get("parent", {}).get("data_source_id") != self.source
                or content("항목 ID") != item["key"]
                or content("항목명", "title") != item["text"]
                or content("Slack ID") != (item.get("owner") or "")
            ):
                raise ServiceFailure(manual=True)
            return notion_id(existing["id"])
        if not may_create:
            # 응답 유실 뒤 조회에 아직 나타나지 않는다고 다시 생성하면 중복될 수 있습니다.
            raise ServiceFailure(retryable=True, uncertain=True)
        properties = {
            "항목명": {"title": rich(item["text"])},
            "구분": {"select": {"name": item["kind_label"]}},
            "담당자": {"rich_text": rich(item.get("owner_name"))},
            "Slack ID": {"rich_text": rich(item.get("owner"))},
            "기한": {"date": {"start": item["due"]} if item.get("due") else None},
            "상태": {"select": {"name": "등록됨"}},
            "근거": {"rich_text": rich(item["evidence"])},
            "회의 ID": {"rich_text": rich(item["intake"])},
            "항목 ID": {"rich_text": rich(item["key"])},
            STAMP_FIELD: {"rich_text": rich(kst_stamp(datetime.now(timezone.utc)))},
        }
        result = self.request(
            "POST",
            "pages",
            json={
                "parent": {"type": "data_source_id", "data_source_id": self.source},
                "properties": properties,
            },
        )
        try:
            return notion_id(result["id"])
        except (KeyError, ValueError):
            raise ServiceFailure(manual=True) from None

    def migrate_timestamps(self) -> dict[str, int]:
        """사용자가 승인한 등록 시각 표시 추가. 기존 업무 필드와 채워진 시각은 변경하지 않는다."""
        # https://developers.notion.com/reference/update-a-data-source
        # https://developers.notion.com/reference/page-property-values#created-time
        current = self.request("GET", "data_sources/" + self.source).get("properties", {})
        expected = {name: schema()[name] for name in (STAMP_FIELD, CREATED_FIELD)}
        for name in expected:
            if name in current and current[name].get("type") != PROPERTY_TYPES[name]:
                raise ValueError(
                    "등록 시각 필드의 기존 자료형이 다릅니다. 자동 변환하지 않았습니다."
                )
        missing = {name: spec for name, spec in expected.items() if name not in current}
        if missing:
            self.request("PATCH", "data_sources/" + self.source, json={"properties": missing})
        updated, preserved, cursor = 0, 0, None
        for _ in range(20):
            page = self.request(
                "POST",
                "data_sources/" + self.source + "/query",
                json={"page_size": 100, **({"start_cursor": cursor} if cursor else {})},
            )
            for row in page.get("results", []):
                if (
                    row.get("parent", {}).get("data_source_id") != self.source
                    or row.get("in_trash")
                    or row.get("archived")
                ):
                    continue
                value = row.get("properties", {}).get(STAMP_FIELD, {}).get("rich_text", [])
                if value:
                    preserved += 1
                    continue
                created = datetime.fromisoformat(row["created_time"].replace("Z", "+00:00"))
                self.request(
                    "PATCH",
                    "pages/" + notion_id(row["id"]),
                    json={
                        "properties": {
                            STAMP_FIELD: {
                                "rich_text": rich(kst_stamp(created, seconds_known=False))
                            }
                        }
                    },
                )
                updated += 1
            if not page.get("has_more"):
                self.check()
                return {
                    "added_fields": len(missing),
                    "updated_pages": updated,
                    "preserved_pages": preserved,
                }
            cursor = page.get("next_cursor")
            if not cursor:
                raise ValueError("Notion 다음 페이지 위치를 확인할 수 없습니다.")
        raise ValueError(
            "시각 보완은 2000개 한도입니다. 기존 값은 보존했으며 수동 확인이 필요합니다."
        )

    def remove(self, identity: str, key: str) -> None:
        # https://developers.notion.com/reference/patch-page
        page = self.request("GET", "pages/" + notion_id(identity))
        actual = "".join(
            t.get("plain_text", t.get("text", {}).get("content", ""))
            for t in page.get("properties", {}).get("항목 ID", {}).get("rich_text", [])
        )
        if page.get("parent", {}).get("data_source_id") != self.source or actual != key:
            raise ServiceFailure(manual=True)
        if not page.get("archived") and not page.get("in_trash"):
            self.request("PATCH", "pages/" + notion_id(identity), json={"in_trash": True})

    def apply_task(self, task: dict[str, Any], previous: dict[str, Any]) -> None:
        # https://developers.notion.com/reference/patch-page
        statuses = {
            "REGISTERED": "등록됨",
            "ACKNOWLEDGED": "등록됨",
            "UNDER_REVIEW": "검토 중",
            "COMPLETED": "완료",
            "CANCELLED": "취소",
        }
        page = self.request("GET", "pages/" + notion_id(task["notion_id"]))
        properties = page.get("properties", {})

        def content(name: str, kind: str = "rich_text") -> str:
            return "".join(
                t.get("plain_text", t.get("text", {}).get("content", ""))
                for t in properties.get(name, {}).get(kind, [])
            )

        current = (
            content("항목명", "title"),
            content("Slack ID"),
            (properties.get("기한", {}).get("date") or {}).get("start"),
            (properties.get("상태", {}).get("select") or {}).get("name"),
        )

        def expected(value: dict[str, Any]) -> tuple[Any, ...]:
            return (
                value["item"]["text"],
                value["item"]["owner"],
                value["item"].get("due"),
                statuses[value["state"]],
            )

        if (
            page.get("in_trash")
            or page.get("parent", {}).get("data_source_id") != self.source
            or content("항목 ID") != task["id"]
            or current not in {expected(task), expected(previous)}
        ):
            raise ServiceFailure(manual=True)
        if current == expected(task):
            return
        item = task["item"]
        self.request(
            "PATCH",
            "pages/" + notion_id(task["notion_id"]),
            json={
                "properties": {
                    "항목명": {"title": rich(item["text"])},
                    "담당자": {"rich_text": rich(item.get("owner_name"))},
                    "Slack ID": {"rich_text": rich(item["owner"])},
                    "기한": {"date": {"start": item["due"]} if item.get("due") else None},
                    "상태": {"select": {"name": statuses[task["state"]]}},
                }
            },
        )
