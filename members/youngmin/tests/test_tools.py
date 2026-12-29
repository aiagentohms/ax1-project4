"""실제 도구 시험: 가짜 Notion · Google · Slack 서버에 요청을 보내, 무엇이 나가고 실패를 어떻게 가르는지 본다. (네트워크 없음)"""
#: 도구의 코드는 모두 진짜가 돈다. 가짜는 서버뿐이다: httpx 의 MockTransport 가 요청을 받아 FakeNet 에 넘긴다.
#: 가짜 서버는 문서에서 읽은 대로 흉내 낸 것이라, 실제 서버가 정말 그런지는 docs/ACCOUNTS.md 의 확인 표로 본다.
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from meeting_note_agent import google_login
from meeting_note_agent.approval import ApprovalService
from meeting_note_agent.gcal import COMMON, SCOPES, CalendarTool, GoogleAuth
from meeting_note_agent.gdrive import FOLDER, DriveArchive
from meeting_note_agent.notion import MINUTES, TASKS, NotionTool
from meeting_note_agent.registration import Refused, Step, Unclear, build_plan, outcome
from meeting_note_agent.slack_notice import SlackNotice, notice_client
from meeting_note_agent.store import Store
from meeting_note_agent.transcript import load_eval_meeting
from meeting_note_agent.web import Api, HttpRefused

from test_graph import fake_fail, fake_ok


