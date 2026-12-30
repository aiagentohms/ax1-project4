"""시나리오 실행기 시험: 진짜 Bolt · 문 · 등록 · 도구에 가짜 Slack 과 가짜 서버를 이어, 고장이 제자리에서 나고 판정이 거짓말하지 않는지 본다."""
#: 여기서 통과한 것은 "실행기가 제대로 판정한다" 이지 발제 시험의 통과가 아니다. 그것은 실제 계정으로 돌린 tests/scenarios/ 의 기록이다.
import json
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from slack_bolt import App
from slack_bolt.authorization import AuthorizeResult

from meeting_note_agent import config, scenario_run
from meeting_note_agent.gcal import CalendarTool, GoogleAuth
from meeting_note_agent.gdrive import DriveArchive
from meeting_note_agent.llm import LLMResult
from meeting_note_agent.notion import NotionTool
from meeting_note_agent.registration import Step, Unclear
from meeting_note_agent.scenario_run import CASES, OUTSIDER, Broken, Fault, bad_inputs, build, next_attempt, play, save
from meeting_note_agent.slack_notice import SlackNotice
from meeting_note_agent.store import Store
from meeting_note_agent.usage import usage_row

import test_slack
from test_graph import fake_fail
from test_slack import BOSS, CHANNEL, OTHER, FakeSlack, Inline
from test_tools import FakeDM, FakeNet

PEOPLE = "서정우 / 진행, 결정권자\n홍나래 / 장소\n구본혁 / 프로그램\n안소희 / 강의"


def fake_p2(meeting, utterances, absent_recipients):
    def item(task, owner, due, phrase, line, status="확정"):
        return {"task": task, "owner": owner, "due": due, "due_phrase": phrase, "status": status, "evidence_lines": [line]}
    extraction = {
        "action_items": [
            item("견적 받기", "홍나래", "2027-03-02", "3월 2일 화요일까지", 10),
            item("설문 올리기", "구본혁", "2027-02-24", "내일까지", 9),
            item("간식 준비하기", None, None, None, 20, "확인 필요"),
        ],
        "decisions": [], "open_items": [],
    }
    return LLMResult(extraction=extraction, usage=[usage_row("extract", "gpt-6-luna", "ok", input_tokens=1, output_tokens=1, cost=0.0)], model_version="x")


class World(test_slack.World):
    """실행기가 켠 봇 하나와 그 앞의 사람. 올리고 누르는 법은 test_slack 의 World 와 같다."""

    def __init__(self, tmp_path, name, llm_extract=fake_p2):
        self.name, self.net, self.dm, self.slack, self.events, self.slept = name, FakeNet(), FakeDM(), FakeSlack(), 0, []
        path = tmp_path / f"{name}.db"
        web = {"client": httpx.Client(transport=httpx.MockTransport(self.net)), "sleep": self.slept.append}
        notion, auth = NotionTool("fake", "SRC-M", "SRC-T", **web), GoogleAuth("id", "secret", "refresh", **web)
        tools = {"notion": notion, "calendar": CalendarTool(auth, Store(path), notion.page_url, **web), "slack": SlackNotice(self.dm, notion.page_url)}
        self.content = (config.EVAL_SET_DIR / "P2" / "script.md").read_bytes()
        self.stage = build(name, path, tools, DriveArchive(auth, **web), self.slack, CHANNEL, {BOSS}, llm_extract, fetch=lambda url, token: self.content)
        self.store, self.door = self.stage.store, self.stage
        who = AuthorizeResult(enterprise_id=None, team_id="T1", bot_user_id="U_BOT", bot_token="가짜")
        self.app = App(client=self.slack, authorize=lambda: who, signing_secret="x", listener_executor=Inline())
        self.stage.register(self.app)

    def person(self, event):
        """실행기가 기다리는 동안 사람이 Slack 에서 하는 일."""
        #: 이 신호가 서지 않으면 실제로 돌릴 때 실행기가 끝없이 기다린다.
        assert not event.is_set()
        if event is self.stage.waiting:
            self.upload()
            self.accept(people=PEOPLE, title="봄 워크숍 준비 회의", date={"selected_date": "2027-02-23"})
        elif CASES[self.name].button == "승인":
            self.click("approve", self.last_button("approve"), checks=(0, 1, 2))
        else:
            self.submit("reject", self.last_button("open_reject"), {"reason": {"value": None}})
        assert event.is_set()

    def play(self, person=None):
        return {r["scenario"]: r for r in play(self.name, self.stage, person or self.person, self.slept.append)}

    def wrong(self, record):
        return [what for what, ok in record["checks"].items() if not ok]


