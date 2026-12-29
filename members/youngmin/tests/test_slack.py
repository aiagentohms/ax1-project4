"""Slack 문 시험: 진짜 Bolt 에 Slack 이 보내는 모양의 요청을 넣고, 가짜 Slack 에 무엇이 나갔는지 본다. (네트워크 없음)"""
import json
import threading
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import count
from json import loads
from types import SimpleNamespace

import pytest
from slack_bolt import App, BoltRequest
from slack_bolt.authorization import AuthorizeResult
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block

from meeting_note_agent import config, slack_door, slack_view as view
from meeting_note_agent.config import EVAL_SET_DIR
from meeting_note_agent.registration import Refused, build_plan, dry_tools
from meeting_note_agent.slack_door import SlackDoor, download
from meeting_note_agent.slack_notice import notice_client
from meeting_note_agent.transcript import load_eval_meeting, parse_transcript

from test_approval import FakeTool, service
from test_graph import fake_fail, fake_ok

CHANNEL, BOSS, DEPUTY, OTHER, MEMBER = "C_TEST", "U_BOSS", "U_DEPUTY", "U_OTHER", "U0MEMBER1"
SCRIPT = (EVAL_SET_DIR / "P1" / "script.md").read_bytes()
PEOPLE = "배수현 / 진행\n임준혁 / 총무\n노아름 / 디자인"


class Inline(Executor):
    """Bolt 가 다른 스레드에 맡기는 일을 그 자리에서 끝낸다. 시험이 끝나기를 기다릴 필요가 없어진다."""

    def submit(self, fn, *args, **kwargs):
        future = Future()
        future.set_result(fn(*args, **kwargs))
        return future


class FakeSlack(WebClient):
    """나간 요청을 적어 두고 그럴듯한 답을 돌려준다."""

    def __init__(self):
        super().__init__(token="가짜")
        self.sent, self.file, self.uploaded = [], {}, []
        #: 채널에 있는 사람: 멤버 ID → (실명, 표시 이름, 직함).
        self.users = {BOSS: ("김보스", "boss", ""), MEMBER: ("구성원", "", "")}

    def api_call(self, api_method, *, params=None, json=None, **_):
        args = json or params or {}
        self.sent.append((api_method, args))
        #: Slack 이 받아 줄 모양인지 SDK 의 검사(글자 수, 버튼 수 …)와 블록 수 한도로 본다.
        blocks = args.get("blocks") or (args.get("view") or {}).get("blocks") or []
        assert len(blocks) <= (100 if "view" in args else 50)
        for block in Block.parse_all(blocks):
            block.validate_json()
        ids = [b["block_id"] for b in blocks if "block_id" in b]
        assert len(ids) == len(set(ids))
        n = len(self.sent)
        if api_method == "users.info":
            real, shown, title = self.users[args["user"]]
            return {"ok": True, "user": {"id": args["user"], "is_bot": real == "봇", "profile": {"real_name": real, "display_name": shown, "title": title}}}
        if api_method == "files.info" and args["file"].startswith("V"):
            return {"ok": True, "file": {"permalink": f"https://example.slack.com/files/{args['file']}"}}
        if api_method == "files.getUploadURLExternal":
            return {"ok": True, "file_id": f"V{n}", "upload_url": f"https://files.slack.com/upload/{n}"}
        if api_method == "files.completeUploadExternal":
            return {"ok": True, "files": [{"id": f["id"], "title": f["title"]} for f in loads(args["files"])]}
        return {"ok": True, "ts": f"{n}.0", "scheduled_message_id": f"Q{n}", "permalink": "https://example.slack.com/x", "file": self.file, "members": list(self.users)}

    def _upload_file(self, *, url, data, **_):
        self.uploaded.append(data)
        return SimpleNamespace(status=200, body="OK")

    def calls(self, method):
        return [args for name, args in self.sent if name == method]

    def said(self):
        return "\n".join(a["text"] for a in self.calls("chat.postMessage"))


def pick(value):
    """고르는 칸에서 하나를 고른 모양."""
    return {"selected_option": value and {"value": value}}