class FakeNet:
    """Notion 과 Google 서버. pages · calendars · events · files 가 실제로 만들어진 것이다."""

    def __init__(self):
        self.pages, self.calendars, self.events, self.files, self.calls = {}, {}, {}, {}, []
        self.trouble, self.short = {}, None
        self.scope = " ".join(SCOPES)
        self.schemas = {"SRC-M": dict(MINUTES), "SRC-T": dict(TASKS)}

    def __call__(self, request):
        url = urlsplit(str(request.url))
        body = json.loads(request.content) if request.headers.get("content-type") == "application/json" else {}
        name = f"{request.method} {re.sub(r'(calendars|events|sources|pages)/[^/]+', r'\1/*', url.path)}"
        self.calls.append((name, body, parse_qs(url.query)))
        #: trouble[이름] 에 적어 둔 일이 차례로 일어난다. 숫자는 그 상태 코드로 답하고, 글자는 lost(됐는데 답이 없음) · dropped(안 됐고 답도 없음) · crash(된 직후 봇이 꺼짐).
        what = self.trouble[name].pop(0) if self.trouble.get(name) else None
        if isinstance(what, int):
            return httpx.Response(what, json={"message": "까닭"}, headers={"Retry-After": "7"})
        if what == "dropped":
            raise httpx.ReadTimeout("x")
        answer = self.answer(request, url.path, body)
        if what == "lost":
            raise httpx.ReadTimeout("x")
        if what == "crash":
            raise KeyboardInterrupt
        return answer

    def answer(self, request, path, body):
        ok = lambda data: httpx.Response(200, json=data)
        parts = [unquote(p) for p in path.split("/")]
        if path == "/token":
            return ok({"access_token": "fake", "expires_in": 3600, "scope": self.scope})
        if request.url.host == "api.notion.com":
            assert request.headers["Notion-Version"] == "2026-12-01"
            if path == "/v1/pages":
                page = f"page-{len(self.pages)}"
                self.pages[page] = body
                return ok({"id": page, "url": f"https://notion.example/{page}"})
            if path.endswith("/query"):
                key = body["filter"]["rich_text"]["equals"]
                assert body["filter"]["property"] == "항목 키"
                return ok({"results": [{"id": i} for i, p in self.pages.items() if p["parent"]["data_source_id"] == parts[3] and prop(p, "항목 키") == key and not p.get("in_trash")]})
            if path.startswith("/v1/pages/"):
                page = self.pages[parts[3]]
                if request.method == "PATCH":
                    #: 실은 속성만 바뀌고 싣지 않은 속성은 그대로 남는다.
                    page |= {**body, "properties": {**page["properties"], **body.get("properties", {})}}
                key = {"항목 키": {"type": "rich_text", "rich_text": [{"plain_text": prop(page, "항목 키")}]}}
                return ok({"id": parts[3], "url": f"https://notion.example/{parts[3]}", "in_trash": page.get("in_trash", False), "properties": key})
            extra = {"회의": {"type": "relation", "relation": {"data_source_id": "src-m"}}} if "회의" in self.schemas[parts[3]] else {}
            return ok({"properties": {n: {"type": t} for n, t in self.schemas[parts[3]].items()} | extra})
        if path.startswith(("/drive/v3/", "/upload/drive/v3/")):
            if request.method == "PUT" or request.url.params.get("uploadType") == "resumable":
                return self.piece(request, body)
            return ok(self.drive(request, body))
        if path.endswith("/calendarList"):
            return ok({"items": [{"id": i, **c} for i, c in self.calendars.items()]})
        if path.endswith("/calendars"):
            calendar = f"c{len(self.calendars)}@group"
            self.calendars[calendar] = body
            return ok({"id": calendar})
        calendar = parts[4]
        if calendar not in self.calendars:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if len(parts) == 5:
            del self.calendars[calendar]
            return httpx.Response(204)
        if request.method == "GET" and len(parts) == 6:
            #: 구글은 일정이 있어도 첫 쪽을 비워 보낼 수 있다. 언제나 그렇게 답해 둔다.
            if "pageToken" not in request.url.params:
                return ok({"items": [], "nextPageToken": "둘째"})
            return ok({"items": [e for (c, _), e in self.events.items() if c == calendar and e.get("status") != "cancelled"]})
        if request.method == "DELETE":
            #: 지운 일정은 사라지지 않고 cancelled 로 남는다.
            event = self.events.get((calendar, parts[6]))
            if not event or event.get("status") == "cancelled":
                return httpx.Response(410 if event else 404, json={})
            event["status"] = "cancelled"
            return httpx.Response(204)
        if request.method == "POST":
            if (calendar, body["id"]) in self.events:
                return httpx.Response(409, json={"error": {"message": "duplicate"}})
            assert re.fullmatch(r"[a-v0-9]{5,1024}", body["id"]) and request.url.params["sendUpdates"] == "none" and "attendees" not in body
            self.events[calendar, body["id"]] = body
            return ok({"id": body["id"]})
        event = self.events.get((calendar, parts[6]))
        return ok({"status": "confirmed", **event}) if event else httpx.Response(404, json={})

    def drive(self, request, body):
        """files 는 {ID: 정보 + 내용}. trashed 를 달면 사람이 휴지통에 넣은 것이다."""
        if request.method == "GET":
            asked = request.url.params.get("q", "")
            mark = re.fullmatch(r"appProperties has \{ key='meetingNotes' and value='(\w+)' \} and trashed = false", asked)
            place = re.fullmatch(r"'(\w+)' in parents and name = '((?:[^'\\]|\\.)*)' and mimeType = 'application/vnd\.google-apps\.folder' and trashed = false", asked)
            name = place and re.sub(r"\\(.)", r"\1", place[2])
            fits = lambda f: mark and f["appProperties"]["meetingNotes"] == mark[1] or place and f.get("parents") == [place[1]] and f["name"] == name
            return {"files": [{"id": i, "name": f["name"]} for i, f in self.files.items() if fits(f) and not f.get("trashed")]}
        if request.url.params.get("uploadType") == "multipart":
            #: 손으로 만든 본문이 표준 해석기로도 두 조각(정보, 내용)으로 읽히는지 함께 본다.
            about, media = message_from_bytes(b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content).get_payload()
            assert request.content.endswith(b"--")
            assert (about.get_content_type(), media.get_content_type()) == ("application/json", "text/plain")
            body = {**json.loads(about.get_payload(decode=True)), "content": media.get_payload(decode=True).decode()}
        self.files[f"f{len(self.files)}"] = body
        return {"id": f"f{len(self.files) - 1}", "name": body["name"]}

    def piece(self, request, body):
        """나눠 올리기. session 은 (정보, 받은 바이트). short 를 주면 한 번은 그만큼만 받는다."""
        if request.method == "POST":
            self.session, self.total = [body, b""], None
            return httpx.Response(200, headers={"Location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=x"})
        about, got = self.session
        span, total = request.headers["content-range"].removeprefix("bytes ").split("/")
        #: 전체 크기는 토막마다, 물어볼 때마다 같아야 한다.
        assert self.total in (None, total)
        self.total = total
        if span != "*":
            first, last = map(int, span.split("-"))
            assert first == len(got) and last - first + 1 == len(request.content)
            assert last + 1 == int(total) or len(request.content) % (256 * 1024) == 0
            got += request.content[:self.short]
            self.short = None
            self.session[1] = got
        if len(got) < int(total):
            return httpx.Response(308, headers={"Range": f"bytes=0-{len(got) - 1}"} if got else {})
        self.files[f"f{len(self.files)}"] = {**about, "content": got}
        return httpx.Response(200, json={"id": f"f{len(self.files) - 1}"})

    def count(self, name):
        return sum(called == name for called, _, _ in self.calls)


def prop(page, name):
    value = page["properties"].get(name)
    kind = value and next(iter(value))
    return value and ("".join(t["text"]["content"] for t in value[kind]) if kind in ("title", "rich_text") else value[kind])


