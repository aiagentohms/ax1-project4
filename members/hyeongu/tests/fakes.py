"""가짜 Notion, Calendar, Slack, Drive.

`hyeongu.core.http.client`만 바꿔 끼우므로, 요청을 만들고 응답을 읽는 우리 코드는 그대로 돈다.
fail()로 원하는 요청에 오류나 timeout을 주입한다.
"""

import copy
import json
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import md5
from typing import Any
from urllib.parse import unquote

import httpx
from slack_limits import problem

TASK_DB, MEETING_DB = "task-db", "meeting-db"
CALENDAR_ID = "test@group.calendar.google.com"


class Killed(BaseException):
    """프로그램이 꺼진 것을 흉내 낸다. `except Exception`에 잡히지 않는다."""


@dataclass
class Fault:
    kind: str
    nth: int | None  # 몇 번째 요청인지. None이면 모두
    error: BaseException | httpx.Response
    processed: bool  # True면 요청은 처리됐고 응답만 잃었다
    also: Callable[[], object] | None


class FakeServices:
    def __init__(self) -> None:
        self.pages: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, list[dict[str, Any]]] = {}  # ts → blocks
        self.homes: dict[str, list[dict[str, Any]]] = {}  # 사용자 → 홈 탭의 blocks
        self.home_enabled = True
        self.file, self.file_name = b"", "회의.txt"  # 입력창에 올린 파일
        self.drive: dict[str, dict[str, Any]] = {}  # 파일 ID → 이름, 폴더, 내용
        self.speech: Any = None  # 전사 서버의 TestClient. 녹음을 올리는 시험에서만 넣는다
        self.sent = 0
        self.calls: list[str] = []  # 받은 요청 종류. `notion.create`, `slack.chat.update` 등
        self.faults: list[Fault] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def fail(
        self,
        kind: str,
        error: BaseException | httpx.Response,
        *,
        nth: int | None = 1,
        processed: bool = False,
        also: Callable[[], object] | None = None,
    ) -> None:
        """지금부터 온 kind 요청 중 nth번째에 오류를 낸다. also는 그 직전에 부른다."""
        if nth is not None:
            nth += self.count(kind)
        self.faults.append(Fault(kind, nth, error, processed, also))

    def count(self, kind: str) -> int:
        return Counter(self.calls)[kind]

    def writes(self) -> list[str]:
        """Notion과 Calendar에 온 쓰기 요청."""
        kinds = ("notion.create", "notion.edit", "notion.trash", "calendar.create")
        return [call for call in self.calls if call in (*kinds, "calendar.delete")]

    def live(self) -> dict[str, int]:
        """지우지 않고 남아 있는 회의 페이지, 업무 페이지, 일정의 수."""
        pages = [page["source"] for page in self.pages.values() if not page["in_trash"]]
        events = [event for event in self.events.values() if event["status"] != "cancelled"]

        return {
            "meetings": pages.count(MEETING_DB),
            "tasks": pages.count(TASK_DB),
            "events": len(events),
        }

    def task_pages(self) -> list[dict[str, Any]]:
        return [page for page in self.pages.values() if page["source"] == TASK_DB]

    # --- 요청 처리 ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        is_json = request.headers.get("Content-Type") == "application/json"
        body = json.loads(request.content) if is_json else {}
        kind, answer = self.route(request, body)
        self.calls.append(kind)
        fault = next((f for f in self.faults if self.matches(f, kind)), None)

        if fault is None:
            return answer()
        if fault.also:
            fault.also()
        if fault.processed:
            answer()
        if isinstance(fault.error, BaseException):
            raise fault.error

        return fault.error

    def matches(self, fault: Fault, kind: str) -> bool:
        return fault.kind == kind and fault.nth in (None, self.count(kind))

    def route(
        self, request: httpx.Request, body: dict[str, Any]
    ) -> tuple[str, Callable[[], httpx.Response]]:
        host, path, method = request.url.host, unquote(request.url.path), request.method

        match host:
            case "api.notion.com":
                return self.route_notion(method, path.removeprefix("/v1/").split("/"), body)
            case "www.googleapis.com" if "/drive/v3/files" in path:
                return self.route_drive(request, path, body)
            case "www.googleapis.com":
                target = path.split("/events", 1)[1].strip("/")
                return self.route_calendar(method, target, body, request.headers)
            case "slack.com":
                name = path.removeprefix("/api/")
                return f"slack.{name}", lambda: self.slack(name, body)
            case "files.slack.com":
                return "slack.download", lambda: httpx.Response(200, content=self.file)
            case "speech.test":
                return f"speech.{method}", lambda: self.to_speech(request)
            case "hooks.slack.com":
                return "slack.reply", lambda: httpx.Response(200)

        raise AssertionError(f"모르는 주소: {request.url}")

    def to_speech(self, request: httpx.Request) -> httpx.Response:
        """전사 서버의 실제 코드에 넘긴다."""
        answer = self.speech.request(
            request.method,
            request.url.raw_path.decode(),
            content=request.content,
            headers={"Authorization": request.headers["Authorization"]},
        )

        return httpx.Response(answer.status_code, content=answer.content)

    # --- Notion ---

    def route_notion(
        self, method: str, path: list[str], body: dict[str, Any]
    ) -> tuple[str, Callable[[], httpx.Response]]:
        match method, path:
            case "GET", ["databases", db_id]:
                source = {"data_sources": [{"id": db_id}]}
                return "notion.database", lambda: httpx.Response(200, json=source)
            case "POST", ["data_sources", source_id, "query"]:
                return "notion.query", lambda: self.query_pages(source_id, body["filter"])
            case "POST", ["pages"]:
                return "notion.create", lambda: self.create_page(body)
            case "GET", ["pages", page_id]:
                return "notion.get", lambda: self.edit_page(page_id, {})
            case "PATCH", ["pages", page_id]:
                kind = "notion.trash" if "in_trash" in body else "notion.edit"
                return kind, lambda: self.edit_page(page_id, body)
            case "GET", ["blocks", page_id, "children"]:
                return "notion.blocks", lambda: self.read_blocks(page_id)

        raise AssertionError(f"모르는 Notion 요청: {method} {path}")

    def create_page(self, body: dict[str, Any]) -> httpx.Response:
        page_id = str(uuid.uuid4())
        body = copy.deepcopy(body)
        blocks = body.get("children", [])

        for value in body["properties"].values():
            fill_plain_text(value)
        for block in blocks:
            fill_plain_text(block[block["type"]])
            block["has_children"] = False

        self.pages[page_id] = {
            "id": page_id,
            "url": f"https://www.notion.so/{page_id.replace('-', '')}",
            "in_trash": False,
            "properties": body["properties"],
            "source": body["parent"]["data_source_id"],
            "blocks": blocks,
        }

        return httpx.Response(200, json=self.pages[page_id])

    def edit_page(self, page_id: str, body: dict[str, Any]) -> httpx.Response:
        page = self.pages.get(page_id)

        if page is None:
            return httpx.Response(404, json={"message": "Could not find page"})

        body = copy.deepcopy(body)
        for value in body.get("properties", {}).values():
            fill_plain_text(value)

        page["properties"].update(body.get("properties", {}))
        page["in_trash"] = body.get("in_trash", page["in_trash"])

        return httpx.Response(200, json=page)

    def query_pages(self, source_id: str, condition: dict[str, Any]) -> httpx.Response:
        name, wanted = condition["property"], condition["rich_text"]["equals"]
        found = [
            page
            for page in self.pages.values()
            if page["source"] == source_id
            and not page["in_trash"]
            and plain_text(page["properties"][name]) == wanted
        ]

        return httpx.Response(200, json={"results": found})

    def read_blocks(self, page_id: str) -> httpx.Response:
        blocks = self.pages[page_id]["blocks"]

        return httpx.Response(200, json={"results": blocks, "has_more": False})

    # --- Calendar ---

    def route_calendar(
        self, method: str, event_id: str, body: dict[str, Any], headers: httpx.Headers
    ) -> tuple[str, Callable[[], httpx.Response]]:
        match method, event_id:
            case "GET", "":
                return "calendar.list", lambda: httpx.Response(200, json={"items": []})
            case "POST", "":
                return "calendar.create", lambda: self.create_event(body)
            case "GET", _:
                return "calendar.get", lambda: self.get_event(event_id)
            case "DELETE", _:
                return "calendar.delete", lambda: self.delete_event(event_id, headers)

        raise AssertionError(f"모르는 Calendar 요청: {method} {event_id}")

    def create_event(self, body: dict[str, Any]) -> httpx.Response:
        if body["id"] in self.events:
            return google_error(409, "The requested identifier already exists.")

        self.events[body["id"]] = {**body, "status": "confirmed", "etag": '"1"'}

        return httpx.Response(200, json=self.events[body["id"]])

    def get_event(self, event_id: str) -> httpx.Response:
        if event_id not in self.events:
            return google_error(404, "Not Found")

        return httpx.Response(200, json=self.events[event_id])

    def delete_event(self, event_id: str, headers: httpx.Headers) -> httpx.Response:
        event = self.events[event_id]

        if headers.get("If-Match") != event["etag"]:
            return google_error(412, "Precondition Failed")

        event.update(status="cancelled", etag='"2"')

        return httpx.Response(204)

    # --- Drive ---

    def route_drive(
        self, request: httpx.Request, path: str, body: dict[str, Any]
    ) -> tuple[str, Callable[[], httpx.Response]]:
        assert request.headers.get("Authorization") == "Bearer fake-drive" or request.method == "PUT"
        file_id = path.split("/drive/v3/files", 1)[1].strip("/")

        match request.method, file_id:
            case "GET", "generateIds":
                return "drive.ids", lambda: httpx.Response(200, json={"ids": [uuid.uuid4().hex]})
            case "GET", _:
                return "drive.get", lambda: self.get_drive(file_id)
            case "POST", "" if path.startswith("/upload"):
                return "drive.session", lambda: self.open_upload(body)
            case "POST", "":
                return "drive.folder", lambda: self.save_drive(body, None)
            case "PUT", "":
                started = json.loads(request.url.params["upload_id"])
                return "drive.upload", lambda: self.save_drive(started, request.content)

        raise AssertionError(f"모르는 Drive 요청: {request.method} {path}")

    def open_upload(self, body: dict[str, Any]) -> httpx.Response:
        if body["id"] in self.drive:
            return google_error(409, "A file already exists with the provided ID.")

        url = httpx.URL(
            "https://www.googleapis.com/upload/drive/v3/files",
            params={"upload_id": json.dumps(body)},
        )

        return httpx.Response(200, headers={"Location": str(url)})

    def save_drive(self, body: dict[str, Any], content: bytes | None) -> httpx.Response:
        if body["id"] in self.drive:
            return google_error(409, "A file already exists with the provided ID.")
        for parent in body.get("parents", []):
            assert parent in self.drive

        self.drive[body["id"]] = {**body, "content": content, "trashed": False}

        return httpx.Response(200, json={"id": body["id"]})

    def get_drive(self, file_id: str) -> httpx.Response:
        if file_id not in self.drive:
            return google_error(404, "File not found")

        file = self.drive[file_id]
        answer = {"id": file_id, "trashed": file["trashed"]}
        if file["content"] is not None:
            answer["md5Checksum"] = md5(file["content"]).hexdigest()

        return httpx.Response(200, json=answer)

    def drive_paths(self) -> dict[str, bytes | None]:
        """지우지 않은 것의 전체 경로와 내용. 경로가 겹치면 실패한다."""
        found: dict[str, bytes | None] = {}

        for file in self.drive.values():
            names, parents = [file["name"]], file.get("parents")
            while parents:
                folder = self.drive[parents[0]]
                names.insert(0, folder["name"])
                parents = folder.get("parents")
            path = "/".join(names)
            if not file["trashed"]:
                assert path not in found, f"중복: {path}"
                found[path] = file["content"]

        return found

    # --- Slack ---

    def slack(self, method: str, body: dict[str, Any]) -> httpx.Response:
        if reason := problem(body.get("blocks", [])):
            raise AssertionError(f"Slack이 거절할 메시지: {reason}")

        match method:
            case "chat.postMessage":
                self.sent += 1  # 지운 메시지의 번호를 다시 쓰지 않는다
                ts = f"1700000000.{self.sent:06}"
                self.messages[ts] = body["blocks"]
                # 사용자 ID로 보내면 DM 채널 ID를 돌려준다
                channel = body["channel"].replace("U", "D", 1)
                answer = {"channel": channel, "ts": ts}
            case "chat.update":
                self.messages[body["ts"]] = body["blocks"]
                answer = {}
            case "chat.delete":
                del self.messages[body["ts"]]
                answer = {}
            case "chat.getPermalink":
                answer = {"permalink": "https://test.slack.com/archives/D/p1"}
            case "views.publish" if not self.home_enabled:
                return httpx.Response(200, json={"ok": False, "error": "not_enabled"})
            case "views.publish":
                blocks = body["view"]["blocks"]
                ids = [block["block_id"] for block in blocks if "block_id" in block]
                assert len(blocks) <= 100 and len(ids) == len(set(ids))
                self.homes[body["user_id"]] = blocks
                answer = {}
            case "files.info":
                url = "https://files.slack.com/files-pri/T-F/download/script.txt"
                answer = {"file": {"name": self.file_name, "size": len(self.file), "url_private_download": url}}
            case _:
                raise AssertionError(f"모르는 Slack 요청: {method}")

        return httpx.Response(200, json={"ok": True, **answer})


def fill_plain_text(value: dict[str, Any]) -> None:
    """보낼 때는 text만 있고, 읽을 때는 Notion이 plain_text를 채워 준다."""
    for part in value.get("title") or value.get("rich_text") or []:
        part["plain_text"] = part["text"]["content"]


def plain_text(value: dict[str, Any]) -> str:
    return "".join(part["plain_text"] for part in value["rich_text"])


def google_error(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": status, "message": message}})