class World:
    """봇 하나와, 그 봇에게 요청을 보내는 사람들."""

    def __init__(self, tmp_path, llm_extract=fake_ok, slack=None, executor=None):
        self.tool, self.slack = FakeTool(), slack or FakeSlack()
        self.service = service(tmp_path, self.tool, llm_extract)
        self.store = self.service.store
        self.content, self.events = SCRIPT, 0
        self.door = SlackDoor(self.service, self.slack, CHANNEL, {BOSS, DEPUTY}, fetch=lambda url, token: self.content)
        who = AuthorizeResult(enterprise_id=None, team_id="T1", bot_user_id="U_BOT", bot_token="가짜")
        self.app = App(client=self.slack, authorize=lambda: who, signing_secret="x", listener_executor=executor or Inline())
        self.door.register(self.app)

    def send(self, body):
        body = {"team": {"id": "T1"}, "team_id": "T1", **body}
        return self.app.dispatch(BoltRequest(body=body, mode="socket_mode"))

    def upload(self, name="주간 회의.md", event_id=None, channel=CHANNEL, shares=True, user=OTHER):
        self.events += 1
        self.slack.file = {
            "id": "F1", "name": name, "url_private_download": "https://files.slack.com/x",
            "shares": {"private": {CHANNEL: [{"ts": "100.0"}]}} if shares else {},
        }
        event = {"type": "file_shared", "channel_id": channel, "file_id": "F1", "user_id": user, "event_ts": "100.0"}
        self.send({"type": "event_callback", "event_id": event_id or f"Ev{self.events}", "event": event})

    def click(self, action, value, user=BOSS, checks=()):
        #: 메시지의 체크 상태는 버튼을 누른 요청에 이런 모양으로 함께 온다.
        state = {"values": {f"check:{n}": {"check": {"type": "checkboxes", "selected_options": [{"value": str(n)}]}} for n in checks}}
        action = {"type": "button", "action_id": action, "block_id": "b", "value": value, "action_ts": "1.0"}
        return self.send({"type": "block_actions", "user": {"id": user}, "trigger_id": "t", "state": state, "actions": [action]})

    def submit(self, callback, metadata, values, user=BOSS):
        values = {k: {"v": v} for k, v in values.items()}
        modal = {"type": "modal", "callback_id": callback, "private_metadata": metadata, "state": {"values": values}}
        body = self.send({"type": "view_submission", "user": {"id": user}, "view": modal}).body
        return json.loads(body)["errors"] if body else {}

    def accept(self, people=PEOPLE, title="회식 준비", **changes):
        """접수 창을 채워 낸다. people 은 한 줄에 `이름 / 역할 / 멤버 ID 나 외부` 이고, 말하지 않은 사람은 글 칸에 적는다."""
        run_id = self.last_button("open_accept")
        rows = {name: (role, third) for name, role, third in view._people(people)}
        for name, (_, third) in rows.items():
            if third.startswith("U") and third not in self.slack.users:
                self.slack.users[third] = (name, "", "")
        self.door.roster.refresh()
        spoke = view.speakers(parse_transcript(self.store.get_intake(run_id)["content"])[0])
        values = {
            "title": {"value": title}, "date": {"selected_date": "2027-02-01"}, "makers": {"selected_options": []},
            "silent": {"selected_options": []}, "silent_text": {"value": "\n".join(n for n in rows if n not in spoke)},
            "absent": {"selected_options": []}, "absent_text": {"value": None},
        }
        for n, name in enumerate(spoke):
            role, third = rows.get(name, ("", None))
            values |= {f"who:{n}": pick(third if third is None else third or view.NO_SLACK), f"role:{n}": {"value": role}, f"name:{n}": {"value": None}}
        return self.submit("accept", run_id, values | changes)

    def last_button(self, action):
        """마지막으로 그 버튼이 실려 나간 메시지에서 버튼의 값을 꺼낸다."""
        found = [
            e["value"] for _, args in self.slack.sent for b in args.get("blocks") or [] if b["type"] == "actions"
            for e in b["elements"] if e["action_id"] == action
        ]
        return found[-1]

    def status(self, run_id):
        return self.store.get_run(run_id)["status"]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_from_upload_to_approval(world):
    world.upload()
    run_id = world.last_button("open_accept")
    assert world.status(run_id) == "RECEIVED" and world.slack.calls("chat.postMessage")[0]["thread_ts"] == "100.0"

    world.click("open_accept", run_id)
    labels = [b["label"]["text"] for b in world.slack.calls("views.open")[0]["view"]["blocks"] if b.get("block_id", "").startswith("who:")]
    assert labels[0] == "배수현" and len(labels) == 3

    world.accept()
    run = world.store.get_run(run_id)
    assert (run["status"], run["approver"]) == ("WAITING_APPROVAL", BOSS) and world.tool.calls == 0
    assert len(world.slack.calls("chat.scheduleMessage")) == 1

    value = world.last_button("approve")
    world.click("approve", value)
    assert world.status(run_id) == "SUCCEEDED" and world.tool.calls == 1
    assert len(world.slack.calls("chat.deleteScheduledMessage")) == 1
    #: 끝난 뒤의 승인 메시지에는 버튼이 없다. 끝 안내는 대장에 끝났다고 적힌 것의 수를 말한다.
    assert all(b["type"] != "actions" for b in world.slack.calls("chat.update")[-1]["blocks"])
    assert f"<@{BOSS}> 님, 등록했습니다. Notion 회의록 1건 · 할 일 " in world.slack.said()

    #: T5: 같은 버튼을 한 번 더 누르면 누른 사람에게만 알리고 아무것도 바꾸지 않는다.
    world.click("approve", value)
    assert world.tool.calls == 1 and "이미 처리된" in world.slack.calls("chat.postEphemeral")[-1]["text"]


def test_same_event_and_same_file_make_one_run(world):
    #: T4. 같은 이벤트는 말없이, 같은 내용의 파일은 그 회의의 링크로 답한다.
    world.upload(event_id="Ev1")
    before = len(world.slack.sent)
    world.upload(event_id="Ev1")
    assert len(world.slack.sent) == before
    world.upload(name="이름만 바꾼 파일.txt")
    assert "이미 접수됐거나" in world.slack.said()
    #: 접수 안 함으로 끝낸 회의는 다시 올릴 수 있다.
    first = world.last_button("open_accept")
    world.click("decline", first)
    assert world.status(first) == "REJECTED"
    world.upload()
    assert world.last_button("open_accept") != first


def test_files_we_do_not_take(world):
    world.upload(name="사진.png")
    world.upload(channel="C_OTHER")
    world.upload(user="U_BOT")
    assert world.slack.calls("chat.postMessage") == []
    world.upload(name="녹음.M4A")
    assert "지금 켜진 봇은 녹음을 받지 않습니다" in world.slack.said() and world.store.unannounced() == []
    for content, answer in [("발화가 없는 글".encode(), "발화가 없습니다"), ("가나: 네".encode("cp949"), "UTF-8"), (b"x" * 1_000_001, "1MB")]:
        world.content = content
        world.upload()
        assert answer in world.slack.calls("chat.postMessage")[-1]["text"]


def test_only_approvers_can_press(world):
    world.upload()
    run_id = world.last_button("open_accept")
    world.click("open_accept", run_id, user=OTHER)
    world.click("decline", run_id, user=OTHER)
    assert world.slack.calls("views.open") == [] and world.status(run_id) == "RECEIVED"
    world.accept()
    world.click("approve", world.last_button("approve"), user=OTHER)
    assert world.status(run_id) == "WAITING_APPROVAL" and world.tool.calls == 0
    assert len(world.slack.calls("chat.postEphemeral")) == 3