class FakeDM:
    """알림만 받는 Slack. error 를 주면 그 오류로 답한다."""

    def __init__(self):
        self.sent, self.redrawn, self.error, self.status = [], [], None, 200
        self.canvas, self.canvas_calls, self.canvas_error = None, [], None

    def auth_test(self):
        return {"ok": True}

    def chat_postMessage(self, **args):
        return self._answer(self.sent, args)

    def chat_update(self, **args):
        return self._answer(self.redrawn, args)

    def canvases_create(self, **args):
        return self._canvas("create", args)

    def canvases_edit(self, **args):
        return self._canvas("edit", args)

    def canvases_access_set(self, **args):
        return self._canvas("lock", args)

    def _canvas(self, action, args):
        """무료 워크스페이스의 캔버스: 채널마다 하나, 잠그기는 안 된다. canvas 가 지금 보이는 글이다."""
        self.canvas_calls.append((action, args))
        error = self.canvas_error or {
            "create": "free_team_canvas_tab_already_exists" if self.canvas is not None else None,
            "edit": "canvas_not_found" if self.canvas is None else None, "lock": "canvas_not_found",
        }[action]
        if error:
            raise SlackApiError("x", SlackResponse(client=None, http_verb="POST", api_url="", req_args={}, data={"ok": False, "error": error}, headers={}, status_code=200))
        if action == "edit":
            [change] = args["changes"]
            assert set(change) == {"operation", "document_content"} and change["operation"] == "replace"
            args = change
        assert args["document_content"]["type"] == "markdown"
        self.canvas = args["document_content"]["markdown"]
        return {"ok": True, "canvas_id": "F_BOARD"}

    def _answer(self, calls, args):
        calls.append(args)
        if isinstance(self.error, Exception):
            raise self.error
        if self.error:
            raise SlackApiError("x", SlackResponse(client=None, http_verb="POST", api_url="", req_args={}, data={"ok": False, "error": self.error}, headers={}, status_code=self.status))
        return {"channel": "D1", "ts": args.get("ts", f"{len(self.sent)}.0")}


class World:
    """진짜 도구 셋을 가짜 서버에 이어 놓고, 승인까지 받아 등록을 돌린다."""

    def __init__(self, tmp_path):
        self.path, self.net, self.dm, self.slept = tmp_path / "runs.db", FakeNet(), FakeDM(), []
        self.llm = fake_ok
        self.start()

    def start(self):
        """봇을 켠다. 다시 부르면 껐다 켠 것이다."""
        web = {"client": httpx.Client(transport=httpx.MockTransport(self.net)), "sleep": self.slept.append}
        self.store = Store(self.path)
        self.notion = NotionTool("fake", "SRC-M", "SRC-T", **web)
        self.calendar = CalendarTool(GoogleAuth("id", "secret", "refresh", **web), self.store, self.notion.page_url, **web)
        self.tools = {"notion": self.notion, "calendar": self.calendar, "slack": SlackNotice(self.dm, self.notion.page_url)}
        self.drive = DriveArchive(GoogleAuth("id", "secret", "refresh", **web), **web)
        self.service = ApprovalService(self.tools, self.path, llm_extract=self.llm, archive=self.drive.save)

    def register(self, key="P1", contacts=None):
        meeting, utterances = load_eval_meeting("P1")
        material = {"meeting": meeting, "utterances": utterances, "absent_recipients": [], "contacts": contacts or {}}
        run_id = self.store.create_run(key, "U0BOSS", material)
        self.service.proceed(run_id)
        self.service.decide(run_id, "U0BOSS", "approve", self.store.get_run(run_id)["draft_version"])
        return self.store.get_run(run_id)

    def left(self):
        """밖에 살아 있는 것: 휴지통에 없는 줄, 지우지 않은 일정, 캘린더."""
        pages = [i for i, p in self.net.pages.items() if not p.get("in_trash")]
        return pages, [e for e in self.net.events.values() if e.get("status") != "cancelled"], list(self.net.calendars)

    def intake(self, key="m_1", content="가나: 첫 줄\r\n--다라: \"둘째\" 줄 🙂\n"):
        """Slack 으로 올린 회의를 [접수] 까지 하고 초안을 기다린다."""
        meeting, utterances = load_eval_meeting("P1")
        material = {"meeting": meeting, "utterances": utterances, "absent_recipients": [], "contacts": {}}
        run_id = self.store.create_run(key, "U0BOSS", material, {"channel": "C", "thread_ts": "1.0", "file_name": "올린 파일.md", "content": content})
        self.service.proceed(run_id)
        return self.store.get_run(run_id)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_everything_lands_where_it_should(world):
    run = world.register(contacts={"노아름": "U0NOH", "임준혁": "U0LIM", "배수현": "U0BAE"})
    assert run["status"] == "SUCCEEDED", run["reason"]
    item = world.service.review(run["run_id"])["draft"]["action_items"][0]
    minutes, task = world.net.pages.values()
    assert minutes["parent"]["data_source_id"] == "SRC-M" and prop(minutes, "회의한 날") == {"start": run_meeting(world, run)["date"]}
    assert prop(minutes, "승인 시각") == {"start": run["decided_at"]}
    kinds = [b["type"] for b in minutes["children"]]
    assert kinds[0] == "callout" and kinds.count("heading_2") == 4
    #: 할 일은 회의록을 가리키고, 근거 발화는 회의록 페이지의 인용으로만 있다.
    assert prop(task, "할 일") == item["task"] and prop(task, "회의") == [{"id": "page-0"}] and prop(task, "상태") == {"name": "열림"}
    assert item["evidence"][:20] in json.dumps(minutes["children"], ensure_ascii=False)

    assert [c["summary"] for c in world.net.calendars.values()] == [COMMON, f"할 일 · {item['owner']}"]
    held, due = world.net.events.values()
    assert due["start"] == {"date": item["due"]} and due["end"]["date"] > item["due"] and "https://notion.example/page-0" in due["description"]
    assert "참석자: " in held["description"]
    #: 담당자의 DM 다음에, 그 진행을 보는 승인자의 DM 이 간다.
    dm, watched = world.dm.sent
    assert watched["channel"] == "U0BOSS" and "팀 진행 확인 1명" in str(watched["blocks"])
    assert dm["channel"] == {"노아름": "U0NOH", "임준혁": "U0LIM", "배수현": "U0BAE"}[item["owner"]] and "https://notion.example/page-0" in str(dm["blocks"])


