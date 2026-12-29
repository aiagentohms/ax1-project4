"""현황판 시험: 등록하고 체크한 것이 채널 캔버스에 어떻게 쓰이는지, 캔버스가 막혀도 나머지가 도는지 본다. (네트워크 없음)"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from meeting_note_agent import board, slack_door
from meeting_note_agent.board import Board, page
from meeting_note_agent.slack_door import SlackDoor

import test_followup
from test_slack import BOSS, CHANNEL, MEMBER

NOW = datetime(2027, 3, 1, 9, 30)


class World(test_followup.World):
    """등록까지 끝낸 봇과 그 채널의 현황판."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.now = NOW
        self.open()

    def open(self, canvas_id=""):
        self.board = Board(self.stage.service, CHANNEL, canvas_id, now=lambda: self.now)
        self.stage.board, self.stage.followup.show = self.board, self.board.draw

    def did(self):
        return [action for action, _ in self.dm.canvas_calls]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def task(text="견적 받기", owner="홍나래", due=None, done=None):
    check = done and {"done": 1, "checked_at": f"{done}T10:00:00+09:00"}
    return {"task": text, "owner": owner, "due": due, "status": "확정", "evidence": "비밀 근거", "check": check}


def meeting(*tasks, title="워크숍", on="2027-02-23", decisions=(), contacts=None):
    return {"title": title, "date": on, "tasks": list(tasks), "decisions": [{"text": d, "evidence": "비밀 근거"} for d in decisions], "contacts": contacts or {}}


def test_board_is_made_once_and_then_rewritten(world):
    world.board.draw(world.run_id)
    [(_, made), (_, lock)] = world.dm.canvas_calls
    assert (made["channel_id"], made["title"]) == (CHANNEL, "회의 할 일 현황") and lock["access_level"] == "read"
    assert "**견적 받기** · 2027-03-02 (화) · 봄 워크숍 준비 회의" in world.dm.canvas and "### 홍나래 · 열린 일 1건" in world.dm.canvas
    assert "### 구본혁 · 외부 · 승인자가 체크 · 열린 일 1건" in world.dm.canvas and "- ⚠️ **설문 올리기** · 2027-02-24 (수) 지남" in world.dm.canvas
    #: 담당자가 없는 일은 맨 뒤에 있다.
    assert world.dm.canvas.index("### 담당자를 정할 일") > world.dm.canvas.index("### 홍나래")
    #: 봇을 껐다 켜도 만든 캔버스를 기억한다.
    world.open()
    world.board.draw()
    assert world.did() == ["create", "lock", "edit"]


def test_checking_moves_the_board_before_notion(world):
    world.board.draw()
    world.now = datetime.now()
    order = []
    edit, report = world.stage.followup.tools["slack"].edit_canvas, world.stage.followup.tools["notion"].report
    world.stage.followup.tools["slack"].tool.edit_canvas = lambda *a: (order.append("캔버스"), edit(*a))
    world.stage.followup.tools["notion"].tool.report = lambda *a: (order.append("Notion"), report(*a))
    world.press(world.box(MEMBER), MEMBER)
    assert order == ["캔버스", "Notion"] and "- ✅ 견적 받기" in world.dm.canvas and "### 홍나래 · 열린 일 0건" in world.dm.canvas
    world.press(world.box(MEMBER), MEMBER, on=False)
    assert "**견적 받기**" in world.dm.canvas and "✅ 견적" not in world.dm.canvas


def test_waiting_meetings_show_up_and_leave(world):
    world.board.draw()
    world.content += "\n[U99] 서정우: 추가".encode()
    world.stage.run_id = None
    world.upload()
    world.accept(people=test_followup.PEOPLE, title="둘째 회의", date={"selected_date": "2027-02-24"})
    assert "- 승인을 기다리는 회의: 둘째 회의 (2027-02-24)" in world.dm.canvas
    #: 승인하지 않은 회의의 내용은 결정에도 할 일에도 없다.
    assert world.dm.canvas.count("둘째 회의") == 1
    world.submit("reject", world.last_button("open_reject"), {"reason": {"value": None}})
    assert "둘째 회의" not in world.dm.canvas


def test_nothing_is_made_before_the_first_registration(world):
    world.store.transition(world.run_id, "SUCCEEDED", "WAITING_APPROVAL")
    world.board.draw()
    assert world.did() == []