def test_intake_form_errors_keep_the_window_open(world):
    world.upload()
    assert list(world.accept(people="배수현 / 진행\n임준혁 / 총무")) == ["who:1"]
    assert list(world.accept(**{"who:1": pick("U0NOWHERE")})) == ["who:1"]
    assert "이미 있는 이름" in world.accept(absent_text={"value": "한지우\n한지우 / 물류"})["absent_text"]
    assert "이미 있는 이름" in world.accept(silent_text={"value": "배수현"})["silent_text"]
    assert "한 줄에 한 명씩" in world.accept(silent_text={"value": "한지우 / 물류 / @지우"})["silent_text"]
    assert world.status(world.last_button("open_accept")) == "RECEIVED"
    world.accept(makers={"selected_options": [{"value": "0"}]})
    #: 다음 회의의 접수 창에는 등록이 끝난 회의에서 적은 역할만 채워진다. 거절할 회의에 잘못 적은 것이 번지지 않는다.
    assert world.store.known_roles() == {}
    world.click("approve", world.last_button("approve"))
    assert world.store.known_roles()["배수현"] == "진행, 결정권자"
    #: 내용이 조금 다른 파일이라도 제목과 날짜가 같으면 한 번 더 묻는다.
    world.content = SCRIPT + "\n[U99] 배수현: 추가".encode()
    world.upload()
    assert "이미 진행 중" in world.accept()["title"]


def test_edit_then_approve(world):
    world.upload()
    world.accept(absent_text={"value": "한지우"})
    value = world.last_button("open_edit")
    run_id, version = value.split(":")
    world.click("open_edit", value)
    modal = world.slack.calls("views.open")[-1]["view"]
    assert modal["callback_id"] == "edit"
    values = untouched(modal) | {
        "task:0": {"value": "식당 예약하고 알리기"}, "owner:0": {"selected_option": {"value": "한지우"}},
        "due:0": {"selected_date": "2027-01-01"}, "flags:0": {"selected_options": []},
    }
    assert "앞설 수 없습니다" in world.submit("edit", value, values)["due:0"]
    values["due:0"] = {"selected_date": None}
    world.submit("edit", value, values)
    run = world.store.get_run(run_id)
    item = world.store.get_draft(run_id, run["draft_version"])["action_items"][0]
    assert (item["task"], item["owner"], item["due"], item["status"]) == ("식당 예약하고 알리기", "한지우", None, "확인 필요")
    assert run["status"] == "SUCCEEDED" and run["draft_version"] != version and world.tool.calls == 1
    assert world.service.review(run_id)["approval"]["edited"] is True


def untouched(modal):
    """창을 열어 아무것도 고치지 않고 제출했을 때 Slack 이 보내는 값."""
    kinds = {
        "plain_text_input": lambda e: {"value": e.get("initial_value")}, "static_select": lambda e: {"selected_option": e.get("initial_option")},
        "datepicker": lambda e: {"selected_date": e.get("initial_date")}, "checkboxes": lambda e: {"selected_options": e.get("initial_options", [])},
    }
    return {b["block_id"]: kinds[b["element"]["type"]](b["element"]) for b in modal["blocks"] if b["type"] == "input"}


def test_edit_window_adds_a_task_and_drops_notes(world):
    world.upload()
    world.accept()
    run_id = world.last_button("open_edit").split(":")[0]
    draft = draft_of(("하나", "임준혁", None, "확정"), ("둘", None, None, "확인 필요"), ("셋", "노아름", None, "확정"))
    draft |= {"decisions": [{"text": f"결정 {n}", "evidence": ""} for n in range(12)], "open_items": [{"text": "미" * 90, "evidence": ""}, {"text": "미결 1", "evidence": ""}]}
    world.store.save_draft(run_id, "v", draft)
    value = f"{run_id}:v"
    world.click("open_edit", value)
    modal = world.slack.calls("views.open")[-1]["view"]
    assert len(modal["blocks"]) == view._edit_size(draft)
    #: 체크박스 선택지의 글은 75자까지다. SDK 의 검사는 이것을 보지 않는다.
    assert max(len(o["text"]["text"]) for b in modal["blocks"] for o in b.get("element", {}).get("options", [])) == 75
    values = untouched(modal)
    #: 아무것도 고치지 않으면 초안도 그대로다. ‘확정’ 을 켠 것은 확인한 것이라 고친 곳으로 세지 않는다.
    assert view.read_edit({k: {"v": v} for k, v in values.items()}, draft, "2027-02-01") == (draft, {})
    checked = {k: {"v": v} for k, v in (values | {"flags:1": {"selected_options": [{"value": "firm"}]}}).items()}
    assert "edits" not in view.read_edit(checked, draft, "2027-02-01")[0]
    doubted = {k: {"v": v} for k, v in (values | {"flags:0": {"selected_options": []}}).items()}
    assert view.read_edit(doubted, draft, "2027-02-01")[0]["edits"] == 1

    #: 내용 없이 담당자나 기한만 적은 더하기 칸은 말없이 버리지 않는다.
    for half in ({"other:new": {"value": "정다은"}}, {"due:new": {"selected_date": "2027-02-05"}}):
        assert "task:new" in world.submit("edit", value, values | half)
    assert "due:new" in world.submit("edit", value, values | {"task:new": {"value": "x"}, "due:new": {"selected_date": "2027-01-31"}})
    assert world.status(run_id) == "WAITING_APPROVAL" and world.tool.calls == 0

    world.submit("edit", value, values | {
        "other:0": {"value": " 정다은 "}, "other:1": {"value": "배수현"}, "flags:2": {"selected_options": [{"value": "firm"}, {"value": "drop"}]},
        "decisions:10": {"selected_options": [{"value": "11"}]}, "open_items:0": {"selected_options": [{"value": "0"}]},
        "task:new": {"value": "견적 다시 받기"}, "other:new": {"value": "정다은"}, "due:new": {"selected_date": "2027-02-05"},
    })
    [done] = world.tool.drafts
    assert [(i["task"], i["owner"], i["due"], i["status"], i["evidence"]) for i in done["action_items"]] == [
        ("하나", "정다은", None, "확정", "근거 0"), ("둘", "배수현", None, "확인 필요", "근거 1"), ("견적 다시 받기", "정다은", "2027-02-05", "확정", "승인자가 추가"),
    ]
    #: 뺀 것은 결정 10 과 미결 1 뿐이고, 화면에서 잘린 글도 등록에는 온전하다.
    assert [d["text"] for d in done["decisions"]] == [f"결정 {n}" for n in range(12) if n != 10] and done["open_items"] == draft["open_items"][:1]
    #: 고친 곳: 담당자 둘 · 뺀 할 일 · 더한 할 일 · 뺀 결정 · 뺀 미결.
    seen = json.dumps(world.slack.calls("chat.update")[-1]["blocks"], ensure_ascii=False)
    assert "고쳐서 승인했습니다 (고친 곳 6)" in seen and "불참자에게 가는 일 2" in seen and "승인자가 추가" in seen
    #: 이름을 적어 더한 사람에게는 봇이 알릴 길이 없어 승인자의 "직접 전해 주세요" 로 간다.
    plan = build_plan(run_id, world.service.review(run_id))
    [person] = [p for s in plan if s.kind == "handover" for p in s.data["people"] if p["name"] == "정다은"]
    assert person["absent"] and len(person["items"]) == 2