def run_meeting(world, run):
    return world.service.review(run["run_id"])["meeting"]


def test_calendars_are_made_once_and_reused(world):
    world.register("m1")
    world.start()
    world.register("m2")
    assert len(world.net.calendars) == 2 and len(world.net.events) == 4
    #: 사람이 구글에서 캘린더를 지웠으면 새로 만들어 넣는다.
    world.net.calendars.clear()
    assert world.register("m3")["status"] == "SUCCEEDED" and len(world.net.calendars) == 2
    #: 같은 이름이라도 봇이 만든 표시가 없으면 쓰지 않는다.
    world.net.calendars = {"mine": {"summary": COMMON}}
    world.store.drop_calendar(COMMON)
    world.register("m4")
    assert "mine" not in {calendar for calendar, _ in world.net.events}


WRITES = ["POST /v1/pages", "POST /calendar/v3/calendars", "POST /calendar/v3/calendars/*/events"]


@pytest.mark.parametrize("name", WRITES)
@pytest.mark.parametrize("what", ["lost", "dropped"])
def test_no_answer_never_makes_two(world, name, what):
    world.net.trouble[name] = [what]
    assert world.register()["status"] == "SUCCEEDED"
    assert (len(world.net.pages), len(world.net.calendars), len(world.net.events)) == (2, 2, 2)


@pytest.mark.parametrize("name", WRITES)
def test_turned_off_right_after_a_write_makes_nothing_twice(world, name):
    #: 캘린더는 특히 위험하다. 만들고 나서 저장소에 ID 를 적기 전에 꺼진 경우다.
    world.net.trouble[name] = ["crash"]
    with pytest.raises(KeyboardInterrupt):
        world.register()
    world.start()
    [run_id] = world.service.recover()
    assert world.store.get_run(run_id)["status"] == "SUCCEEDED"
    assert (len(world.net.pages), len(world.net.calendars), len(world.net.events)) == (2, 2, 2)


@pytest.mark.parametrize("name", WRITES)
def test_server_error_on_a_write_is_not_blindly_repeated(world, name):
    #: 503 은 "저장됐는데 답을 만들지 못했다" 일 수도 있다. 바로 다시 보내지 않고 찾아본 뒤에만 한 번 더 보낸다.
    world.net.trouble[name] = [503, 503]
    run = world.register()
    assert world.net.count(name) == 2 and "알 수 없음" in run["reason"]
    #: 두 번 보내 보고도 모르면 그 뒤의 것은 보내지 않고 되돌린다. Notion 은 찾기에 늦게 나올 수 있어, 못 찾은 것을 없다고 말하지 않는다.
    assert run["status"] == ("MANUAL_REQUIRED" if name == "POST /v1/pages" else "COMPENSATED")
    assert world.dm.sent == [] and world.left() == ([], [], [])


def test_too_many_requests_waits_as_told(world):
    world.net.trouble["POST /v1/pages"] = [429, 529]
    assert world.register()["status"] == "SUCCEEDED" and world.slept[:2] == [7, 7] and len(world.net.pages) == 2
    world.net.trouble["POST /v1/pages"] = [429] * 3
    #: 끝내 받아 주지 않았으면 쓰이지 않은 것이 확실하다.
    assert world.register("m2")["status"] == "FAILED"


def test_connection_failure_means_nothing_was_written():
    def down(request):
        raise httpx.ConnectError("x")

    slept = []
    api = Api("https://x", client=httpx.Client(transport=httpx.MockTransport(down)), sleep=slept.append)
    with pytest.raises(Refused):
        api.call("POST", "/y", write=True)
    assert slept == [1, 2]