def test_undone_tasks_are_not_shown(world):
    key = world.box(MEMBER)["options"][0]["value"]
    world.store.ledger_end(key, "undone")
    world.board.draw()
    assert "견적 받기" not in world.dm.canvas and "설문 올리기" in world.dm.canvas
    world.store.ledger_end(f"{world.run_id}:minutes:1", "stuck")
    world.board.draw()
    assert "설문 올리기" not in world.dm.canvas and "열린 할 일이 없습니다" in world.dm.canvas


def test_meetings_that_need_a_person_are_kept_for_a_while(world):
    #: DM 하나가 가지 않아 "사람 손이 필요한" 채로 끝난 회의도 할 일은 살아 있다.
    world.store.transition(world.run_id, "SUCCEEDED", "MANUAL_REQUIRED")
    world.now = datetime.now()
    world.board.draw()
    assert "견적 받기" in world.dm.canvas and "- 사람 손이 필요한 회의: 봄 워크숍 준비 회의" in world.dm.canvas
    #: 다 챙겼다고 알릴 버튼이 없어 한 달이 지나면 안내만 거둔다.
    world.now += timedelta(days=31)
    world.board.draw()
    assert "견적 받기" in world.dm.canvas and "사람 손이" not in world.dm.canvas


def test_canvas_trouble_stops_nothing(world, caplog):
    world.dm.canvas_error = "missing_scope"
    box = world.box(MEMBER)
    world.press(box, MEMBER)
    assert world.page(box)[0] == {"name": "완료"} and "저장하지 못했습니다" not in world.slack.said()
    assert "canvases:write 권한이 없다" in caplog.text
    #: 코드의 잘못이어도 Notion 까지 간다.
    world.board._write = None
    world.press(box, MEMBER, on=False)
    assert world.page(box)[0] == {"name": "열림"}


def test_a_canvas_made_by_someone_else_is_not_touched(world, caplog):
    world.dm.canvas = "팀이 쓰던 글"
    world.board.draw()
    assert world.dm.canvas == "팀이 쓰던 글" and "SLACK_CANVAS_ID" in caplog.text
    #: 사람이 .env 에 적어 주면 그 캔버스를 쓴다. 만들거나 잠그지 않는다.
    world.open("F_GIVEN")
    world.board.draw()
    assert world.dm.canvas_calls[-1][1]["canvas_id"] == "F_GIVEN" and world.did() == ["create", "edit"] and "견적 받기" in world.dm.canvas


def test_a_deleted_canvas_is_made_again(world):
    world.board.draw()
    world.dm.canvas = None
    world.board.draw()
    assert world.store.canvas(CHANNEL) is None
    world.board.draw()
    assert world.did() == ["create", "lock", "edit", "create", "lock"] and "견적 받기" in world.dm.canvas


def test_board_is_kept_fresh(world, monkeypatch):
    #: 켠 직후 한 번, 실패하면 다음 차례에 다시, 날이 바뀌면 다시. 그대로면 그리지 않는다.
    world.board.draw()
    world.dm.canvas_error, seen = "internal_error", []
    world.board.draw()
    world.dm.canvas_calls.clear()
    class Off(Exception):
        pass
    def sleep(seconds):
        seen.append(len(world.did()))
        world.dm.canvas_error = None
        if len(seen) == 3:
            world.now += timedelta(days=1)
        if len(seen) == 5:
            raise Off
    monkeypatch.setattr(slack_door.time, "sleep", sleep)
    with pytest.raises(Off):
        #: 앞의 일이 실패해도 뒤의 일은 한다.
        slack_door.keep(lambda: 1 / 0, world.board.refresh)
    assert seen == [1, 2, 2, 3, 3] and world.dm.canvas.startswith("2027-03-02 09:30 갱신")


def test_boards_are_written_one_at_a_time(world, monkeypatch):
    world.board.draw()
    real, busy, most = world.board._write, [], []
    def slow(run_id):
        busy.append(1)
        most.append(len(busy))
        time.sleep(0.05)
        real(run_id)
        busy.pop()
    monkeypatch.setattr(world.board, "_write", slow)
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda _: world.board.draw(), range(3)))
    assert max(most) == 1