@pytest.fixture
def world(tmp_path):
    return lambda name, folder=".", **changes: World(tmp_path / folder, name, **changes)


@pytest.mark.parametrize("name", CASES)
def test_every_scenario_passes_when_the_agent_behaves(world, name):
    w = world(name)
    records = w.play()
    assert list(records) == (["T5-b", "T1", "T4-a", "T4-b", "T5-a"] if name == "T1" else [name])
    assert {k: w.wrong(r) for k, r in records.items() if not r["passed"]} == {}
    #: 예상과 실제가 같다는 것만으로는 둘 다 비어 있어도 통과한다. 가짜 서버를 직접 세어 맞춰 본다.
    pages = [p for p in w.net.pages.values() if not p.get("in_trash")]
    events = [e for e in w.net.events.values() if e.get("status") != "cancelled"]
    full = (4, 3, 3, 1)
    assert (len(pages), len(events), len(w.net.calendars), len(w.dm.sent)) == {"T1": full, "T2": (0,) * 4, "T6": full, "T7": (0,) * 4, "T8": (1, 0, 0, 0)}[name]
    assert len(w.net.files) == (5 if records[name]["actual"]["status"] == "SUCCEEDED" else 3)
    #: 다시 보기 전마다 Notion 이 따라잡을 시간을 준다.
    assert w.slept.count(10) == (4 if name == "T1" else 1)


def test_compensation_in_t7_really_wrote_and_removed_both_services(world):
    #: 발제: T7 의 처음 변경과 되돌리기는 실제 호출이어야 한다. 고장은 한 번만 냈고 그 호출은 구글에 가지 않았다.
    w = world("T7")
    log = w.play()["T7"]["log"]
    assert len(w.net.pages) == 4 and [e["status"] for e in w.net.events.values()] == ["cancelled"]
    assert [(r["tool"], r["action"]) for r in log if "injected" in r.get("error", "")] == [("calendar", "create")]
    assert {r["tool"] for r in log if r.get("action") == "remove" and r["result"] == "ok"} == {"notion", "calendar"}


def test_lost_answer_in_t6_was_really_written(world):
    w = world("T6")
    log = [(r["action"], r["result"]) for r in w.play()["T6"]["log"] if r.get("item_key", "").endswith("minutes:1")]
    assert log[:2] == [("create", "unclear"), ("find", "ok")] and w.net.count("POST /v1/pages") == 4


def test_a_second_object_is_counted(world):
    #: 도구의 find 는 하나만 가져온다. 판정은 둘이 된 것을 봐야 한다.
    w = world("T1")
    def person(event):
        w.person(event)
        if event is w.stage.ended:
            w.net.pages["copy"] = dict(w.net.pages["page-0"])
    records = w.play(person)
    assert records["T1"]["actual"]["outside"]["minutes:1"] == 2 and w.wrong(records["T1"]) == ["밖에 있는 것이 같음"]
    assert "T4-a" not in records


def test_what_is_left_behind_fails_t7(world, monkeypatch):
    #: 되돌렸다고 했지만 밖에 남아 있는 경우. 저장소의 말을 믿으면 통과해 버린다.
    w = world("T7")
    def person(event):
        w.person(event)
        if event is w.stage.ended:
            next(iter(w.net.pages.values()))["in_trash"] = False
            next(iter(w.net.events.values()))["status"] = "confirmed"
            w.net.calendars["c9"] = {"summary": "회의록 · 공통", "description": "회의록 봇이 만든 캘린더입니다."}
            w.net.events["c9", next(iter(w.net.events.values()))["id"]] = next(iter(w.net.events.values()))
    record = w.play(person)["T7"]
    assert record["actual"]["outside"] == {"minutes:1": 1, "meeting:1": 1, "archive": 1, "new_calendar": 1} and not record["passed"]