@pytest.mark.parametrize("error, status, expected", [
    ("internal_error", 200, Unclear), (TimeoutError(), 200, Unclear), ("Received a response in a non-JSON format", 200, Unclear), ("ok", 502, Unclear),
    ("channel_not_found", 200, Refused), ("messages_tab_disabled", 200, Refused),
])
def test_notice_is_sent_once_and_never_repeated(world, error, status, expected):
    world.dm.error, world.dm.status = error, status
    run = world.register()
    #: 등록은 그대로 남고, 알림은 갔는지 모르더라도 다시 보내지 않는다. 끝 안내에 이름이 남는다.
    assert run["status"] == "MANUAL_REQUIRED" and len(world.dm.sent) == 1 and len(world.net.pages) == 2
    row = world.store.ledger(run["run_id"])[-1]
    assert row["state"] == ("unknown" if expected is Unclear else "failed")
    result = outcome(run["run_id"], world.service.review(run["run_id"]), world.store.ledger(run["run_id"]))
    assert result["untold"] and result["remains"] == []


def test_notice_client_does_not_resend_by_itself():
    #: SDK 의 기본값은 연결이 끊기면 한 번 더 보내는 것이다. 그러면 알림이 두 번 갈 수 있다.
    assert [type(h).__name__ for h in notice_client("가짜").retry_handlers] == ["RateLimitErrorRetryHandler"]


def test_check_reads_only_and_names_what_is_wrong(world):
    for tool in world.tools.values():
        tool.check()
    assert world.net.pages == world.net.calendars == {}
    #: `회의` 가 엉뚱한 표를 가리키는 경우. 할 일을 쓰기 전에 알아야 한다.
    world.notion.sources["minutes"], world.net.schemas["SRC-X"] = "SRC-X", dict(MINUTES)
    with pytest.raises(Refused, match="회의록 DB 를 가리키지 않음"):
        world.notion.check()
    world.notion.sources["minutes"] = "SRC-M"
    world.net.schemas["SRC-T"]["기한"] = "rich_text"
    del world.net.schemas["SRC-T"]["보고자"]
    with pytest.raises(Refused, match=r"할 일 DB.*기한\(date\), 보고자\(select\)"):
        world.notion.check()
    #: 준비가 안 됐으면 아무것도 쓰지 않고 끝난다. 다시 올릴 수 있다.
    assert world.register()["status"] == "FAILED" and world.net.pages == {}
    world.net.scope = SCOPES[0]
    world.start()
    with pytest.raises(Refused, match="calendar.calendarlist.readonly"):
        world.calendar.check()


def test_expired_google_login_is_told_plainly(world):
    world.net.answer = lambda *a: httpx.Response(400, json={"error": "invalid_grant"})
    with pytest.raises(Refused, match="google_login 을 다시"):
        world.calendar.check()


def test_long_text_is_split_and_too_many_blocks_are_refused(world):
    meeting = {"title": "가", "date": "2026-12-28", "attendees": [{"name": "나", "role": "팀장, 결정권자"}, {"name": "Kim, Dana", "role": "결정권자"}, {"name": "다", "role": ""}]}
    item = {"task": "할 일", "owner": None, "due": None, "status": "확정", "evidence": "가" * 4500}

    def step(n):
        return Step("r:minutes:1", "notion", "minutes", "create", {"meeting": meeting, "draft": {"action_items": [item] * n, "decisions": [], "open_items": []}, "approved_at": "2026-12-28T10:00:00+09:00"})

    world.notion.create(step(1), {})
    page = world.net.pages["page-0"]
    [quote] = next(b for b in page["children"] if b["type"] == "bulleted_list_item")["bulleted_list_item"]["children"]
    parts = [t["text"]["content"] for t in quote["quote"]["rich_text"]]
    assert "".join(parts) == "가" * 4500 and max(map(len, parts)) <= 2000
    #: Notion 회의록의 제목은 Drive 폴더의 이름과 같다.
    assert "".join(t["text"]["content"] for t in page["properties"]["제목"]["title"]) == "2026-12-28 가"
    #: 결정권자는 여럿일 수 있다. Notion 은 쉼표가 든 선택지 이름을 받지 않는다.
    assert prop(page, "결정권자") == [{"name": "나"}, {"name": "Kim Dana"}] and len(prop(page, "참석자")) == 3
    with pytest.raises(Refused, match="너무 많아"):
        world.notion.create(step(120), {})
    assert len(world.net.pages) == 1


def test_errors_keep_the_status_and_the_reason():
    api = Api("https://x", client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"error": {"message": "없음"}}))))
    with pytest.raises(HttpRefused, match="404 없음") as e:
        api.call("GET", "/y")
    assert e.value.status == 404


