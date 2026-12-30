"""완료 보고 시험: DM 에 실제로 그려진 체크박스를 눌러, 저장소 · DM · Notion 이 어떻게 되는지 본다. (네트워크 없음)"""
#: 봇의 문부터 Notion 도구까지 모두 진짜다. 가짜는 Slack 과 Notion · Google 의 서버뿐이다.
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from meeting_note_agent import slack_view as view

import test_scenario_run
from test_slack import BOSS, DEPUTY, MEMBER, OTHER
from test_tools import prop

#: P2 의 할 일 셋: 홍나래(멤버 ID 가 있음) · 구본혁(외부) · 담당자 없음.
PEOPLE = f"서정우 / 진행, 결정권자\n홍나래 / 장소 / {MEMBER}\n구본혁 / 프로그램 / 외부\n안소희 / 강의"


class World(test_scenario_run.World):
    """등록까지 끝낸 봇 하나."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path, "T1")
        self.upload()
        self.accept(people=PEOPLE, title="봄 워크숍 준비 회의", date={"selected_date": "2027-02-23"})
        self.click("approve", self.last_button("approve"), checks=(0, 1, 2))
        self.run_id = self.box(MEMBER)["action_id"].split(":")[1]

    def boxes(self, message):
        return [e for b in message["blocks"] if b["type"] == "actions" for e in b["elements"]]

    def box(self, to, n=0):
        """그 사람이 받은 DM 의 n 번째 체크박스."""
        [message] = [m for m in self.dm.sent if m["channel"] == to]
        return self.boxes(message)[n]

    def press(self, box, user, on=True):
        action = {"type": "checkboxes", "action_id": box["action_id"], "block_id": "b", "selected_options": box["options"] if on else [], "action_ts": "1.0"}
        self.send({"type": "block_actions", "user": {"id": user}, "trigger_id": "t", "actions": [action]})

    def page(self, box):
        """Notion 의 그 할 일 줄: (상태, 완료일, 보고자)."""
        [page] = [p for p in self.net.pages.values() if prop(p, "항목 키") == box["options"][0]["value"]]
        return tuple(prop(page, name) for name in ("상태", "완료일", "보고자"))

    def last(self, box):
        return self.store.checks(self.run_id).get(box["options"][0]["value"])


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_checking_reaches_the_store_the_message_and_notion(world):
    box = world.box(MEMBER)
    assert box["options"][0]["text"]["text"] == "견적 받기" and "initial_options" not in box
    world.press(box, MEMBER)
    row = world.last(box)
    day = row["checked_at"][:10]
    assert (row["user"], row["done"]) == (MEMBER, 1) and row["copied_at"]
    assert world.page(box) == ({"name": "완료"}, {"start": day}, {"name": "홍나래"})
    #: 본인의 DM 과, 그 진행이 보이는 승인자의 DM 을 그 자리에서 고친다. 새 메시지는 가지 않는다.
    redrawn, watched = world.dm.redrawn
    assert (redrawn["ts"], watched["ts"], len(world.dm.sent)) == ("1.0", "2.0", 2) and "1건 가운데 1건 완료" in str(watched["blocks"])
    [after] = world.boxes(redrawn)
    assert after["initial_options"] == after["options"] and f"✅ {day[5:]} 완료" in after["options"][0]["description"]["text"]
    assert "모두 끝냈습니다" in str(redrawn["blocks"]) and "1건 가운데 1건 완료" in str(redrawn["blocks"])
    #: Slack 은 고친 메시지의 block_id 가 새것이어야 한다고 적고 있다.
    ids = lambda message: {b["block_id"] for b in message["blocks"] if b["type"] == "actions"}
    assert not ids(redrawn) & ids(world.dm.sent[0])


def test_unchecking_opens_it_again(world):
    box = world.box(MEMBER)
    world.press(box, MEMBER)
    world.press(box, MEMBER, on=False)
    assert world.last(box)["done"] == 0 and world.page(box) == ({"name": "열림"}, None, None)
    assert "initial_options" not in world.boxes(world.dm.redrawn[-2])[0]
    #: 켜고 끈 기록은 둘 다 남는다.
    with sqlite3.connect(world.store.path) as db:
        assert db.execute("SELECT done FROM checks ORDER BY check_id").fetchall() == [(1,), (0,)]
    world.press(box, MEMBER)
    assert world.last(box)["done"] == 1 and world.page(box)[0] == {"name": "완료"}


def test_second_press_changes_nothing(world):
    box = world.box(MEMBER)
    world.press(box, MEMBER)
    first, calls = world.last(box), len(world.net.calls)
    world.press(box, MEMBER)
    assert world.last(box) == first and len(world.net.calls) == calls and len(world.dm.redrawn) == 2
    #: 정말 동시에 와도 한 줄만 적힌다.
    key = world.box(BOSS)["options"][0]["value"]
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda _: world.store.check(world.run_id, key, BOSS, True), range(8))) == 1


def test_only_the_person_who_got_the_message_can_check(world):
    mine, others = world.box(MEMBER), world.box(BOSS)
    #: 본인이 체크하는 일은 승인자도 대신 체크하지 못한다. 외부 인원의 일은 승인자만 체크한다.
    for box, user in ((mine, BOSS), (mine, OTHER), (others, MEMBER), (others, DEPUTY)):
        world.press(box, user)
        assert world.last(box) is None and world.slack.calls("chat.postMessage")[-1]["channel"] == user
        assert "체크할 수 있는 사람이 아닙니다" in world.slack.said()
    assert world.dm.redrawn == [] and world.net.count("PATCH /v1/pages/*") == 0
    world.press(others, BOSS)
    #: 회의에 멤버 ID 를 적지 않은 승인자는 이름을 알 길이 없어 "승인자" 로 적는다.
    assert world.page(others)[2] == {"name": "승인자"}


def test_tasks_without_a_registration_are_refused(world):
    world.press({"action_id": "done:r_none:task:1", "options": []}, MEMBER)
    assert "기록이 없어" in world.slack.said()
    #: 되돌린 할 일은 대장에 "되돌림" 으로 남아 있다. 옛 메시지의 체크는 받지 않는다.
    box = world.box(MEMBER)
    world.store.ledger_end(box["options"][0]["value"], "undone")
    world.press(box, MEMBER)
    assert world.last(box) is None and world.dm.redrawn == []


def test_check_survives_when_notion_or_slack_is_down(world):
    mine, others = world.box(MEMBER), world.box(BOSS)
    world.net.trouble["PATCH /v1/pages/*"] = [403]
    world.dm.error = "channel_not_found"
    world.press(mine, MEMBER)
    assert world.last(mine)["done"] == 1 and world.last(mine)["copied_at"] is None and world.page(mine)[0] == {"name": "열림"}
    #: 다음에 누가 체크하면 밀린 것까지 함께 옮긴다. 켤 때(main)도 같은 함수를 부른다.
    world.dm.error = None
    world.press(others, BOSS)
    assert world.page(mine)[0] == world.page(others)[0] == {"name": "완료"} and world.store.uncopied() == []
    assert {m["ts"] for m in world.dm.redrawn[-2:]} == {"1.0", "2.0"}


def test_only_the_last_state_is_copied_after_an_outage(world):
    #: Notion 이 멈춘 동안 켰다가 껐다. 나중에 따라잡을 때 옛 "완료" 가 마지막 "열림" 을 덮으면 안 된다.
    box = world.box(MEMBER)
    world.net.trouble["PATCH /v1/pages/*"] = [403] * 9
    world.press(box, MEMBER)
    world.press(box, MEMBER, on=False)
    world.net.trouble.clear()
    world.stage.followup.catch_up()
    assert world.page(box) == ({"name": "열림"}, None, None) and world.store.uncopied() == []


def test_message_with_an_unknown_place_is_left_alone(world):
    #: DM 이 갔는지 모르는 채로 끝난 회의. 받은 사람은 체크할 수 있지만, 고칠 메시지의 자리를 모른다.
    box = world.box(MEMBER)
    [key] = [r["item_key"] for r in world.store.ledger(world.run_id) if r["external_id"] == "D1/1.0"]
    world.store.ledger_end(key, "unclear")
    world.press(box, MEMBER)
    #: 승인자의 DM 은 자리를 알아 고친다.
    assert world.page(box)[0] == {"name": "완료"} and [m["ts"] for m in world.dm.redrawn] == ["2.0"]


def test_copies_are_made_one_at_a_time(world, monkeypatch):
    #: 두 체크가 겹치면 늦게 끝난 옛 화면이 새 화면을 덮을 수 있다. 같은 종류의 일은 겹치지 않아야 한다.
    busy, overlaps = {"redraw": 0, "report": 0}, []
    def slow(tool, action, seconds):
        real = getattr(tool, action)
        def call(*args):
            busy[action] += 1
            overlaps.append(busy[action])
            time.sleep(seconds)
            real(*args)
            busy[action] -= 1
        monkeypatch.setattr(tool, action, call)
    tools = world.stage.followup.tools
    slow(tools["slack"], "redraw", 0.05)
    slow(tools["notion"], "report", 0.2)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda who: world.stage.followup.check(world.box(who)["options"][0]["value"], who, True), (MEMBER, BOSS)))
    assert set(overlaps) == {1} and world.store.uncopied() == []


def test_failed_save_is_told(world, monkeypatch):
    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(world.store, "check", broken)
    world.press(world.box(MEMBER), MEMBER)
    assert "저장하지 못했습니다" in world.slack.said() and world.dm.redrawn == []


def test_checks_are_in_the_audit_log_without_text(world, monkeypatch):
    notes = []
    monkeypatch.setattr(world.store, "note", lambda run_id, event, **facts: notes.append((event, facts)))
    world.press(world.box(MEMBER), MEMBER)
    assert [(e, f.get("action"), f["result"]) for e, f in notes] == [("check", None, "applied"), ("tool", "redraw", "ok"), ("tool", "redraw", "ok"), ("tool", "report", "ok")]
    assert "견적" not in json.dumps(notes, ensure_ascii=False) and "홍나래" not in json.dumps(notes, ensure_ascii=False)


def test_long_tasks_show_their_full_text():
    long = {"key": "r_x:task:1", "task": "가" * 80, "due": None, "status": "확인 필요", "evidence": "그 근거"}
    data = {"meeting": {"title": "점검", "date": "2027-02-23"}, "people": [{"name": "가", "contact": MEMBER, "absent": False, "items": [long]}], "approver": BOSS}
    draw = lambda checks: view.notice_message(data, "https://n/x", checks)[1]
    [box] = [e for b in draw({}) if b["type"] == "actions" for e in b["elements"]]
    assert len(box["options"][0]["text"]["text"]) == 75 and "가" * 80 in str(draw({})) and "그 근거" in str(draw({}))
    #: 끝난 일은 근거를 접어 남은 일이 먼저 보이게 한다.
    assert "그 근거" not in str(draw({"r_x:task:1": {"done": 1, "checked_at": "2027-02-24T10:00:00+09:00", "check_id": 1}}))
