"""현황판 시험: 등록하고 체크한 것이 채널 캔버스에 어떻게 쓰이는지, 캔버스가 막혀도 나머지가 도는지 본다. (네트워크 없음)"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse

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
    assert "## 봄 워크숍 준비 회의 · 2027-02-23\n🟩" not in world.dm.canvas and "⬜⬜🟥 3건 가운데 0건 완료" in world.dm.canvas
    assert "|**홍나래**|1건 중 **0건**|⬜ **견적 받기** · 2027-03-02 (화)|\n" in world.dm.canvas
    assert "|**구본혁** (외부)|1건 중 **0건**|🟥 0%|🟥 1건|" in world.dm.canvas and "- 🟥 **설문 올리기** · 2027-02-24 (수) · 5일 지남 · **구본혁** (외부) · 봄 워크숍 준비 회의" in world.dm.canvas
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
    assert order == ["캔버스", "Notion"] and "|🟩 견적 받기 · " in world.dm.canvas and "|**홍나래**|1건 중 **1건**|🟩 100%|0건|" in world.dm.canvas
    world.press(world.box(MEMBER), MEMBER, on=False)
    assert "|⬜ **견적 받기**" in world.dm.canvas and "🟩 견적" not in world.dm.canvas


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
    assert "설문 올리기" not in world.dm.canvas and "할 일이 없습니다" in world.dm.canvas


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
    assert "missing_scope. 앱에 canvases:write 권한이 없다" in caplog.text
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


def test_the_whole_page():
    text = page([
        meeting(task("견적 받기", due="2027-03-02"), task("설문 올리기", "구본혁", due="2027-02-24"), task("장소 예약", done="2027-02-26"), decisions=["장소는 강릉"], contacts={"홍나래": MEMBER, "구본혁": "외부"}),
    ], ["둘째 회의 (2027-02-28)"], ["막힌 회의 (2027-02-01)"], NOW)
    assert text == """\
2027-03-01 09:30 갱신 · 봇이 쓰는 글이라 여기서 고치면 다음 갱신 때 사라집니다 · 끝난 일은 각자 받은 DM 에서 체크합니다

# ✅ 결정 1건
- **장소는 강릉** · 워크숍 (2027-02-23)

---

# 📊 할 일 현황 · 33% 완료
최근 30일의 회의와, 더 오래됐어도 남은 일이 있는 회의의 할 일입니다.

|전체 할 일|완료|남은 일|기한 지남|
|---|---|---|---|
|**3건**|**1건**|**2건**|**🟥 1건**|

🟩⬜🟥

네모 하나가 할 일 하나입니다. 🟩 완료 · ⬜ 남은 일 · 🟥 기한 지남

## 사람별 현황
맡은 일이 많은 사람부터입니다. 외부이거나 Slack 을 쓰지 않는 사람의 일은 승인자가 대신 체크합니다.

|담당자|완료|진행|기한 지남|
|---|---|---|---|
|**홍나래**|2건 중 **1건**|🟩⬜ 50%|0건|
|**구본혁** (외부)|1건 중 **0건**|🟥 0%|🟥 1건|

🔔 승인자는 Slack 에서 이 봇을 열어, 홈 탭의 버튼 하나로 남은 일을 알릴 수 있습니다.

## 🟥 기한이 지난 일 1건
- 🟥 **설문 올리기** · 2027-02-24 (수) · 5일 지남 · **구본혁** (외부) · 워크숍

## ⚠️ 확인이 필요한 회의 2건
- 승인을 기다리는 회의: 둘째 회의 (2027-02-28)
- 사람 손이 필요한 회의: 막힌 회의 (2027-02-01)

---

# 🗂 회의별

## 워크숍 · 2027-02-23
🟩⬜🟥 3건 가운데 1건 완료

### 결정
- 장소는 강릉

### 사람별 할 일