def test_google_login_checks_the_answer_is_ours():
    url = parse_qs(urlsplit(google_login.login_url("id", "http://127.0.0.1:1", "맞음", "v" * 60)).query)
    assert url["scope"] == [" ".join(SCOPES)] and url["code_challenge_method"] == ["S256"] and "v" * 60 not in str(url)
    assert google_login.read_answer({"state": "맞음", "code": "c"}, "맞음") == "c"
    for answer in ({"state": "다름", "code": "c"}, {"state": "맞음", "error": "access_denied"}):
        with pytest.raises(SystemExit):
            google_login.read_answer(answer, "맞음")


def test_google_login_fills_env_without_showing_the_token(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=그대로\nGOOGLE_REFRESH_TOKEN=\n")
    monkeypatch.setattr(google_login.config, "MEMBER_DIR", tmp_path)
    monkeypatch.setattr(google_login.config, "GOOGLE_CLIENT_ID", "id")
    monkeypatch.setattr(google_login.config, "GOOGLE_CLIENT_SECRET", "secret")

    def browser(url):
        #: 사람이 동의한 뒤 브라우저가 하는 일: 구글이 준 주소(127.0.0.1)로 돌아온다. 아이콘 요청이 먼저 끼어들어도 된다.
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        paths = ("/favicon.ico", f"/?state={query['state']}&code=c0de")
        threading.Thread(target=lambda: [httpx.get(query["redirect_uri"] + p) for p in paths]).start()

    class FakeApi:
        def __init__(self, url):
            pass

        def call(self, method, path, *, write, data):
            assert write and data["code"] == "c0de" and data["redirect_uri"].startswith("http://127.0.0.1:")
            return {"refresh_token": "TOKEN-VALUE", "scope": " ".join(SCOPES)}

    monkeypatch.setattr(google_login.webbrowser, "open", browser)
    monkeypatch.setattr(google_login, "Api", FakeApi)
    google_login.main()
    env = (tmp_path / ".env").read_text()
    assert "OPENAI_API_KEY=그대로" in env and "GOOGLE_REFRESH_TOKEN='TOKEN-VALUE'" in env
    assert "TOKEN-VALUE" not in "".join(capsys.readouterr())


def test_original_is_archived_before_the_draft(world):
    run = world.intake()
    meeting = run_meeting(world, run)
    root, folder, file = world.net.files.values()
    assert root["name"] == FOLDER and folder["parents"] == ["f0"] and {root["mimeType"], folder["mimeType"]} == {"application/vnd.google-apps.folder"}
    #: 올린 글이 한 글자도 바뀌지 않고, 봇의 폴더 안에, 회의 날짜와 제목의 이름으로 있다.
    assert file["content"] == "가나: 첫 줄\r\n--다라: \"둘째\" 줄 🙂\n" and file["parents"] == ["f1"]
    assert folder["name"] == f"{meeting['date']} {meeting['title']}" and file["name"] == f"{meeting['date'][2:].replace('-', '')} {meeting['title']}.md"
    assert run["status"] == "WAITING_APPROVAL" and world.store.archive(run["run_id"]) == "f2"
    #: 보관은 등록이 아니다. 대장에 적지 않고, 다른 곳에는 아무것도 쓰지 않는다.
    assert world.store.ledger(run["run_id"]) == [] and world.net.pages == world.net.events == {}
    world.intake("m_2")
    assert [f["appProperties"]["meetingNotes"] for f in world.net.files.values()] == ["folder", "m_1_folder", "m_1", "m_2_folder", "m_2"]
    #: 날짜와 제목이 같은 다른 회의는 폴더와 파일의 이름이 모두 다르다.
    assert world.net.files["f3"]["name"] == folder["name"] + " (2)" and world.net.files["f4"]["name"] == file["name"].replace(".md", " (2).md")


def test_same_file_again_uses_the_same_archive(world):
    #: 초안을 만들지 못한 회의를 다시 올린다. 이미 보관한 것을 찾아 쓴다.
    world.llm = fake_fail
    world.start()
    first = world.intake()
    world.llm = fake_ok
    world.start()
    again = world.intake()
    assert (first["status"], again["status"]) == ("FAILED", "WAITING_APPROVAL") and len(world.net.files) == 3
    assert world.store.archive(first["run_id"]) == world.store.archive(again["run_id"]) == "f2"
    #: 사람이 휴지통에 넣은 보관본은 없는 것이다. 폴더는 그대로 쓴다.
    world.service.decide(again["run_id"], "U0BOSS", "reject", again["draft_version"])
    world.net.files["f2"]["trashed"] = True
    assert world.store.archive(world.intake()["run_id"]) == "f3" and world.net.files["f3"]["parents"] == ["f1"]


ARCHIVE_WRITES = ["POST /drive/v3/files", "POST /upload/drive/v3/files"]


@pytest.mark.parametrize("name", ARCHIVE_WRITES)
@pytest.mark.parametrize("what", ["lost", "dropped", 503])
def test_no_answer_never_archives_twice(world, name, what):
    world.net.trouble[name] = [what]
    assert world.intake()["status"] == "WAITING_APPROVAL" and len(world.net.files) == 3


@pytest.mark.parametrize("name", ARCHIVE_WRITES)
def test_turned_off_while_archiving_continues(world, name):
    world.net.trouble[name] = ["crash"]
    with pytest.raises(KeyboardInterrupt):
        world.intake()
    world.start()
    [run_id] = world.service.recover()
    assert world.store.get_run(run_id)["status"] == "WAITING_APPROVAL" and len(world.net.files) == 3


def test_turned_off_after_archiving_does_not_ask_drive_again(world):
    def off(*args):
        raise KeyboardInterrupt

    world.llm = off
    world.start()
    with pytest.raises(KeyboardInterrupt):
        world.intake()
    asked, world.llm = world.net.count("GET /drive/v3/files"), fake_ok
    world.start()
    [run_id] = world.service.recover()
    assert world.store.get_run(run_id)["status"] == "WAITING_APPROVAL" and world.net.count("GET /drive/v3/files") == asked


def test_two_first_intakes_make_one_folder(world):
    answer = world.net.answer
    world.net.answer = lambda *a: time.sleep(0.02) or answer(*a)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda key: world.drive.save(key, "original", {"title": "회의", "date": "2027-02-01"}, "글"), ["m_1", "m_2"]))
    assert sorted(f["appProperties"]["meetingNotes"] for f in world.net.files.values()) == ["folder", "m_1", "m_1_folder", "m_2", "m_2_folder"]
    assert len({f["name"] for f in world.net.files.values()}) == 5


