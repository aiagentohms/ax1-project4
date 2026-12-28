"""Slack 문 시험: 진짜 Bolt 에 Slack 이 보내는 모양의 요청을 넣고, 가짜 Slack 에 무엇이 나갔는지 본다. (네트워크 없음)"""
#: 가짜로 바꾼 것은 셋이다: Slack 서버(FakeSlack), LLM(fake_ok), 등록(FakeTool).
#: 버튼 이름과 처리 함수의 짝, 응답(ack), 저장소, 그래프는 모두 실제로 쓰는 것이 돈다.
import json
import threading
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from slack_bolt import App, BoltRequest
from slack_bolt.authorization import AuthorizeResult
from slack_sdk import WebClient
from slack_sdk.models.blocks import Block

from meeting_note_agent import slack_view as view
from meeting_note_agent.config import EVAL_SET_DIR
from meeting_note_agent.slack_door import SlackDoor, download
from meeting_note_agent.transcript import load_eval_meeting

from test_approval import FakeTool, service
from test_graph import fake_fail, fake_ok

CHANNEL, BOSS, OTHER = "C_TEST", "U_BOSS", "U_OTHER"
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
        self.sent, self.file = [], {}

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
        return {"ok": True, "ts": f"{n}.0", "scheduled_message_id": f"Q{n}", "permalink": "https://example.slack.com/x", "file": self.file}

    def calls(self, method):
        return [args for name, args in self.sent if name == method]

    def said(self):
        return "\n".join(a["text"] for a in self.calls("chat.postMessage"))


class World:
    """봇 하나와, 그 봇에게 요청을 보내는 사람들."""

    def __init__(self, tmp_path, llm_extract=fake_ok, slack=None, executor=None):
        self.tool, self.slack = FakeTool(), slack or FakeSlack()
        self.service = service(tmp_path, self.tool, llm_extract)
        self.store = self.service.store
        self.content, self.events = SCRIPT, 0
        self.door = SlackDoor(self.service, self.slack, CHANNEL, {BOSS}, fetch=lambda url, token: self.content)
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

    def click(self, action, value, user=BOSS):
        action = {"type": "button", "action_id": action, "block_id": "b", "value": value, "action_ts": "1.0"}
        return self.send({"type": "block_actions", "user": {"id": user}, "trigger_id": "t", "actions": [action]})

    def submit(self, callback, metadata, values, user=BOSS):
        values = {k: {"v": v} for k, v in values.items()}
        modal = {"type": "modal", "callback_id": callback, "private_metadata": metadata, "state": {"values": values}}
        body = self.send({"type": "view_submission", "user": {"id": user}, "view": modal}).body
        return json.loads(body)["errors"] if body else {}

    def accept(self, people=PEOPLE, title="회식 준비", **changes):
        run_id = self.last_button("open_accept")
        values = {
            "title": {"value": title}, "date": {"selected_date": "2027-02-01"}, "people": {"value": people},
            "makers": {"value": None}, "absent": {"value": None}, **changes,
        }
        return self.submit("accept", run_id, values)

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
    people = next(b for b in world.slack.calls("views.open")[0]["view"]["blocks"] if b["block_id"] == "people")
    assert people["element"]["initial_value"].startswith("배수현 / ")

    world.accept()
    run = world.store.get_run(run_id)
    assert (run["status"], run["approver"]) == ("WAITING_APPROVAL", BOSS) and world.tool.calls == 0
    assert len(world.slack.calls("chat.scheduleMessage")) == 1

    value = world.last_button("approve")
    world.click("approve", value)
    assert world.status(run_id) == "SUCCEEDED" and world.tool.calls == 1
    assert len(world.slack.calls("chat.deleteScheduledMessage")) == 1
    #: 끝난 뒤의 승인 메시지에는 버튼이 없다. 등록하지 않은 것을 등록했다고 말하지 않는다.
    assert all(b["type"] != "actions" for b in world.slack.calls("chat.update")[-1]["blocks"])
    assert "아무것도 쓰지 않았습니다" in world.slack.said()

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
    world.upload(name="녹음.m4a")
    world.upload(channel="C_OTHER")
    world.upload(user="U_BOT")
    assert world.slack.calls("chat.postMessage") == []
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
    errors = world.accept(people="배수현 / 진행\n임준혁", makers={"value": "없는 사람"})
    assert "이름 / 역할" in errors["people"] and "없는 사람" in errors["makers"]
    assert "노아름" in world.accept(people="배수현 / 진행\n임준혁 / 총무")["people"]
    assert world.status(world.last_button("open_accept")) == "RECEIVED"
    world.accept(makers={"value": "배수현"})
    #: 다음 회의의 접수 창에는 이번에 적은 역할이 채워진다.
    assert world.store.known_roles()["배수현"] == "진행, 결정권자"
    #: 내용이 조금 다른 파일이라도 제목과 날짜가 같으면 한 번 더 묻는다.
    world.content = SCRIPT + "\n[U99] 배수현: 추가".encode()
    world.upload()
    assert "이미 진행 중" in world.accept()["title"]


def test_edit_then_approve(world):
    world.upload()
    world.accept(absent={"value": "한지우"})
    value = world.last_button("open_edit")
    run_id, version = value.split(":")
    world.click("open_edit", value)
    assert world.slack.calls("views.open")[-1]["view"]["callback_id"] == "edit"
    values = {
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


def test_reject_with_reason(world):
    world.upload()
    world.accept()
    value = world.last_button("open_reject")
    world.click("open_reject", value)
    world.submit("reject", value, {"reason": {"value": "담당자가 <틀림>"}})
    #: T2: 등록은 한 번도 불리지 않는다.
    assert world.status(value.split(":")[0]) == "REJECTED" and world.tool.calls == 0
    assert "담당자가 &lt;틀림&gt;" in world.slack.said()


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
    blocks = view.approval_message(run, draft, {"meeting": meeting})
    texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert len(blocks) <= 50 and max(map(len, texts)) <= 3000 and not any("<!channel>" in t for t in texts)
    assert "\n".join(texts).count("&lt;!channel&gt;") == 60
    #: 할 일이 너무 많아 고치기 창에 다 담지 못하면 버튼을 내지 않는다.
    assert [e["action_id"] for e in blocks[-1]["elements"]] == ["approve", "open_reject"]
    many = view.edit_modal("r:v", {"action_items": [item] * view.MAX_EDITABLE}, {"meeting": meeting})
    assert len(many["blocks"]) <= 100


@pytest.mark.parametrize("url", ["http://files.slack.com/x", "https://files.slack.com.example.com/x", "https://example.com/x"])
def test_token_goes_only_to_slack_files(url, monkeypatch):
    monkeypatch.setattr("urllib.request.build_opener", lambda *a: SimpleNamespace(open=lambda *a, **k: pytest.fail("밖으로 나감")))
    with pytest.raises(OSError):
        download(url, "가짜")
