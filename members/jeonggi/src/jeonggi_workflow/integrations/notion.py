"""지정된 Notion 데이터 소스 한 곳에만 접근하는 REST 어댑터."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from http.client import HTTPSConnection, HTTPException
import json
import re
from time import monotonic, sleep
from typing import Any
import unicodedata
from urllib.parse import urlsplit
from uuid import UUID

# https://developers.notion.com/reference/versioning
_API_VERSION = "2026-03-11"
_API_HOST = "api.notion.com"
_MAX_RESPONSE = 2 * 1024 * 1024
_KEY = "Automation Key"
_ID = re.compile(r"(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.IGNORECASE | re.ASCII)
_DEFINITIVE_REJECTIONS = {400, 401, 403, 404, 405, 406, 413, 415, 422, 429}
JsonObject = dict[str, Any]


class NotionError(RuntimeError):
    def __init__(self, code: str, *, uncertain: bool = False) -> None:
        super().__init__(code)
        self.code, self.uncertain = code, uncertain


def notion_id(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise NotionError("notion_invalid_id")
    return str(UUID(value))


@dataclass(frozen=True, slots=True)
class NotionRecord:
    key: str
    title: str
    paragraphs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VerifiedPage:
    page_id: str
    edited_at: str
    page_url: str | None


def _text(content: str) -> list[JsonObject]:
    return [{"type": "text", "text": {"content": content}}]


def _plain(rich_text: object) -> str:
    if not isinstance(rich_text, list) or not rich_text or len(rich_text) > 100:
        raise NotionError("notion_invalid_readback")
    values: list[str] = []
    for item in rich_text:
        if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), dict):
            raise NotionError("notion_invalid_readback")
        value = item["text"].get("content")
        if not isinstance(value, str) or item["text"].get("link") is not None:
            raise NotionError("notion_invalid_readback")
        values.append(value)
    return "".join(values)


def _page_url(value: object) -> str | None:
    # 공급자가 돌려준 비공개 페이지 URL만 탐색 링크로 표시한다.
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,2048}", value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.netloc not in {"app.notion.com", "www.notion.so", "notion.so"}
            or not parts.path or parts.query or parts.fragment):
        return None
    return value


class NotionClient:
    def __init__(self, api_token: str, data_source_id: str) -> None:
        # 비밀값은 HTTP 헤더로만 사용한다. 오류와 객체 표현에 포함하지 않는다.
        if not re.fullmatch(r"[!-~]{1,512}", api_token):
            raise NotionError("notion_token_invalid")
        self._api_token = api_token
        self._data_source_id = notion_id(data_source_id)
        self._last_request: float | None = None

    @property
    def data_source_id(self) -> str:
        return self._data_source_id

    def _request(self, method: str, path: str, payload: JsonObject | None = None) -> JsonObject:
        writes = (method == "POST" and path == "/pages") or method == "PATCH"
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if payload is not None else None
        if body is not None and len(body) > 400_000:
            raise NotionError("notion_payload_too_large")
        # https://developers.notion.com/reference/request-limits
        if self._last_request is not None:
            delay = 0.35 - (monotonic() - self._last_request)
            if delay > 0:
                sleep(delay)
        self._last_request = monotonic()
        conn = HTTPSConnection(_API_HOST, timeout=8)
        try:
            # 목적지는 고정이며 이 클라이언트는 리다이렉트나 자동 재시도를 하지 않는다.
            conn.request(method, f"/v1{path}", body, {"Authorization": f"Bearer {self._api_token}",
                         "Notion-Version": _API_VERSION, "Content-Type": "application/json", "Accept": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise NotionError(f"notion_http_{response.status}",
                                  uncertain=writes and response.status not in _DEFINITIVE_REJECTIONS)
            raw = response.read(_MAX_RESPONSE + 1)
        except (OSError, HTTPException):
            raise NotionError("notion_network", uncertain=writes) from None
        finally:
            conn.close()
        try:
            result = json.loads(raw) if len(raw) <= _MAX_RESPONSE else None
        except (ValueError, RecursionError):
            result = None
        if not isinstance(result, dict):
            raise NotionError("notion_invalid_response", uncertain=writes)
        return result

    def check(self) -> str:
        """읽기 전용: 설정한 데이터 소스와 필수 속성의 유형만 확인한다."""
        # https://developers.notion.com/reference/retrieve-a-data-source
        source = self._request("GET", f"/data_sources/{self.data_source_id}")
        if source.get("object") != "data_source" or notion_id(source.get("id")) != self.data_source_id:
            raise NotionError("notion_target_mismatch")
        fields = source.get("properties")
        if not isinstance(fields, dict):
            raise NotionError("notion_schema_required")
        titles = [name for name, info in fields.items() if isinstance(info, dict) and info.get("type") == "title"]
        key = fields.get(_KEY)
        if len(titles) != 1 or not isinstance(key, dict) or key.get("type") != "rich_text":
            raise NotionError("notion_schema_required")
        return titles[0]

    def find(self, key: str) -> tuple[str, ...]:
        # https://developers.notion.com/reference/query-a-data-source
        if not re.fullmatch(r"jp1:[0-9a-f]{32}:[0-9]{1,3}", key):
            raise NotionError("notion_invalid_effect_key")
        result = self._request("POST", f"/data_sources/{self.data_source_id}/query", {
            "filter": {"property": _KEY, "rich_text": {"equals": key}}, "page_size": 2,
        })
        status = result.get("request_status")
        if isinstance(status, dict) and status.get("type") == "incomplete":
            raise NotionError("notion_lookup_incomplete")
        rows = result.get("results")
        if (result.get("object") != "list" or result.get("has_more") is not False
                or not isinstance(rows, list) or len(rows) > 2):
            raise NotionError("notion_lookup_incomplete")
        if not all(isinstance(row, dict) and row.get("object") == "page" for row in rows):
            raise NotionError("notion_invalid_response")
        return tuple(notion_id(row.get("id")) for row in rows)

    def create(self, record: NotionRecord, title_field: str) -> str:
        # https://developers.notion.com/reference/post-page
        result = self._request("POST", "/pages", {
            "parent": {"type": "data_source_id", "data_source_id": self.data_source_id},
            "properties": {title_field: {"type": "title", "title": _text(record.title)},
                           _KEY: {"type": "rich_text", "rich_text": _text(record.key)}},
            "children": [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": _text(text)}}
                         for text in record.paragraphs],
        })
        try:
            if result.get("object") != "page":
                raise NotionError("notion_invalid_response")
            return notion_id(result.get("id"))
        except NotionError:
            raise NotionError("notion_create_response_unverified", uncertain=True) from None

    def _target(self, page_id: str, key: str) -> JsonObject:
        # https://developers.notion.com/reference/retrieve-a-page
        page_id = notion_id(page_id)
        page = self._request("GET", f"/pages/{page_id}")
        parent, fields = page.get("parent"), page.get("properties")
        if (page.get("object") != "page" or notion_id(page.get("id")) != page_id
                or not isinstance(parent, dict) or parent.get("type") != "data_source_id"
                or notion_id(parent.get("data_source_id")) != self.data_source_id or not isinstance(fields, dict)):
            raise NotionError("notion_target_mismatch")
        field = fields.get(_KEY)
        if not isinstance(field, dict) or _plain(field.get("rich_text")) != key:
            raise NotionError("notion_readback_mismatch")
        return page

    def _retrieve(self, page_id: str, record: NotionRecord, title_field: str) -> JsonObject:
        page = self._target(page_id, record.key)
        field = page["properties"].get(title_field)
        if not isinstance(field, dict) or _plain(field.get("title")) != record.title:
            raise NotionError("notion_readback_mismatch")
        return page

    def _children(self, page_id: str) -> list[JsonObject]:
        # https://developers.notion.com/reference/get-block-children
        children = self._request("GET", f"/blocks/{page_id}/children?page_size=100")
        blocks = children.get("results")
        if (children.get("object") != "list" or children.get("has_more") is not False
                or not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks)):
            raise NotionError("notion_readback_mismatch")
        return blocks

    def _verify_blocks(self, page_id: str, record: NotionRecord) -> None:
        blocks = self._children(page_id)
        if len(blocks) != len(record.paragraphs):
            raise NotionError("notion_readback_mismatch")
        for block, text in zip(blocks, record.paragraphs):
            if (not isinstance(block, dict) or block.get("type") != "paragraph" or block.get("has_children")
                    or not isinstance(block.get("paragraph"), dict) or _plain(block["paragraph"].get("rich_text")) != text):
                raise NotionError("notion_readback_mismatch")

    def assignment_url(self, page_id: str, key: str) -> str:
        if not isinstance(key, str) or not re.fullmatch(r"jp1:[0-9a-f]{32}:[1-9][0-9]{0,2}", key):
            raise NotionError("notion_invalid_effect_key")
        page_id = notion_id(page_id)
        page = self._target(page_id, key)
        url = _page_url(page.get("url"))
        if (page.get("in_trash") is not False or page.get("archived") or page.get("public_url") is not None
                or not url or not re.fullmatch(r"/[a-zA-Z0-9._%~/-]*", urlsplit(url).path)
                or not url.lower().replace("-", "").endswith(UUID(page_id).hex)):
            raise NotionError("notion_readback_mismatch")
        return url

    def _assignment(self, page_id: str, key: str) -> dict[str, str]:
        self.assignment_url(page_id, key)
        blocks = self._children(page_id)
        if len(blocks) not in (3, 4):
            raise NotionError("notion_readback_mismatch")
        lines: list[str] = []
        for block in blocks:
            paragraph = block.get("paragraph")
            parent = block.get("parent")
            if parent is not None and (not isinstance(parent, dict) or parent.get("type") != "page_id"
                                       or notion_id(parent.get("page_id")) != page_id):
                raise NotionError("notion_target_mismatch")
            if (block.get("type") != "paragraph" or block.get("has_children") or block.get("in_trash")
                    or block.get("archived") or not isinstance(paragraph, dict)):
                raise NotionError("notion_readback_mismatch")
            lines.append(_plain(paragraph.get("rich_text")))
        fields = lines[:-2]
        if (lines[-2] != f"회의 실행: {key.split(':')[1]}" or not lines[-1].startswith("근거 발화: ")
                or (len(fields) == 2 and "\n" in fields[0])):
            raise NotionError("notion_readback_mismatch")
        if not re.fullmatch(r"담당: [^\r\n]+(?:\n기한: (?:[0-9]{4}-[0-9]{2}-[0-9]{2}|미정))?", "\n".join(fields)):
            raise NotionError("notion_readback_mismatch")
        ids = [notion_id(block.get("id")) for block in blocks[:len(fields)]]
        if len(set(ids)) != len(fields):
            raise NotionError("notion_readback_mismatch")
        return dict(zip(ids, fields))

    def _edit_paragraph(self, block_id: str, line: str) -> None:
        # https://developers.notion.com/reference/update-a-block
        self._request("PATCH", f"/blocks/{block_id}", {"paragraph": {"rich_text": _text(line)}})

    def change_assignment(self, page_id: str, key: str, owner: str, due: str | None) -> Callable[[], None]:
        """승인된 업무의 기존 단락만 수정하고 재조회로 확인 가능한 복구 함수를 반환한다."""
        if (not isinstance(owner, str) or not owner.strip() or owner != " ".join(owner.split())
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in owner)
                or len(owner.encode("utf-16-le")) > 3600):
            raise NotionError("notion_invalid_assignment")
        try:
            if due is not None and date.fromisoformat(due).isoformat() != due:
                raise ValueError
        except (TypeError, ValueError):
            raise NotionError("notion_invalid_assignment") from None
        page_id = notion_id(page_id)
        before = self._assignment(page_id, key)
        # 기한 단락이 없으면 담당 단락의 둘째 줄을 사용해 블록 추가·삭제 없이 되돌린다.
        lines = [f"담당: {owner}"]
        if len(before) == 2:
            lines.append(f"기한: {due or '미정'}")
        elif due:
            lines[0] += f"\n기한: {due}"
        expected = before.copy()
        attempted: list[str] = []

        def restore(*, partial: bool) -> None:
            try:
                current = self._assignment(page_id, key)
                if not partial and current != before and current != expected:
                    raise NotionError("notion_compensation_changed")
                for bid in reversed(attempted):
                    if current.get(bid) == before[bid]:
                        continue
                    if current.get(bid) != expected[bid]:
                        continue  # 사람이 바꾼 값은 덮어쓰지 않는다.
                    try:
                        self._edit_paragraph(bid, before[bid])
                    except NotionError:
                        pass  # 응답 유실 여부는 재조회로 판별한다.
                    current = self._assignment(page_id, key)
                if current != before:
                    raise NotionError("notion_compensation_changed")
            except NotionError:
                raise NotionError("notion_compensation_unverified", uncertain=True) from None

        try:
            for bid, line in zip(before, lines, strict=True):
                if line == before[bid]:
                    continue
                expected[bid] = line
                try:
                    self._edit_paragraph(bid, line)
                except NotionError as error:
                    if error.uncertain:
                        attempted.append(bid)
                    raise
                attempted.append(bid)
                if self._assignment(page_id, key) != expected:
                    raise NotionError("notion_readback_mismatch")
        except NotionError as error:
            if attempted:
                restore(partial=True)
            raise NotionError(error.code) from None
        return lambda: restore(partial=False)

    def verify(self, page_id: str, record: NotionRecord, title_field: str) -> VerifiedPage:
        page_id = notion_id(page_id)
        page = self._retrieve(page_id, record, title_field)
        edited_at = page.get("last_edited_time")
        if (page.get("in_trash") is not False or page.get("public_url") is not None
                or not isinstance(edited_at, str) or not edited_at or len(edited_at) > 64):
            raise NotionError("notion_readback_mismatch")
        self._verify_blocks(page_id, record)
        return VerifiedPage(page_id, edited_at, _page_url(page.get("url")))

    def compensate(self, verified: VerifiedPage, record: NotionRecord, title_field: str) -> None:
        # https://developers.notion.com/reference/trash-page
        page_id = notion_id(verified.page_id)
        page = self._retrieve(page_id, record, title_field)
        if page.get("in_trash") is True:
            return
        if (page.get("in_trash") is not False or page.get("last_edited_time") != verified.edited_at
                or page.get("public_url") is not None):
            raise NotionError("notion_compensation_changed")
        self._verify_blocks(page_id, record)
        # Notion의 조건부 PATCH 보장은 없다. 전용 테스트 DB에서만 이 복구를 허용한다.
        try:
            self._request("PATCH", f"/pages/{page_id}", {"in_trash": True})
        except NotionError:
            # 응답 실패가 미반영을 뜻하지 않는다. 다시 쓰지 않고 대상만 재조회한다.
            pass
        if self._retrieve(page_id, record, title_field).get("in_trash") is not True:
            raise NotionError("notion_compensation_unverified")