def test_no_archive_means_no_llm_call(world):
    called = []
    world.llm = lambda *args: called.append(1) or fake_ok(*args)
    world.start()
    #: 접수 23: 구글 로그인이 끝났다. 까닭을 적고 끝내며, 로그인한 뒤 다시 올릴 수 있다.
    answer, world.net.answer = world.net.answer, lambda *a: httpx.Response(400, json={"error": "invalid_grant"})
    run = world.intake()
    assert run["status"] == "FAILED" and "보관하지 못함" in run["reason"] and "google_login 을 다시" in run["reason"] and called == []
    world.net.answer = answer
    #: 끝내 답을 받지 못한 때도 같다. 한 번만 더 보낸다.
    world.net.trouble["POST /upload/drive/v3/files"] = ["dropped", "dropped"]
    assert world.intake()["status"] == "FAILED" and called == [] and world.net.count("POST /upload/drive/v3/files") == 2
    assert world.intake()["status"] == "WAITING_APPROVAL" and called == [1]


def test_drive_check_names_an_api_that_is_off(world):
    assert "https://www.googleapis.com/auth/drive.file" in SCOPES
    world.drive.check()
    world.net.trouble["GET /drive/v3/files"] = [403]
    with pytest.raises(Refused, match="403 까닭"):
        world.drive.check()


EVENTS = "POST /calendar/v3/calendars/*/events"


def test_blocked_calendar_undoes_everything_it_made(world):
    #: 공통 캘린더의 회의는 들어가고 담당자의 기한이 거절당한다. 줄 둘, 일정 하나, 새 캘린더 둘이 모두 없어진다.
    world.net.trouble[EVENTS] = [None, 400]
    run = world.register()
    assert run["status"] == "COMPENSATED" and "400 까닭" in run["reason"] and world.left() == ([], [], [])
    assert len(world.net.pages) == 2 and len(world.net.events) == 1
    #: 지운 캘린더를 기억하고 있으면 다음 등록이 없는 곳에 쓰려 한다.
    assert world.register()["status"] == "SUCCEEDED" and [len(x) for x in world.left()] == [2, 2, 2]


def test_calendar_from_before_is_left_alone(world):
    world.register("m1")
    before = world.left()
    world.net.trouble[EVENTS] = [None, 400]
    assert world.register("m2")["status"] == "COMPENSATED" and world.left() == before
    #: 전부터 있던 캘린더는 비어 있어도 지우지 않는다. 사람이 이미 공유해 두었을 수 있다.
    for event in world.net.events.values():
        event["status"] = "cancelled"
    world.net.trouble[EVENTS] = [None, 400]
    assert world.register("m3")["status"] == "COMPENSATED" and world.left()[2] == before[2]


def test_new_calendar_used_by_another_meeting_is_kept(world):
    world.net.trouble[EVENTS] = [None, 400]
    answer = world.net.answer

    def busy(request, path, body):
        #: 되돌리기가 시작될 때, 새로 만든 캘린더에 다른 회의의 일정이 이미 들어와 있다.
        if request.method == "DELETE" and ("c0@group", "other") not in world.net.events:
            world.net.events["c0@group", "other"] = {"id": "other"}
        return answer(request, path, body)

    world.net.answer = busy
    assert world.register()["status"] == "COMPENSATED" and world.left() == ([], [{"id": "other"}], ["c0@group"])