def draft_of(*items):
    keys = ("task", "owner", "due", "status")
    return {"action_items": [{**dict(zip(keys, i)), "evidence": f"근거 {n}"} for n, i in enumerate(items)], "decisions": [{"text": "1월 18일에 연다", "evidence": ""}], "open_items": []}


def rich(blocks):
    """rich_text 블록들의 (종류, 요소들) 줄. 종류는 section · list · preformatted."""
    for b in (b for b in blocks if b["type"] == "rich_text"):
        for part in b["elements"]:
            for line in part["elements"] if part["type"] == "rich_text_list" else [part]:
                yield part["type"].removeprefix("rich_text_"), line["elements"]


def test_approval_message_is_grouped_by_person_and_names_only_channel_members():
    draft = draft_of(("시안 정리", "나", "2027-01-04", "확정"), ("견적 받기", "가", None, "확정"), ("입고 확인", "다", None, "확정"), ("문구 보기", "나", None, "확인 필요"))
    meeting = {"title": "점검", "date": "2026-12-28", "attendees": [{"name": n, "role": "r"} for n in "가나"]}
    review = {"meeting": meeting, "absent_recipients": ["다"], "contacts": {"가": "외부", "나": MEMBER, "다": "U0AWAY01"}}
    run = {"run_id": "r", "draft_version": "v", "status": "WAITING_APPROVAL", "approver": BOSS}
    blocks = view.approval_message(run, draft, review, {"task": 4, "due": 1}, {BOSS, MEMBER})
    lines = list(rich(blocks))
    #: 결정이 가장 위, 그다음 명단 순서로 사람, '확인 필요' 인 일은 사람 칸에 없고 체크로만 있다.
    assert "결정 1건" in lines[0][1][0]["text"]
    heads = [line for kind, line in lines[2:] if kind == "section"]
    #: 이름은 접수할 때 적은 것이고, 채널에 있는 사람에게만 그 뒤에 `@` 가 붙는다.
    assert [h[0]["text"] for h in heads] == ["가", "나", "다"] and [e["user_id"] for h in heads for e in h if e["type"] == "user"] == [MEMBER]
    assert all(h[0]["style"] == {"code": True} for h in heads) and "외부" in heads[0][1]["text"] and "불참자" in heads[2][1]["text"]
    assert "2027-01-04 (월)" in str(lines) and "문구 보기" not in str(lines)
    #: 근거는 할 일 바로 아래의 코드 블록이다.
    assert [line[0]["text"] for kind, line in lines if kind == "preformatted"] == ["근거 1", "근거 0", "근거 2"]
    checks = [b for b in blocks if "accessory" in b]
    assert [b["block_id"] for b in checks] == ["check:3"] and f"담당 `나` <@{MEMBER}>" in checks[0]["text"]["text"]
    assert checks[0]["text"]["text"].endswith("```근거 3```")
    assert blocks.index(checks[0]) == len(blocks) - 3


def test_approval_waits_until_every_doubt_is_checked(tmp_path):
    world = World(tmp_path)
    world.upload()
    world.accept(people=f"배수현 / 진행\n임준혁 / 총무 / {MEMBER}\n노아름 / 디자인 / 외부")
    run_id, version = world.last_button("approve").split(":")
    #: 가짜 LLM 이 낸 초안에는 '확인 필요' 가 없다. 저장된 초안을 그런 초안으로 바꿔 놓고 누른다.
    draft = draft_of(("하나", "임준혁", None, "확인 필요"), ("둘", None, None, "확인 필요"), ("셋", None, None, "확정"))
    world.store.save_draft(run_id, "doubt", draft)
    value = f"{run_id}:doubt"

    world.click("approve", value, checks=[0], user=OTHER)
    assert "누를 수 있는 사람이 아닙니다" in world.slack.calls("chat.postEphemeral")[-1]["text"]
    world.click("approve", value, checks=[0])
    assert "1건이 아직" in world.slack.calls("chat.postEphemeral")[-1]["text"]
    assert world.status(run_id) == "WAITING_APPROVAL" and world.tool.calls == 0
    #: 창을 열면 메시지에서 체크한 일은 '확정' 이 켜져 있다.
    world.click("open_edit", value, checks=[0])
    flags = [b["element"].get("initial_options", []) for b in world.slack.calls("views.open")[-1]["view"]["blocks"] if b.get("block_id", "").startswith("flags")]
    assert [len(f) for f in flags] == [1, 0, 1]

    world.click("approve", value, checks=[0, 1])
    run = world.store.get_run(run_id)
    assert run["status"] == "SUCCEEDED" and world.tool.calls == 1
    assert {i["status"] for i in world.store.get_draft(run_id, run["draft_version"])["action_items"]} == {"확정"}
    assert {i["status"] for i in world.store.get_draft(run_id, "doubt")["action_items"]} == {"확인 필요", "확정"}