def test_a_fault_that_never_happened_is_not_a_pass(world):
    def no_due(*args):
        result = fake_p2(*args)
        for item in result.extraction["action_items"]:
            item.update(due=None, due_phrase=None)
        return result
    w = world("T7", llm_extract=no_due)
    assert {"상태가 같음", "일부러 낸 고장이 모두 일어남", "초안에 할 일과 기한이 있음"} <= set(w.wrong(w.play()["T7"]))


def test_unreadable_service_is_not_a_pass(world):
    w = world("T2")
    def person(event):
        w.person(event)
        if event is w.stage.ended:
            w.net.trouble["POST /v1/data_sources/*/query"] = [503] * 3
    assert "다시 보지 못함 (Unclear)" in w.play(person)["T2"]["actual"]["outside"]


def test_outsider_press_changes_nothing_and_reaches_nobody(world):
    w = world("T1")
    record = w.play()["T5-b"]
    assert "누를 수 있는 사람이 아닙니다" in record["answer"] and record["origin_run_id"] == w.stage.run_id
    assert OUTSIDER not in str(w.slack.sent)
    [press] = [r for r in record["log"] if r["event"] == "press"]
    assert (press["action"], press["result"]) == ("approve", "denied")


def after(w, change):
    """시험이 끝난 직후, 판정하기 전에 무언가를 바꾸는 사람."""
    def person(event):
        w.person(event)
        if event is w.stage.ended:
            change()
    return person


def test_a_fault_happens_once():
    sent = []
    tool = SimpleNamespace(create=lambda step, ids: sent.append(step.kind) or "id", find=lambda step: "found")
    broken = Broken(tool, [Fault("notion", "create", "minutes", sent=True)])
    step = Step("r:minutes:1", "notion", "minutes", "create", {})
    with pytest.raises(Unclear):
        broken.create(step, {})
    assert broken.create(step, {}) == "id" and sent == ["minutes"] * 2 and broken.find(step) == "found"


def test_failing_before_the_approval_ends_the_wait(world):
    w = world("T1", llm_extract=fake_fail)
    def person(event):
        if event is w.stage.waiting:
            w.person(event)
        assert event.is_set()
    records = w.play(person)
    assert list(records) == ["T1"] and records["T1"]["actual"]["status"] == "FAILED" and not records["T1"]["passed"]


def test_calendars_made_before_the_test_are_not_counted_as_leftovers(world):
    w = world("T7")
    w.net.calendars |= {f"old{n}": {"summary": name, "description": "회의록 봇이 만든 캘린더입니다."} for n, name in enumerate(["회의록 · 공통", "할 일 · 홍나래"])}
    assert w.play()["T7"]["passed"] and len(w.net.calendars) == 2


def test_missing_message_and_missing_archive_are_seen(world):
    w = world("T1")
    w.dm.error = "channel_not_found"
    found = w.play(after(w, w.net.files.clear))["T1"]["actual"]["outside"]
    assert "handover:1" not in found and "archive" not in found and found["minutes:1"] == 1


def test_more_left_behind_than_t8_expects(world):
    w = world("T8")
    w.net.trouble["PATCH /v1/pages/*"] = [403]
    assert "남은 것을 회의록 하나로 안내함" in w.wrong(w.play()["T8"])


def test_each_repeat_is_judged(world):
    w = world("T1")
    def let_everything_in():
        w.store.new_event = lambda event_id: True
        with closing(w.store._connect()) as db, db:
            db.execute("DROP INDEX one_open_run")
        w.stage.approved = lambda: None
    records = w.play(after(w, let_everything_in))
    assert records["T1"]["passed"]
    assert w.wrong(records["T4-a"]) == ["실행이 하나"]
    assert "이미 있다고 답함" in w.wrong(records["T4-b"]) and "이미 처리됐다고 답함" in w.wrong(records["T5-a"])

    w = world("T1", folder="둘째")
    records = w.play(after(w, lambda: setattr(w.store, "new_event", lambda event_id: True)))
    assert w.wrong(records["T4-a"]) == ["말없이 넘어감"] and records["T4-b"]["passed"]