@pytest.mark.parametrize("what", ["lost", "dropped", 503])
@pytest.mark.parametrize("name", ["PATCH /v1/pages/*", "DELETE /calendar/v3/calendars/*/events/*", "DELETE /calendar/v3/calendars/*"])
def test_no_answer_while_undoing_is_sent_again(world, name, what):
    #: 없애는 요청은 두 번 보내도 결과가 같다. 이미 없다는 답(404 · 410)도 없앤 것이다.
    world.net.trouble = {EVENTS: [None, 400], name: [what]}
    assert world.register()["status"] == "COMPENSATED" and world.left() == ([], [], [])


def test_calendar_whose_creation_got_no_answer_is_also_removed(world):
    world.net.trouble = {"POST /calendar/v3/calendars": ["lost"], EVENTS: [None, 400]}
    assert world.register()["status"] == "COMPENSATED" and world.left() == ([], [], [])


def test_page_that_cannot_be_trashed_is_told(world):
    #: T8: 연결에 고치기 권한이 없으면 휴지통에 넣을 수 없다. 두 줄 모두 남는다.
    world.net.trouble = {EVENTS: [None, 400], "PATCH /v1/pages/*": [403, 403]}
    run = world.register()
    assert run["status"] == "MANUAL_REQUIRED" and run["reason"].count("되돌리지 못함 (403 까닭)") == 2
    assert [len(x) for x in world.left()] == [2, 0, 0]


def test_only_what_this_run_made_is_trashed(world):
    run = world.register()
    task = next(s for s in build_plan("r_other", world.service.review(run["run_id"])) if s.kind == "task")
    with pytest.raises(Refused, match="항목 키가"):
        world.notion.remove(task, "page-1")
    assert not world.net.pages["page-1"].get("in_trash")


def test_trash_is_confirmed_by_reading_again(world):
    run = world.register()
    task = next(s for s in build_plan(run["run_id"], world.service.review(run["run_id"])) if s.kind == "task")
    answer = world.net.answer
    #: 받았다고 답하고 실제로는 그대로인 경우.
    world.net.answer = lambda request, path, body: answer(request, path, {} if request.method == "PATCH" else body)
    with pytest.raises(Unclear, match="그대로 있음"):
        world.notion.remove(task, "page-1")
    world.net.answer = answer
    world.notion.remove(task, "page-1")
    #: 이미 휴지통에 있으면 다시 보내지 않는다.
    sent = world.net.count("PATCH /v1/pages/*")
    world.notion.remove(task, "page-1")
    assert world.net.count("PATCH /v1/pages/*") == sent


def test_removing_without_an_id_looks_for_it_first(world):
    #: 쓰였는지 모르는 것은 ID 가 없다. 항목 키와 일정 ID 로 찾아서 없앤다.
    run = world.register()
    for step in reversed(build_plan(run["run_id"], world.service.review(run["run_id"]))):
        if step.tool != "slack":
            world.tools[step.tool].remove(step, None)
    assert world.left()[:2] == ([], [])


def test_deleted_event_is_looked_at_again(world):
    run = world.register()
    due = next(s for s in build_plan(run["run_id"], world.service.review(run["run_id"])) if s.kind == "due")
    answer = world.net.answer
    world.net.answer = lambda request, path, body: httpx.Response(204) if request.method == "DELETE" else answer(request, path, body)
    with pytest.raises(Unclear, match="그대로 있음"):
        world.calendar.remove(due, None)


@pytest.mark.parametrize("name", ["DELETE /calendar/v3/calendars/*/events/*", "DELETE /calendar/v3/calendars/*"])
def test_refused_delete_is_not_called_undone(world, name):
    world.net.trouble = {EVENTS: [None, 400], name: [403]}
    run = world.register()
    assert run["status"] == "MANUAL_REQUIRED" and "못함 (403 까닭)" in run["reason"] and world.left()[2]


def test_calendar_seen_only_in_the_list_is_removed(world):
    #: 캘린더는 만들어졌는데 답도, 뒤이은 목록 읽기도 놓쳤다. 저장소에는 ID 가 없다. 두 번째 회의에서 같은 일이 나도 그때 만든 것으로 안다.
    for key in ("m1", "m2"):
        world.net.trouble = {"POST /calendar/v3/calendars": ["lost"], "GET /calendar/v3/users/me/calendarList": [None, None, 403]}
        run = world.register(key)
        assert run["status"] == "COMPENSATED" and world.left() == ([], [], []), run["reason"]


def test_new_calendar_whose_first_event_is_refused_is_removed(world):
    #: 일정은 하나도 안 들어갔지만 캘린더는 이미 만들어졌다.
    world.net.trouble = {EVENTS: [400]}
    run = world.register()
    assert run["status"] == "COMPENSATED" and world.left() == ([], [], [])
