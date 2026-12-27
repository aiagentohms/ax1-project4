"""승인한 전용 Notion 데이터 소스에만 항목을 보관합니다."""
from __future__ import annotations

from typing import Any

import httpx

from .service_config import ServiceFailure, notion_id

# 다중 데이터 소스를 지원하는 안정 버전에 고정합니다.
# https://developers.notion.com/guides/get-started/upgrade-guide-2025-09-03
VERSION = "2025-09-03"
PROPERTY_TYPES = {"항목명": "title", "구분": "select", "담당자": "rich_text", "Slack ID": "rich_text",
                  "기한": "date", "상태": "select", "근거": "rich_text", "회의 ID": "rich_text", "항목 ID": "rich_text"}


def rich(text: str | None) -> list[dict[str, Any]]:
    return [{"type": "text", "text": {"content": text}}] if text else []


def schema() -> dict[str, Any]:
    properties = {name: {kind: {}} for name, kind in PROPERTY_TYPES.items()}
    properties["구분"] = {"select": {"options": [{"name": name} for name in ("할 일", "결정", "미결")]}}
    properties["상태"] = {"select": {"options": [{"name": name} for name in ("등록됨", "검토 중", "완료", "취소")]}}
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
                response = client.request(method, "https://api.notion.com/v1/" + path,
                    headers={"Authorization": "Bearer " + self.token, "Notion-Version": VERSION}, **kwargs)
            if response.status_code not in {200, 201}:
                raise ServiceFailure(response.status_code == 429 or response.status_code >= 500,
                                     mutating and response.status_code >= 500)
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
        if any(properties.get(name, {}).get("type") != kind for name, kind in PROPERTY_TYPES.items()):
            raise ValueError("Notion 데이터 소스의 필드 이름·자료형이 승인한 구성과 다릅니다.")

    def find(self, key: str) -> dict[str, Any] | None:
        result = self.request("POST", f"data_sources/{self.source}/query", json={
            "filter": {"property": "항목 ID", "rich_text": {"equals": key}}, "page_size": 2})
        rows = result.get("results", [])
        if len(rows) > 1 or result.get("has_more"):
            raise ServiceFailure(manual=True)
        return rows[0] if rows else None

    def ensure(self, item: dict[str, Any], may_create: bool) -> str:
        existing = self.find(item["key"])
        if existing:
            properties = existing.get("properties", {})
            def content(name: str, kind: str = "rich_text") -> str:
                return "".join(t.get("plain_text", t.get("text", {}).get("content", ""))
                               for t in properties.get(name, {}).get(kind, []))
            if (existing.get("parent", {}).get("data_source_id") != self.source
                    or content("항목 ID") != item["key"] or content("항목명", "title") != item["text"]
                    or content("Slack ID") != (item.get("owner") or "")):
                raise ServiceFailure(manual=True)
            return notion_id(existing["id"])
        if not may_create:
            # 응답 유실 뒤 조회에 아직 나타나지 않는다고 다시 생성하면 중복될 수 있습니다.
            raise ServiceFailure(retryable=True, uncertain=True)
        properties = {
            "항목명": {"title": rich(item["text"])}, "구분": {"select": {"name": item["kind_label"]}},
            "담당자": {"rich_text": rich(item.get("owner_name"))}, "Slack ID": {"rich_text": rich(item.get("owner"))},
            "기한": {"date": {"start": item["due"]} if item.get("due") else None},
            "상태": {"select": {"name": "등록됨"}}, "근거": {"rich_text": rich(item["evidence"])},
            "회의 ID": {"rich_text": rich(item["intake"])}, "항목 ID": {"rich_text": rich(item["key"])},
        }
        result = self.request("POST", "pages", json={"parent": {"type": "data_source_id", "data_source_id": self.source},
                                                       "properties": properties})
        try:
            return notion_id(result["id"])
        except (KeyError, ValueError):
            raise ServiceFailure(manual=True) from None

    def remove(self, identity: str, key: str) -> None:
        # https://developers.notion.com/reference/patch-page
        page = self.request("GET", "pages/" + notion_id(identity))
        actual = "".join(t.get("plain_text", t.get("text", {}).get("content", ""))
                         for t in page.get("properties", {}).get("항목 ID", {}).get("rich_text", []))
        if page.get("parent", {}).get("data_source_id") != self.source or actual != key:
            raise ServiceFailure(manual=True)
        if not page.get("archived") and not page.get("in_trash"):
            self.request("PATCH", "pages/" + notion_id(identity), json={"in_trash": True})

    def apply_task(self, task: dict[str, Any], previous: dict[str, Any]) -> None:
        # https://developers.notion.com/reference/patch-page
        statuses = {"REGISTERED": "등록됨", "ACKNOWLEDGED": "등록됨", "UNDER_REVIEW": "검토 중",
                    "COMPLETED": "완료", "CANCELLED": "취소"}
        page = self.request("GET", "pages/" + notion_id(task["notion_id"]))
        properties = page.get("properties", {})
        def content(name: str, kind: str = "rich_text") -> str:
            return "".join(t.get("plain_text", t.get("text", {}).get("content", ""))
                           for t in properties.get(name, {}).get(kind, []))
        current = (content("항목명", "title"), content("Slack ID"),
                   (properties.get("기한", {}).get("date") or {}).get("start"),
                   (properties.get("상태", {}).get("select") or {}).get("name"))
        def expected(value: dict[str, Any]) -> tuple[Any, ...]:
            return (value["item"]["text"], value["item"]["owner"], value["item"].get("due"), statuses[value["state"]])
        if (page.get("in_trash") or page.get("parent", {}).get("data_source_id") != self.source
                or content("항목 ID") != task["id"] or current not in {expected(task), expected(previous)}):
            raise ServiceFailure(manual=True)
        if current == expected(task):
            return
        item = task["item"]
        self.request("PATCH", "pages/" + notion_id(task["notion_id"]), json={"properties": {
            "항목명": {"title": rich(item["text"])}, "담당자": {"rich_text": rich(item.get("owner_name"))},
            "Slack ID": {"rich_text": rich(item["owner"])},
            "기한": {"date": {"start": item["due"]} if item.get("due") else None},
            "상태": {"select": {"name": statuses[task["state"]]}}}})