@pytest.mark.parametrize("args", [[], ["--dry"]])
def test_turning_on_catches_up_and_practice_has_no_board(world, monkeypatch, args):
    did, opened, renewed = [], threading.Event(), threading.Event()
    door = lambda *a, board=None, **more: SimpleNamespace(followup=SimpleNamespace(catch_up="밀린 체크", renew=renewed.set), _quietly=did.append, board=board)
    monkeypatch.setattr("sys.argv", ["slack_door", *args])
    for name, fake in {
        "require_env": lambda dry: None, "real_tools": lambda store: ({"notion": SimpleNamespace(page_url=None)}, SimpleNamespace(save=None)),
        "check_tools": lambda tools: None, "ApprovalService": lambda *a, **more: SimpleNamespace(recover=lambda: None, store=world.store),
        "SlackDoor": door, "Board": lambda *a: SimpleNamespace(refresh=opened.set), "listen": lambda door: SimpleNamespace(start=lambda: did.append(door.board)),
    }.items():
        monkeypatch.setattr(slack_door, name, fake)
    monkeypatch.setattr(world.store, "unannounced", lambda: [])
    slack_door.main()
    assert did[0] == "밀린 체크" and (did[1] is None) == (args == ["--dry"]) and opened.wait(1 if not args else 0) == renewed.wait(1 if not args else 0) == (not args)


def test_the_door_connects_the_board(world):
    door = SlackDoor(world.stage.service, world.slack, CHANNEL, {BOSS}, board=world.board)
    assert door.followup.show == world.board.draw


def test_only_runs_are_in_the_audit_log(world, monkeypatch):
    notes = []
    monkeypatch.setattr(world.store, "note", lambda run_id, event, **facts: notes.append((run_id, facts["tool"], facts["action"], facts["result"])))
    world.board.draw(world.run_id)
    assert notes == [(world.run_id, "canvas", "create", "ok"), (world.run_id, "canvas", "lock", "refused")]
    world.board.draw()
    assert len(notes) == 2


def test_what_is_shown_and_for_how_long():
    text = page([
        meeting(task("오늘까지", due="2027-03-01"), task("어제까지", due="2027-02-28"), task("막 끝낸 일", done="2027-02-22"), task("옛날에 끝낸 일", done="2027-02-21"), decisions=["장소는 강릉"]),
        meeting(title="옛 회의", on="2027-01-29", decisions=["옛 결정"]),
        meeting(title="한 달 전", on="2027-01-30", decisions=["경계의 결정"]),
    ], [], [], NOW)
    assert "**열림 2 · 최근 7일 완료 1 · 기한 지남 1**" in text
    #: 기한 당일은 지남이 아니고, 급한 일이 위에, 끝난 일은 아래에 온다.
    assert "- ⬜ **오늘까지**" in text and text.index("⚠️ **어제까지**") < text.index("**오늘까지**") < text.index("✅ 막 끝낸 일 · 02-22 완료")
    assert "옛날에 끝낸" not in text and "옛 결정" not in text and "경계의 결정" in text and "- 기한 지남: 홍나래 1건" in text
    assert "비밀 근거" not in text and "없습니다" not in text
    empty = page([], [], [], NOW)
    assert "결정이 없습니다" in empty and "열린 할 일이 없습니다" in empty and empty.endswith("## 확인이 필요한 것\n없습니다.")


def test_words_from_the_transcript_stay_words():
    bad = "![](@U0MEMBER1) <@U0MEMBER1> <!channel>\n# [여기](https://evil.example) **굵게** `코드`"
    text = page([meeting(task(bad, owner=bad), title=bad, decisions=[bad])], [], [], NOW)
    #: 우리가 쓴 굵은 표시 말고는 markdown 이 뜻을 갖는 글자가 남지 않는다.
    assert not set("<>[]`~\\") & set(text) and "＊＊굵게＊＊" in text
    assert [line for line in text.splitlines() if line.startswith("# ")] == []


def test_people_who_cannot_check_are_marked():
    contacts = {"가": MEMBER, "나": "외부"}
    text = page([meeting(task(owner="가"), task(owner="나"), task(owner="다"), contacts=contacts)], ["기다림 (2027-03-01)"], ["막힘 (2027-02-01)"], NOW)
    assert "### 가 · 열린" in text and "### 나 · 외부 · 승인자가 체크" in text and "### 다 · Slack 을 쓰지 않음 · 승인자가 체크" in text
    assert "- 승인을 기다리는 회의: 기다림" in text and "- 사람 손이 필요한 회의: 막힘" in text