def test_draft_does_not_call_owners_when_first_posted(world):
    #: 보내는 메시지의 @ 는 알림이 된다. 승인 전에는 고친 메시지에서만 @ 로 보인다.
    world.upload()
    world.accept(people=f"배수현 / 진행\n임준혁 / 총무 / {MEMBER}\n노아름 / 디자인 / 외부")
    posted, updated = world.slack.calls("chat.postMessage")[1]["blocks"], world.slack.calls("chat.update")[-1]["blocks"]
    assert MEMBER not in json.dumps(posted) and MEMBER in json.dumps(updated)
    #: 셋째 칸은 회의 정보와 따로 저장되고, 등록이 끝나면 다음 접수 창에 미리 채워진다.
    world.click("approve", world.last_button("approve"))
    material = json.loads(world.store.get_run(world.last_button("open_accept"))["material"])
    assert material["contacts"] == {"임준혁": MEMBER, "노아름": "외부"} and MEMBER not in json.dumps(material["meeting"])
    world.content = SCRIPT + "\n[U99] 배수현: 추가".encode()
    world.upload()
    world.click("open_accept", world.last_button("open_accept"))
    blocks = {b.get("block_id"): b for b in world.slack.calls("views.open")[-1]["view"]["blocks"]}
    assert blocks["who:2"]["element"]["initial_option"]["value"] == MEMBER and blocks["role:2"]["element"]["initial_value"] == "총무"
    assert blocks["who:1"]["element"]["initial_option"]["value"] == "외부"


def test_buttons_disappear_before_registration_starts(world):
    #: 12-28 실제 등록에서 20초쯤 아무 변화가 없어 [승인] 을 한 번 더 눌렀다. 첫 쓰기 전에 버튼이 사라져 있어야 한다.
    seen, create = [], world.tool.create

    def slow(step, ids):
        seen.append((step.kind, *(json.dumps(world.slack.calls("chat.update")[n]["blocks"], ensure_ascii=False) for n in (-2, -1))))
        return create(step, ids)

    world.tool.create, world.tool.find = slow, lambda step: None if len(seen) < 9 else "id"
    world.upload()
    world.accept()
    assert "초안이 아래에 있습니다" in json.dumps(world.slack.sent, ensure_ascii=False)
    world.click("approve", world.last_button("approve"))
    kind, intake, approval = seen[0]
    assert kind == "minutes" and "⏳ *등록하는 중입니다*" in approval and '"actions"' not in approval and "⏳ *등록*" in intake
    #: 끝나면 일하는 중이라는 줄이 없다. 그 사이의 움직임은 test_waiting.py 가 본다.
    last = [json.dumps(a["blocks"], ensure_ascii=False) for a in world.slack.calls("chat.update")[-2:]]
    assert not any("중입니다" in b for b in last)


def test_broken_progress_does_not_stop_registration(world):
    world.upload()
    run_id = world.last_button("open_accept")
    world.accept()
    value, api_call = world.last_button("approve"), world.slack.api_call

    def broken(method, **args):
        if method == "chat.update" and world.status(run_id) == "EXECUTING":
            raise ConnectionResetError("끊김")
        return api_call(method, **args)

    world.slack.api_call = broken
    world.click("approve", value)
    assert world.status(run_id) == "SUCCEEDED" and world.tool.calls == 1 and "등록했습니다" in world.slack.said()


def test_take_over(world):
    world.upload()
    world.accept()
    value = world.last_button("take_over")
    run_id = value.split(":")[0]
    #: 목록에 없는 사람은 넘겨받지 못하고, 지금 승인자는 넘겨받을 것이 없다.
    world.click("take_over", value, user=OTHER)
    world.click("take_over", value)
    assert [a["text"][:8] for a in world.slack.calls("chat.postEphemeral")] == ["이 버튼을 누를", "이미 이 회의의"]
    assert world.store.get_run(run_id)["approver"] == BOSS

    world.click("take_over", value, user=DEPUTY)
    assert world.store.get_run(run_id)["approver"] == DEPUTY and world.status(run_id) == "WAITING_APPROVAL"
    intake, approval = (json.dumps(a["blocks"]) for a in world.slack.calls("chat.update")[-2:])
    assert all(DEPUTY in b and BOSS not in b for b in (intake, approval)) and "take_over" in approval
    #: 24시간 뒤 알림도 새 승인자를 부른다. 앞의 예약은 지운다.
    assert len(world.slack.calls("chat.deleteScheduledMessage")) == 1 and DEPUTY in world.slack.calls("chat.scheduleMessage")[-1]["text"]
    assert f"<@{BOSS}> 님은 이 회의를" in world.slack.said()

    world.click("approve", value)
    assert world.status(run_id) == "WAITING_APPROVAL" and world.tool.calls == 0
    world.click("approve", value, user=DEPUTY)
    assert world.status(run_id) == "SUCCEEDED" and world.service.review(run_id)["approval"]["approver"] == DEPUTY
    #: 끝난 회의는 넘겨받을 수 없다. 누가 언제 눌렀는지는 모두 남는다.
    world.click("take_over", value)
    assert world.store.get_run(run_id)["approver"] == DEPUTY
    assert [(p["user"], p["result"]) for p in world.store.presses(run_id) if p["action"] == "take_over"] == [(OTHER, "denied"), (BOSS, "denied"), (DEPUTY, "applied"), (BOSS, "already")]


def test_approver_removed_from_the_list_cannot_decide(world):
    world.upload()
    world.accept()
    value = world.last_button("approve")
    run_id = value.split(":")[0]
    world.door.approvers = {DEPUTY}
    world.click("open_edit", value)
    world.click("approve", value)
    world.submit("reject", value, {"reason": {"value": "x"}})
    assert world.status(run_id) == "WAITING_APPROVAL" and world.tool.calls == 0 and world.slack.calls("views.open") == []
    assert all("승인자 목록에 없어" in a["text"] for a in world.slack.calls("chat.postEphemeral")) and len(world.slack.calls("chat.postEphemeral")) == 3
    world.click("take_over", value, user=DEPUTY)
    world.click("approve", value, user=DEPUTY)
    assert world.status(run_id) == "SUCCEEDED"