|담당자|완료|할 일|
|---|---|---|
|**구본혁** (외부)|1건 중 **0건**|🟥 **설문 올리기** · 2027-02-24 (수) · 5일 지남|
|**홍나래**|2건 중 **1건**|⬜ **견적 받기** · 2027-03-02 (화)<br>🟩 장소 예약 · 02-26 완료|
"""


def test_an_empty_board_says_so():
    text = page([], [], [], NOW)
    assert "# ✅ 결정 0건\n최근 30일의 결정이 없습니다." in text and text.endswith("# 📊 할 일 현황\n할 일이 없습니다.\n")
    #: 결정도 할 일도 없는 회의도 이름은 남는다.
    assert page([meeting()], [], [], NOW).endswith("## 워크숍 · 2027-02-23\n\n### 결정\n없습니다.\n\n### 사람별 할 일\n없습니다.\n")


def test_which_meetings_are_shown():
    text = page([
        meeting(task("남은 일"), task("같은 회의의 끝난 일", done="2026-06-02"), title="오래됐지만 남은 일이 있는 회의", on="2026-06-01", decisions=["여름의 결정"]),
        meeting(task("다 한 일", done="2027-02-28"), title="다 끝난 옛 회의", on="2027-01-29", decisions=["옛 결정"]),
        meeting(task("다 했지만 최근", done="2027-01-31"), title="한 달 전 회의", on="2027-01-30", decisions=["경계의 결정"]),
        meeting(title="오늘 회의", on="2027-03-01"),
        meeting(title="오늘 두 번째 회의", on="2027-03-01"),
    ], [], [], NOW)
    top, rest = text.split("# 📊")
    #: 맨 위의 결정은 최근 30일의 것만이고, 그보다 오래된 회의의 결정은 그 회의 아래에만 있다.
    assert "결정 1건" in top and "경계의 결정" in top and "여름의 결정" not in top and "- 여름의 결정" in rest and "옛" not in text
    #: 새 회의가 위에 온다.
    assert text.index("## 오늘 두 번째") < text.index("## 오늘 회의") < text.index("## 한 달 전 회의") < text.index("## 오래됐지만")
    #: 전체 수는 실린 회의의 할 일을 모두 더한 것이다. 완료한 지 오래된 일도 회의와 함께 남는다.
    #: 66.7% 를 67% 로 올리지 않는다.
    assert "|**3건**|**2건**|**1건**|**0건**|" in text and "현황 · 66% 완료" in text and "🟩 같은 회의의 끝난 일 · 06-02 완료|" in text
    #: 기한이 없는 일은 지났는지 알 수 없다. 0건이라고만 하지 않고 몇 건이 그런지 적는다.
    assert "|⬜ **남은 일** · 기한 없음<br>" in text and "## 기한이 지난 일 0건\n없습니다.\n\n남은 일 1건 가운데 1건은 기한이 없어 여기에 나오지 않습니다." in text


def test_late_means_past_the_day():
    text = page([meeting(task("오늘까지", due="2027-03-01"), task("어제까지", due="2027-02-28"), task("그제까지", due="2027-02-27"), task("늦었지만 끝낸 일", due="2027-02-20", done="2027-02-28"), task("언제든"), contacts={"홍나래": MEMBER})], [], [], NOW)
    late = text.split("## 🟥 기한이 지난 일 2건\n")[1].split("\n\n")[0].splitlines()
    #: 기한 당일은 지난 것이 아니고, 끝낸 일은 늦게 끝냈어도 지난 것이 아니다. 오래된 것이 위에 온다.
    assert [line.split("**")[1] for line in late] == ["그제까지", "어제까지"] and "1일 지남" in late[1]
    #: 회의 아래에서는 급한 것부터, 기한이 없는 일은 있는 일 다음에, 끝난 일은 맨 뒤에 온다.
    mine = text.split("|담당자|완료|할 일|\n|---|---|---|\n|**홍나래**|5건 중 **1건**|")[1].split("<br>")
    assert [line[0] for line in mine] == ["🟥", "🟥", "⬜", "⬜", "🟩"] and "그제까지" in mine[0] and "언제든" in mine[3]


def test_who_has_the_most_comes_first():
    text = page([
        meeting(task(owner="가"), task(owner="나"), task(owner="나", done="2027-02-28"), task(owner=None), task(owner=None), task(owner=None), contacts={"가": MEMBER, "나": MEMBER + "2"}),
        meeting(task(owner="다"), task(owner="다"), task(owner="라", due="2027-02-01"), title="둘째", contacts={"다": "W0MEMBER3"}),
    ], [], [], NOW)
    rows = [line for line in text.split("## 사람별 현황")[1].split("기한이 지난 일")[0].splitlines() if line.startswith("|**")]
    #: 맡은 일이 같으면 남은 일이 많은 사람이 먼저다. 담당자가 없는 일은 많아도 맨 뒤다.
    assert rows[:3] == ["|**다**|2건 중 **0건**|⬜⬜ 0%|0건|", "|**나**|2건 중 **1건**|🟩⬜ 50%|0건|", "|**가**|1건 중 **0건**|⬜ 0%|0건|"]
    assert rows[3:] == ["|**라** (Slack 안 씀)|1건 중 **0건**|🟥 0%|🟥 1건|", "|**담당자 없음**|3건 중 **0건**|⬜⬜⬜ 0%|0건|"]
    #: 회의 아래에서는 이름 순이고 담당자가 없는 일은 역시 맨 뒤다.
    assert [line.split("**")[1] for line in text.split("## 워크숍 ·")[1].split("## 둘째")[0].splitlines() if line.startswith("|**")] == ["가", "나", "담당자 없음"]


def test_one_member_with_two_names_is_one_person():
    #: 전사본에서는 홍나래, 녹음에서는 Slack 이름 Narae 로 적힌 같은 사람. 따로 세면 누가 많이 맡았는지 틀린다.
    text = page([
        meeting(task(), task(owner="구본혁"), on="2027-02-20", contacts={"홍나래": MEMBER, "구본혁": "외부"}),
        meeting(task(owner="Narae"), task(owner="구본혁"), title="녹음 회의", on="2027-02-25", contacts={"Narae": MEMBER}),
    ], [], [], NOW)
    assert "|**Narae / 홍나래**|2건 중 **0건**|⬜⬜ 0%|0건|" in text and "|**홍나래**|1건 중 **0건**|⬜" in text and "|**Narae**|1건 중 **0건**|⬜" in text
    #: Slack 멤버가 아닌 사람은 이름이 같으면 한 사람이다.
    assert text.count("|**구본혁** (외부)|2건 중 **0건**|⬜⬜ 0%|") == 1 and "|**구본혁** (Slack 안 씀)|1건 중 **0건**|⬜" in text


def test_the_latest_link_wins():
    #: 전에는 외부로 적은 사람이 채널에 들어와 다음 회의에서 이어졌다. 이제 본인이 체크하므로 한 사람으로 세고 표시를 떼어 낸다.
    old, new = meeting(task(), on="2027-02-20", contacts={"홍나래": "외부"}), meeting(task(), on="2027-02-25", contacts={"홍나래": MEMBER})
    for meetings in ([old, new], [new, old]):
        assert "|**홍나래**|2건 중 **0건**|⬜⬜ 0%|0건|" in page(meetings, [], [], NOW)


def test_the_table_stays_under_the_limit():
    #: 캔버스의 표는 300칸을 넘으면 받지 않는다. 넘치면 현황판이 통째로 멈춘다.
    text = page([meeting(*(task(owner=f"사람{n:03}") for n in range(75)))], [], [], NOW)
    rows = [line for line in text.split("## 사람별 현황")[1].split("기한이 지난 일")[0].splitlines() if line.startswith("|")]
    assert len(rows) * 4 <= 300 and "그 밖에 5명이 더 있습니다. 회의별 목록에서 봅니다." in text and "그 밖에" not in page([meeting(*(task(owner=f"사람{n:03}") for n in range(70)))], [], [], NOW)


def test_long_titles_are_cut_only_where_they_repeat():
    title = "가" * 30
    text = page([meeting(task(due="2027-02-01"), title=title, decisions=["정함"])], [], [], NOW)
    assert f"- **정함** · {'가' * 23}… (2027-02-23)" in text and f"· {'가' * 23}…\n" in text and f"## {title} · 2027-02-23" in text
    assert f"· {'가' * 24} (" in page([meeting(title="가" * 24, decisions=["정함"])], [], [], NOW)


def test_words_from_the_transcript_stay_words():
    bad = "![](@U0MEMBER1) <@U0MEMBER1> <!channel>\n# [여기](https://evil.example) **굵게** `코드` | 칸"
    text = page([meeting(task(bad, owner=bad, due="2027-02-01"), title=bad, decisions=[bad])], [bad and "기다림"], [], NOW)
    #: 우리가 쓴 굵은 표시와 표 말고는 markdown 이 뜻을 갖는 글자가 남지 않는다.
    assert not set("<>[]`~\\") & set(text) and "＊＊굵게＊＊" in text and "비밀 근거" not in text
    assert [line[:3] for line in text.splitlines() if line.startswith("# ")] == ["# ✅", "# 📊", "# 🗂"]
    #: 표의 칸 수도 그대로다. 현황은 4칸, 회의별은 3칸이다.
    assert {line.count("|") for line in text.splitlines() if "|" in line} == {5, 4}


def test_what_slack_says_about_the_line_is_logged(world, caplog):
    #: 캔버스가 글을 받지 않으면 몇째 줄이 왜 틀렸는지를 detail 로 알려 준다. 그것이 없으면 고칠 수 없다.
    world.board.draw()
    answer = {"ok": False, "error": "canvas_editing_failed", "detail": "'content' error: line 28: Unsupported block type"}
    def refuse(**args):
        raise SlackApiError("x", SlackResponse(client=None, http_verb="POST", api_url="", req_args={}, data=answer, headers={}, status_code=200))
    world.dm.canvases_edit = refuse
    world.board.draw()
    assert "canvas_editing_failed 'content' error: line 28: Unsupported block type" in caplog.text
