"""현황에서 빼기 시험: 뺀 회의가 현황판 · 홈 탭 · 알림에서 함께 빠지고, 기록은 남고, 되돌릴 수 있는지 본다. (네트워크 없음)"""
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from meeting_note_agent import config, hide
from meeting_note_agent.store import Store

import test_home
from test_nudge import OTHER, TEAM
from test_slack import BOSS, MEMBER


@pytest.fixture
def world(tmp_path, monkeypatch):
    """회의 둘을 등록한 봇. 둘째는 한 시간 뒤에 접수했다."""
    world = test_home.World(tmp_path, monkeypatch)
    world.now += test_home.test_nudge.timedelta(hours=1)
    world.another(TEAM, "둘째 회의")
    world.first, world.second = [r["run_id"] for r in world.store.runs_in("SUCCEEDED")]
    monkeypatch.setattr(config, "DB_PATH", world.store.path)

    def run(*args):
        monkeypatch.setattr("sys.argv", ["hide", *args])
        hide.main()
    world.hide = run
    return world


def draw(world):
    world.stage.board.draw()
    return world.dm.canvas


def test_hidden_meeting_leaves_every_screen_but_not_the_records(world, capsys):
    names, before = world.store.known_names(), world.store.ledger(world.first)
    assert "봄 워크숍" in draw(world) and "전체 *6건" in world.home()[0]
    world.hide("--before", "2027-02-23 14:30")
    out = capsys.readouterr().out
    assert f"뺌    {world.first}" in out and f"보임  {world.second}" in out and "1건을 뺐습니다" in out
    assert "봄 워크숍" not in draw(world) and "둘째 회의" in world.dm.canvas
    text, buttons = world.home()
    assert "전체 *3건 중 0건" in text and buttons["all"] == "모두에게 알리기 (2명)"
    #: 홈 탭의 알리기에는 남은 회의의 일만 실린다.
    sent = len(world.dm.sent)
    world.click("urge", "all")
    assert sorted(world.got(sent)) == [(MEMBER, ["견적 받기"]), (OTHER, ["설문 올리기"])] and "봄 워크숍" not in str(world.dm.sent[sent:])
    #: 이름 목록과 등록 기록은 그대로다.
    assert world.store.known_names() == names and world.store.ledger(world.first) == before


def test_sixty_day_reminder_skips_it(world):
    world.store.hide(world.first)
    renewed = world.renewed(days=61)
    assert renewed and "둘째 회의" in str(renewed) and "봄 워크숍" not in str(renewed)


def test_buttons_in_old_messages_do_nothing(world):
    old = next(m for m in world.dm.sent if m["channel"] == MEMBER)
    world.store.hide(world.first)
    sent, pages = len(world.dm.sent), str(world.net.pages)
    world.press(world.boxes(old)[0], MEMBER)
    assert "현황에서 뺀 회의" in world.slack.said() and world.store.checks(world.first) == {}
    world.nudge()
    key = f"{world.first}:task:1"
    assert world.follow.nudge(key, BOSS) == "gone" and world.follow.changeable(world.first, BOSS) == "gone"
    assert len(world.dm.sent) == sent and str(world.net.pages) == pages


def test_waiting_copies_are_not_sent_to_deleted_pages(world):
    #: Notion 에 옮기지 못한 체크가 남은 채로 뺐다. 되돌리면 그때 다시 옮긴다.
    world.store.check(world.first, f"{world.first}:task:1", MEMBER, True)
    assert [r["run_id"] for r in world.store.uncopied()] == [world.first]
    world.store.hide(world.first)
    assert world.store.uncopied() == [] and world.store.pending("copied_at") == []
    world.store.hide(world.first, False)
    assert [r["run_id"] for r in world.store.uncopied()] == [world.first]


def test_message_that_mixes_meetings_drops_only_the_hidden_one(world):
    sent = len(world.dm.sent)
    world.home()
    world.click("urge", MEMBER)
    mixed = world.dm.sent[sent]
    assert "봄 워크숍" in str(mixed["blocks"]) and "둘째 회의" in str(mixed["blocks"])
    world.store.hide(world.first)
    [box] = [b for b in world.boxes(mixed) if world.second in b["action_id"]]
    world.press(box, MEMBER)
    redrawn = [m for m in world.dm.redrawn if m["ts"] == f"{sent + 1}.0"][-1]
    assert "봄 워크숍" not in str(redrawn["blocks"]) and "둘째 회의" in str(redrawn["blocks"])


def test_undo_and_wrong_ids(world, capsys):
    world.hide(world.first)
    world.hide("--undo", world.first)
    assert "봄 워크숍" in draw(world)
    capsys.readouterr()
    world.hide(world.first, "r_없음")
    out = capsys.readouterr().out
    assert "1건을 뺐습니다" in out and "그대로 둠: r_없음" in out
    for wrong in (("--undo",), ("--undo", "--before", "2027-01-01"), (world.first, "--before", "2027-01-01")):
        with pytest.raises(SystemExit):
            world.hide(*wrong)


def test_board_is_empty_when_all_are_hidden_and_waiting_ones_stay(world):
    world.content += b"\n[U98] \xec\x84\x9c\xec\xa0\x95\xec\x9a\xb0: \xeb\x81\x9d"
    world.stage.script, world.stage.run_id = world.content.decode(), None
    world.upload()
    world.accept(people=TEAM, title="셋째 회의", date={"selected_date": "2027-02-25"})
    [waiting] = [r["run_id"] for r in world.store.runs_in("WAITING_APPROVAL")]
    assert not world.store.hide(waiting)
    world.store.hide(world.first), world.store.hide(world.second)
    assert "셋째 회의" in draw(world) and "둘째 회의" not in world.dm.canvas


def test_storage_made_before_this_gets_the_new_column(world):
    with closing(sqlite3.connect(world.store.path)) as db, db:
        db.execute("ALTER TABLE runs DROP COLUMN hidden_at")
    assert [r["run_id"] for r in Store(world.store.path).runs_in("SUCCEEDED")] == [world.first, world.second]