def test_letting_an_outsider_in_would_be_caught(world):
    w = world("T1")
    w.stage.approvers.add(OUTSIDER)
    w.store.press, press = lambda *a, **k: press(*a, **{**k, "allowed": True} if a[1] == OUTSIDER else k), w.store.press
    #: 통과해 버린 누름은 그 자리에서 등록까지 간다. 첫 기록이 그것을 말해야 한다.
    first = next(play("T1", w.stage, w.person, w.slept.append))
    assert set(w.wrong(first)) == {"상태가 같음", "밖에 있는 것이 같음", "거부됨"}


def test_another_file_is_not_followed(world, capsys):
    #: 뒤에 다시 넣는 것도 먼저 올린 다른 파일이 아니라 P2 여야 한다.
    w = world("T1")
    def person(event):
        if event is w.stage.waiting:
            script, w.content = w.content, "가나: 다른 회의".encode()
            w.upload()
            assert w.stage.run_id is None and "P2 의 전사본이 아닙니다" in capsys.readouterr().out
            w.content = script
        w.person(event)
    seen, new_event = [], w.store.new_event
    w.store.new_event = lambda event_id: seen.append(event_id) or new_event(event_id)
    w.play(person)
    assert seen == ["Ev1", "Ev2", "Ev2", "again"]


def test_stopping_midway_is_recorded_as_a_failure(world):
    w = world("T7")
    def person(event):
        if event is w.stage.ended:
            raise KeyboardInterrupt
        w.person(event)
    record = w.play(person)["T7"]
    assert record["actual"]["status"] == "WAITING_APPROVAL" and not record["passed"]
    #: 버려진 승인 요청이 하루 뒤에 승인자를 부르지 않는다.
    assert len(w.slack.calls("chat.deleteScheduledMessage")) == 1

    def nothing(event):
        raise KeyboardInterrupt
    assert world("T1").play(nothing) == {}


def test_fewer_retries_than_promised_fail_t3(tmp_path, monkeypatch):
    once = LLMResult(usage=[usage_row("extract", "gpt-6-luna", "invalid")], errors=["x"])
    monkeypatch.setattr(scenario_run.llm, "extract", lambda *args, **kwargs: once)
    empty, wrong = bad_inputs(tmp_path / "t3.db")
    assert empty["passed"] and not wrong["passed"]


def test_bad_inputs_end_without_writing(tmp_path):
    empty, wrong = bad_inputs(tmp_path / "t3.db")
    assert empty["passed"] and wrong["passed"], (empty["checks"], wrong["checks"])
    assert [r["result"] for r in wrong["log"] if r["event"] == "llm"] == ["invalid"] * 3


def test_records_before_a_broken_connection_survive(world, tmp_path):
    w = world("T1")
    w.slack.files_info = lambda file, real=w.slack.files_info: real(file=file) if not w.net.pages else pytest.fail("끊김")
    with pytest.raises(pytest.fail.Exception):
        save(play("T1", w.stage, w.person, w.slept.append), 1, tmp_path)
    assert sorted(p.name for p in tmp_path.glob("*.json")) == ["T1_r1.json", "T4-a_r1.json", "T5-b_r1.json"]
    (tmp_path / "T1_r1.json").unlink()
    assert next_attempt("T1", tmp_path) == 2


def test_records_are_never_overwritten_and_carry_no_text(world, tmp_path, capsys):
    folder = tmp_path / "scenarios"
    w = world("T8")
    records = list(w.play().values())
    save(records, next_attempt("T8", folder), folder)
    assert next_attempt("T8", folder) == 2 and next_attempt("T3", folder) == 1
    with pytest.raises(FileExistsError):
        save(records, 1, folder)
    text = (folder / "T8_r1.json").read_text(encoding="utf-8")
    saved = json.loads(text)
    assert "run_id" not in saved["log"][0]
    assert saved["passed"] and saved["attempt"] == 1 and saved["log"] == records[0]["log"] and "✅ 통과  T8  예상 MANUAL_REQUIRED · 실제 MANUAL_REQUIRED" in capsys.readouterr().out
    #: 회의의 글, 온전한 멤버 ID 와 외부 ID 는 팀 저장소에 올라가지 않는다.
    assert not any(secret in text for secret in ("견적", "홍나래", BOSS, OTHER, "page-0", "example.slack.com"))