def test_remarks_on_dates_and_approver():
    draft = draft_of(("지난 일", None, "2027-01-04", "확정"), ("오늘 일", None, "2027-01-05", "확정"), ("기한 없음", None, None, "확정"))
    meeting = {"title": "점검", "date": "2027-01-02", "attendees": [{"name": "가", "role": "r"}]}
    run = {"run_id": "r", "draft_version": "v", "status": "WAITING_APPROVAL", "approver": MEMBER}

    def top(day, contacts):
        return view.approval_message(run, draft, {"meeting": meeting, "contacts": contacts}, {}, today=date.fromisoformat(day))[1]["text"]["text"].split("*주의해서 볼 것*: ")[1]
    assert top("2027-01-05", {"가": MEMBER}) == "기한 지난 일 1"
    assert top("2027-01-02", {"가": MEMBER}) == "없음"
    assert top("2027-01-01", {}) == "회의한 날이 미래입니다 · 승인자의 멤버 ID 가 참석자 칸에 없습니다"


@pytest.mark.parametrize("make, tries", [(slack_door.door_client, 2), (notice_client, 1)])
def test_only_the_screen_connection_sends_again(make, tries):
    #: 진짜 SDK 를 이 컴퓨터의 가짜 서버에 붙인다. 화면은 503 뒤에 다시 보내고, 담당자 알림은 두 번 갈 수 있어 다시 보내지 않는다.
    hits = []

    class Slack(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            hits.append(self.path)
            self.send_response(503 if len(hits) == 1 else 200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Slack)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = make("가짜".encode().hex())
    client.base_url = f"http://127.0.0.1:{server.server_port}/"
    try:
        client.chat_postMessage(channel=CHANNEL, text="x")
    except SlackApiError:
        pass
    server.shutdown()
    server.server_close()
    assert len(hits) == tries


def test_reject_with_reason(world):
    world.upload()
    world.accept()
    value = world.last_button("open_reject")
    world.click("open_reject", value)
    world.submit("reject", value, {"reason": {"value": "담당자가 <틀림>"}})
    #: T2: 등록은 한 번도 불리지 않는다.
    assert world.status(value.split(":")[0]) == "REJECTED" and world.tool.calls == 0
    assert "담당자가 &lt;틀림&gt;" in world.slack.said()


def test_what_is_left_in_drive_is_told(world):
    world.service.archive = lambda *a: "f1"
    world.upload()
    world.accept()
    value = world.last_button("open_reject")
    world.submit("reject", value, {"reason": {"value": None}})
    assert "등록된 것은 없습니다" in world.slack.said() and "보관본은 Drive 에 남아 있습니다" in world.slack.said()

    def refuse(*a):
        raise Refused("로그인이 <끝남>")

    #: 보관하지 못한 회의에는 남아 있다고 말하지 않고 까닭을 말한다.
    world.service.archive, before = refuse, len(world.slack.sent)
    world.upload()
    world.accept()
    last = world.slack.calls("chat.postMessage")[-1]["text"]
    assert len(world.slack.sent) > before and "보관하지 못함 (로그인이 &lt;끝남&gt;)" in last and "남아 있습니다" not in last


def test_failed_extraction_is_told(tmp_path):
    world = World(tmp_path, llm_extract=fake_fail)
    world.upload()
    world.accept()
    assert "초안을 만들지 못했습니다" in world.slack.said() and world.slack.calls("chat.scheduleMessage") == []


def test_slack_gets_its_answer_before_the_llm_finishes(tmp_path):
    #: Slack 은 3초 안에 응답을 받아야 한다. 여기서만 실제처럼 다른 스레드에서 돌리고, LLM 을 붙잡아 둔 채 응답이 오는지 본다.
    go = threading.Event()
    world = World(tmp_path, llm_extract=lambda *a: go.wait(10) and fake_ok(*a), executor=ThreadPoolExecutor(4))
    world.upload()
    deadline = time.monotonic() + 5
    while not world.slack.calls("chat.postMessage") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert world.accept() == {} and not go.is_set()
    run_id = world.last_button("open_accept")
    go.set()
    while world.status(run_id) != "WAITING_APPROVAL" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert world.status(run_id) == "WAITING_APPROVAL"
    world.app.listener_runner.listener_executor.shutdown(wait=True)


def test_restart_continues_and_tells_what_was_missed(tmp_path):
    #: 접수한 직후 꺼진 경우. 켤 때 하는 일(recover → 밀린 알림)만으로 승인 메시지가 한 번 나가야 한다.
    world = World(tmp_path)
    world.service.proceed = lambda run_id: (_ for _ in ()).throw(RuntimeError("꺼짐"))
    world.upload()
    world.accept()
    run_id = world.last_button("open_accept")
    assert world.status(run_id) == "VALIDATED" and "멈췄습니다" in world.slack.said()

    world = World(tmp_path, slack=world.slack)
    world.service.recover()
    assert world.store.unannounced() == [run_id]
    world.door.announce(run_id)
    assert world.store.unannounced() == []
    world.door.announce(run_id)
    assert world.status(run_id) == "WAITING_APPROVAL" and len(world.slack.calls("chat.scheduleMessage")) == 1


def test_without_shares_the_intake_message_becomes_the_thread(world):
    world.upload(shares=False)
    first = world.slack.calls("chat.postMessage")[0]
    assert "thread_ts" not in first or first["thread_ts"] is None
    world.accept()
    intake = world.store.get_intake(world.last_button("open_accept"))
    assert world.slack.calls("chat.postMessage")[1]["thread_ts"] == intake["intake_ts"]


def test_long_draft_fits_and_transcript_cannot_mention_everyone():
    #: 할 일 60개, 근거 1,000자. 한도는 FakeSlack 대신 여기서 직접 본다.
    item = {"task": "<!channel> 일", "owner": None, "due": None, "status": "확인 필요", "evidence": "가" * 1000}
    draft = {"action_items": [item] * 60, "decisions": [], "open_items": []}
    run = {"run_id": "r", "draft_version": "v", "status": "WAITING_APPROVAL", "approver": BOSS}
    meeting = load_eval_meeting("P1")[0]
    blocks = view.approval_message(run, draft, {"meeting": meeting}, {})
    texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert sum(len(b["accessory"]["options"][0]["value"].split()) for b in blocks if "accessory" in b) == 60
    assert len(blocks) <= 50 and max(map(len, texts)) <= 3000 and not any("<!channel>" in t for t in texts)
    assert "\n".join(texts).count("&lt;!channel&gt;") == 60
    #: 할 일이 아주 길어도 코드 블록은 모두 닫혀 있다.
    long = {**draft, "action_items": [{**item, "task": "&" * 3000, "evidence": "&`" * 500}] * 60}
    texts = [b["text"]["text"] for b in view.approval_message(run, long, {"meeting": meeting}, {}) if b["type"] == "section"]
    assert max(map(len, texts)) <= 3000 and sum(t.count("```") for t in texts) == 120
    #: 할 일이 너무 많아 고치기 창에 다 담지 못하면 버튼을 내지 않는다.
    assert [e["action_id"] for e in blocks[-1]["elements"]] == ["approve", "open_reject", "take_over"]
    #: 할 일 18개에 결정과 미결이 20개씩이면 꼭 100블록이다. 하나 더 많으면 버튼이 없다.
    note = {"text": "가" * 200, "evidence": ""}
    full = {"action_items": [item] * 18, "decisions": [note] * 20, "open_items": [note] * 20}
    assert len(view.edit_modal("r:v", full, {"meeting": meeting})["blocks"]) == 100

    def buttons(draft):
        return [e["action_id"] for e in view.approval_message(run, draft, {"meeting": meeting}, {})[-1]["elements"]]
    assert "open_edit" in buttons(full) and "open_edit" not in buttons({**full, "decisions": [note] * 21})
    #: 할 일을 하나도 찾지 못한 초안에서도 빠진 할 일을 더할 수 있다.
    assert "open_edit" in buttons({"action_items": [], "decisions": [], "open_items": []})


@pytest.mark.parametrize("url", ["http://files.slack.com/x", "https://files.slack.com.example.com/x", "https://example.com/x"])
def test_token_goes_only_to_slack_files(url, monkeypatch):
    monkeypatch.setattr("urllib.request.build_opener", lambda *a: SimpleNamespace(open=lambda *a, **k: pytest.fail("밖으로 나감")))
    with pytest.raises(OSError):
        download(url, "가짜")


@pytest.mark.parametrize("trouble, status, said", [
    ("check", "FAILED", "승인은 받았지만 등록하지 못했습니다"),
    ("create", "COMPENSATED", "만든 것을 모두 되돌렸습니다"),
    ("remove", "MANUAL_REQUIRED", "이미 등록된 것이 남아 있을 수 있어"),
])
def test_blocked_registration_is_told_as_it_is(world, trouble, status, said):
    #: 승인한 뒤에 막힌 것을 "초안을 만들지 못했다" 거나 "등록했다" 고 말하지 않는다.
    def refuse(*args):
        if trouble == "check" or args[0].kind == "task":
            raise Refused("DB <운영>")
        if trouble == "remove" and args[1] == "id":
            raise Refused("DB <운영>")
        return "id"

    setattr(world.tool, "check" if trouble == "check" else "create", refuse)
    if trouble == "remove":
        world.tool.remove = refuse
        world.door.link = lambda page_id: f"https://n/{page_id}"
    world.upload()
    run_id = world.last_button("open_accept")
    world.accept()
    world.click("approve", world.last_button("approve"))
    assert world.status(run_id) == status and said in world.slack.said()
    assert "초안을 만들지 못했습니다" not in world.slack.said() and "DB &lt;운영&gt;" in world.slack.said()
    assert ("• Notion 회의록 1건 <https://n/id|열기>" in world.slack.said()) == (trouble == "remove")
    #: 승인 메시지는 끝났다고만 하지 않고 볼 것이 있다고 말한다.
    last = json.dumps(world.slack.calls("chat.update")[-1]["blocks"], ensure_ascii=False)
    assert "확인할 것이 있습니다" in last and "✅ 끝났습니다" not in last


def test_closing_says_only_what_is_known():
    run = {"status": "SUCCEEDED", "approver": BOSS, "reason": None}
    result = {"counts": {"minutes": 1, "task": 4, "meeting": 1, "due": 2, "notice": 1, "handover": 2}, "off_calendar": 2, "untold": [], "remains": [], "dry": False}
    text = view.closing(run, result, "https://notion.example/x")
    assert "할 일 4건" in text and "사람별 캘린더 2건 · 알림 1명 · 직접 전달 2명" in text and "없는 2건은 캘린더에 없습니다" in text and "<https://notion.example/x|" in text
    #: 연습은 등록했다고 말하지 않는다.
    assert "아무것도 쓰지 않았습니다" in view.closing(run, {**result, "dry": True}) and "등록했습니다" not in view.closing(run, {**result, "dry": True})
    #: 알림만 남은 회의는 등록이 실패했다고 말하지 않고 누구에게 전할지 말한다.
    stuck = view.closing({**run, "status": "MANUAL_REQUIRED", "reason": "x"}, {**result, "untold": ["한<지원"]})
    assert "등록은 끝났지만" in stuck and "한&lt;지원. 직접 전해 주세요" in stuck
    #: 되돌리지 못한 것은 종류마다 몇 건인지와 여는 링크를 적는다. 주소를 모르면 건수만 적는다.
    remains = [("Notion 할 일", f"p{n}") for n in range(12)] + [("공통 캘린더의 회의", None)]
    left = view.closing({**run, "status": "MANUAL_REQUIRED"}, {**result, "counts": {}, "remains": remains}, link_of=lambda i: None if i == "p0" else f"https://n/{i}")
    assert "• Notion 할 일 12건 <https://n/p1|열기>" in left and left.count("|열기>") == 9 and left.endswith("• 공통 캘린더의 회의 1건")
    undone = view.closing({**run, "status": "COMPENSATED", "reason": "Calendar 403"}, {**result, "counts": {}})
    assert "모두 되돌렸습니다" in undone and "Calendar 403" in undone and "남아 있을 수 있는 것" not in undone


def test_notices_fit_and_cannot_mention_everyone():
    item = {"task": "<!channel> 일" * 50, "owner": "가", "due": "2027-01-04", "status": "확인 필요", "evidence": "가" * 1000}
    #: 항목 키가 겹치면 Slack 이 메시지를 받지 않는다. 실제처럼 하나씩 다른 키를 준다.
    keys = count(1)
    many = lambda n: [{**item, "key": f"r_x:task:{next(keys)}"} for _ in range(n)]
    meeting = {"title": "<!here> 점검", "date": "2026-12-28"}
    people = [{"name": f"사람{n}", "contact": "외부" if n else None, "absent": n == 1, "items": many(5)} for n in range(60)]
    mine = [{**people[0], "items": many(5)}]
    for text, blocks in (
        view.notice_message({"meeting": meeting, "people": [{**people[1], "contact": MEMBER}], "approver": BOSS}, "https://notion.example/x", {}),
        view.handover_message({"meeting": meeting, "people": people, "mine": mine, "unowned": many(40)}, "https://notion.example/x", {}),
    ):
        for block in Block.parse_all(blocks):
            block.validate_json()
        assert len(blocks) <= 50 and "&lt;!here&gt;" in text
        assert not any("<!" in b["text"]["text"] for b in blocks if b["type"] == "section")
        boxes = [e for b in blocks if b["type"] == "actions" for e in b["elements"]]
        assert {o["text"]["type"] for e in boxes for o in e["options"]} == {"plain_text"}
        assert len({e["action_id"] for e in boxes}) == len(boxes) == (5 if "맡은 일이" in text else 345) and len({b["block_id"] for b in blocks if "block_id" in b}) == sum("block_id" in b for b in blocks)
        assert "참석하지 않았지만" in str(blocks) or "Slack 을 쓰지 않음" in str(blocks) and " · 외부 · 회의에 없었음" in str(blocks)


def test_direct_messages_show_what_to_do_first():
    late, soon, never = ({"key": t, "task": t, "due": d, "status": "확정", "evidence": ""} for t, d in (("늦은 일", "2027-03-04"), ("급한 일", "2027-03-02"), ("언젠가", None)))
    meeting, link = {"title": "점검", "date": "2027-02-23"}, "https://notion.example/x"
    person = {"name": "한지우", "contact": MEMBER, "absent": False, "items": [never, late, soon]}
    _, blocks = view.notice_message({"meeting": meeting, "people": [person], "approver": BOSS}, link, {})
    seen = json.dumps(blocks, ensure_ascii=False)
    #: 승인 화면의 "승인하면 만들 것" 에도 담당자를 정할 일이 보인다.
    assert view._made({"handover": 2, "unowned": 1}) == "직접 전달 2명 · 담당자 정할 일 1건"
    assert blocks[0]["text"]["text"] == "내 할 일 3건 · 점검" and "*가장 빠른 기한*: 2027-03-02 (화)" in seen
    assert seen.index("급한 일") < seen.index("늦은 일") < seen.index("언젠가")
    #: 승인자는 맡은 일 → 전할 사람(급한 순서) → 담당자를 정할 일을 한 통에서 본다. 비어 있는 칸은 나오지 않는다.
    others = [{"name": n, "contact": "외부", "absent": False, "items": [i]} for n, i in (("나중", late), ("먼저", soon))]
    seen = json.dumps(view.handover_message({"meeting": meeting, "people": others, "mine": [person], "unowned": [{**never, "key": "x"}]}, link, {})[1], ensure_ascii=False)
    assert "📌 내가 맡은 일 3건 · 📣 직접 전해 주세요 2명 · 🙋 담당자를 정해 주세요 1건" in seen
    assert seen.index('"먼저"') < seen.index('"나중"') < seen.rindex("담당자를 정해 주세요")
    _, blocks = view.handover_message({"meeting": meeting, "people": [], "mine": [], "unowned": [never]}, link, {})
    assert "직접 전해" not in str(blocks) and "내가 맡은 일" not in str(blocks) and [b["type"] for b in blocks][-3:] == ["actions", "section", "context"]


def test_turning_on_needs_keys_and_working_tools(monkeypatch):
    for name in (*slack_door._SLACK_KEYS, *slack_door._REGISTER_KEYS):
        monkeypatch.setattr(config, name, "filled")
    monkeypatch.setenv("OPENAI_API_KEY", "filled")
    slack_door.require_env()
    #: .env.example 의 `가짜` 도 채우지 않은 것으로 본다. 연습(dry)에는 Notion 과 Google 의 값이 없어도 된다.
    monkeypatch.setattr(config, "NOTION_TOKEN", "가짜")
    slack_door.require_env(dry=True)
    with pytest.raises(SystemExit, match="NOTION_TOKEN"):
        slack_door.require_env()

    def closed():
        raise Refused("닫힘")
    with pytest.raises(SystemExit, match="notion 을 쓸 수 없습니다: 닫힘"):
        slack_door.check_tools({"notion": SimpleNamespace(check=closed)})


def test_listening_connects_every_button(world, monkeypatch):
    monkeypatch.setattr(config, "SLACK_APP_TOKEN", "xapp-x")
    assert len(slack_door.listen(world.door).app._listeners) == len(world.app._listeners) > 0


@pytest.mark.parametrize("args, path", [([], "real.db"), (["--dry"], "dry.db")])
def test_practice_never_touches_the_real_record(tmp_path, monkeypatch, args, path):
    #: 연습과 실제가 한 저장소를 쓰면, 연습으로 "등록한" 회의를 실제로는 등록할 수 없게 된다.
    for name in slack_door._SLACK_KEYS + slack_door._REGISTER_KEYS:
        monkeypatch.setattr(config, name, "filled")
    monkeypatch.setenv("OPENAI_API_KEY", "filled")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "real.db")
    monkeypatch.setattr(config, "DRY_DB_PATH", tmp_path / "dry.db")
    monkeypatch.setattr("sys.argv", ["slack_door", *args])
    monkeypatch.setattr(slack_door, "real_tools", lambda store: (dry_tools(), SimpleNamespace(check=lambda: checked.append(1), save="보관")))
    checked = []

    def opened(tools, db, archive):
        #: 연습은 원본도 보관하지 않는다.
        assert (archive is None) == (checked == []) == (args == ["--dry"])
        raise SystemExit(db.name)

    monkeypatch.setattr(slack_door, "ApprovalService", opened)
    with pytest.raises(SystemExit, match=path):
        slack_door.main()
