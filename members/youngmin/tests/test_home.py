"""홈 탭 시험: 승인자가 봇의 홈 탭을 열어 사람별 현황을 보고, 거기 그려진 버튼을 눌러 알리면 누구에게 무엇이 가는지 본다. (네트워크 없음)"""
import json
import sqlite3
import time

import pytest
from slack_sdk.models.blocks import Block

from meeting_note_agent import slack_door, slack_view as view
from meeting_note_agent.board import Board, by_person, recent
from meeting_note_agent.config import MEMBER_DIR

import test_nudge
from test_board import NOW, meeting, task
from test_followup import PEOPLE
from test_nudge import OTHER, TEAM
from test_slack import BOSS, CHANNEL, DEPUTY, MEMBER


class World(test_nudge.World):
    """현황판이 있는 봇과, 그 봇의 홈 탭을 여는 사람들."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        self.stage.board = Board(self.stage.service, CHANNEL, now=lambda: self.now)
        self.follow.show = self.stage.board.draw
        self.stage.approvers = {BOSS, DEPUTY}

    def home(self, user=BOSS, tab="home"):
        """홈 탭을 연다. 그 사람에게 보이는 글과 버튼들을 돌려준다."""
        self.events += 1
        event = {"type": "app_home_opened", "user": user, "channel": "D1", "tab": tab, "event_ts": "1.0"}
        self.send({"type": "event_callback", "event_id": f"Home{self.events}", "event": event})
        return self.seen(user)

    def seen(self, user=BOSS):
        views = [a["view"] for a in self.slack.calls("views.publish") if a["user_id"] == user]
        return shown(views[-1]) if views else None

    def got(self, since=0):
        """새로 간 DM: (받은 사람, 거기 실린 할 일들)."""
        return [(m["channel"], [b["options"][0]["text"]["text"] for b in self.boxes(m)]) for m in self.dm.sent[since:]]


def shown(home):
    """(글 전부, 버튼 값 → 버튼 이름)."""
    buttons = {b["accessory"]["value"]: b["accessory"]["text"]["text"] for b in home["blocks"] if "accessory" in b}
    return "\n".join(b["text"]["text"] if "text" in b else b["elements"][0]["text"] for b in home["blocks"] if b["type"] != "divider"), buttons


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_approver_sees_everyone_and_tells_one_person_with_one_press(world):
    text, buttons = world.home()
    assert "전체 *3건 중 0건 완료*\n⬜⬜⬜ 0%" in text and f"`홍나래` <@{MEMBER}> · *1건 중 0건 완료*\n⬜ 0%\n• 견적 받기 · 기한 2027-03-02 (화)" in text and "02-23 14:00 에 읽은 현황" in text
    #: 봇이 알릴 수 없는 사람에게는 버튼 대신 어떻게 할지가 보인다.
    assert buttons == {"all": "모두에게 알리기 (1명)", MEMBER: "알리기"}
    assert "`구본혁` · 외부 · *1건 중 0건 완료*" in text and text.count("직접 전해 주세요") == 1 and "담당자 없음 · *1건 중 0건 완료*" in text and "담당자를 정해 주세요" in text
    assert "현황판에서" not in text
    before = len(world.dm.sent)
    world.click("urge", MEMBER)
    assert world.got(before) == [(MEMBER, ["견적 받기"])] and f"<@{BOSS}> 님이 다시 알렸습니다" in str(world.dm.sent[-1]["blocks"])
    text, buttons = world.seen()
    assert "✅ 1명에게 알렸습니다" in text and "🔔 오늘 14:00 에 알렸습니다" in text and buttons == {}
    #: 다시 열면 결과는 사라지고 알린 시각은 남는다.
    text, _ = world.home()
    assert "1명에게" not in text and "🔔 오늘 14:00" in text


def test_everyone_gets_one_message_for_all_meetings(world):
    world.another(TEAM, "둘째 회의")
    text, buttons = world.home()
    assert buttons == {"all": "모두에게 알리기 (2명)", MEMBER: "알리기", OTHER: "알리기"} and f"<@{MEMBER}> · *2건 중 0건 완료*" in text
    before, notes = len(world.dm.sent), []
    note = world.store.note
    world.store.note = lambda run_id, event, **facts: (notes.append((run_id, event, facts.get("result"))), note(run_id, event, **facts))
    world.click("urge", "all")
    #: 두 회의의 일이 사람마다 한 통에 모인다. 승인자가 챙기는 일은 아무에게도 가지 않는다.
    assert sorted(world.got(before)) == [(MEMBER, ["견적 받기", "견적 받기"]), (OTHER, ["설문 올리기"])] and "✅ 2명에게 알렸습니다" in world.seen()[0]
    #: 감사 기록에는 회의마다 한 줄씩 남는다: 첫 회의는 한 사람, 둘째 회의는 두 사람.
    first, second = [r["run_id"] for r in world.store.runs_in("SUCCEEDED")]
    assert sorted(r for r, event, result in notes if (event, result) == ("nudge", "sent")) == sorted([first, second, second])


def test_numbers_are_the_same_as_the_board(world):
    world.press(world.box(MEMBER), MEMBER)
    text, buttons = world.home()
    assert "전체 *3건 중 1건 완료*\n🟩⬜⬜ 33%" in text and f"<@{MEMBER}> · *1건 중 1건 완료*\n🟩 100%\n✅ 모두 끝냈습니다." in text and buttons == {}
    assert "|**홍나래**|1건 중 **1건**|🟩 100%|" in world.dm.canvas and "현황 · 33% 완료" in world.dm.canvas
    world.now += test_nudge.timedelta(days=2)
    assert "* · 기한 지남 1건\n🟩⬜🟥 33%" in world.home()[0] and "• 설문 올리기 · 기한 2027-02-24 (수) · *지남*" in world.seen()[0]


def test_one_task_is_told_once_a_day_from_either_screen(world):
    world.nudge()
    text, buttons = world.home()
    assert "🔔 오늘 14:00 에 알렸습니다" in text and buttons == {}
    #: 같은 날 새 회의가 등록되면 그 일만 간다.
    world.another(PEOPLE, "둘째 회의")
    before = len(world.dm.sent)
    assert world.home()[1] == {"all": "모두에게 알리기 (1명)", MEMBER: "알리기"} and "🔔 오늘 14:00" in world.seen()[0]
    world.click("urge", MEMBER)
    assert world.got(before) == [(MEMBER, ["견적 받기"])] and "둘째 회의" in str(world.dm.sent[-1]["blocks"]) and "봄 워크숍" not in str(world.dm.sent[-1]["blocks"])
    #: 홈 탭에서 알린 날에는 DM 의 [다시 알리기] 도 보내지 않는다. 다음 날은 두 회의의 일을 한 통에 다시 보낼 수 있다.
    second = [m for m in world.dm.sent if m["channel"] == BOSS][1]
    world.click("nudge", world.buttons(second)[0]["value"])
    assert "오늘 이미 다시 알렸습니다" in world.slack.said() and len(world.dm.sent) == before + 1
    world.now += test_nudge.timedelta(days=1)
    world.home()
    world.click("urge", MEMBER)
    assert world.got(before + 1) == [(MEMBER, ["견적 받기", "견적 받기"])]
    #: 홈 탭에서 알린 것도 그 회의의 승인자가 받은 DM 에 보인다.
    world.press(world.boxes(world.dm.sent[-1])[0], MEMBER)
    assert "02-24 14:00 에 다시 알림" in str([m["blocks"] for m in world.dm.redrawn if m["ts"] == f"{world.dm.sent.index(second) + 1}.0"][-1])


def test_what_changed_since_opening_is_not_sent(world):
    world.home()
    world.press(world.box(MEMBER), MEMBER)
    before = len(world.dm.sent)
    for value in (MEMBER, "all", "U_NOBODY"):
        world.click("urge", value)
        assert len(world.dm.sent) == before and "새로 알릴 일이 없습니다" in world.seen()[0]


def test_only_approvers_see_the_team(world):
    text, buttons = world.home(MEMBER)
    assert f"<#{CHANNEL}> 의 현황판" in text and buttons == {} and "견적" not in text and "건 중" not in text
    #: 명단에서 빠진 사람이 전에 그려진 버튼을 눌러도 가지 않는다.
    before = len(world.dm.sent)
    for who in (MEMBER, "U_LEFT"):
        world.click("urge", "all", user=who)
        assert len(world.dm.sent) == before and world.seen(who)[1] == {}
    #: 이 회의를 승인하지 않은 승인자도 볼 수 있고 알릴 수 있다. 누가 알렸는지는 누른 사람으로 적힌다.
    assert world.home(DEPUTY)[1] == {"all": "모두에게 알리기 (1명)", MEMBER: "알리기"}
    world.click("urge", "all", user=DEPUTY)
    assert f"<@{DEPUTY}> 님이 다시 알렸습니다" in str(world.dm.sent[-1]["blocks"])


def test_opening_the_messages_tab_draws_nothing(world):
    assert world.home(tab="messages") is None


def test_practice_bot_has_nothing_to_show(world):
    world.stage.board = None
    assert "연습(--dry)" in world.home()[0] and world.seen()[1] == {}
    before, drawn = len(world.dm.sent), len(world.slack.calls("views.publish"))
    world.click("urge", "all")
    assert len(world.dm.sent) == before and len(world.slack.calls("views.publish")) == drawn + 1


def test_reminders_the_bot_sent_by_itself_do_not_take_the_button_away(world):
    #: 60일 알림이나 [고치기] 의 알림이 오늘 갔어도 승인자는 오늘 다시 알릴 수 있다. 하루 한 번은 사람이 누른 것끼리만 센다.
    world.store.begin_reminder(MEMBER, [world.box(MEMBER)["options"][0]["value"]])
    text, buttons = world.home()
    assert MEMBER in buttons and "🔔" not in text
    before = len(world.dm.sent)
    world.click("urge", MEMBER)
    assert world.got(before) == [(MEMBER, ["견적 받기"])]


def test_split_messages_report_the_part_that_did_not_go(world, monkeypatch):
    #: 남은 일이 20건을 넘으면 여러 통으로 나뉜다. 한 통이라도 가지 않았으면 갔다고 말하지 않는다.
    keys = [f"{world.run_id}:task:{n}" for n in range(1, 42)]
    for parts, result in ((["sent", "failed", "sent"], "failed"), (["sent", "sent", "unsure"], "unsure"), (["today", "sent", "sent"], "today"), (["sent"] * 3, "sent")):
        each = iter(parts)
        monkeypatch.setattr(world.follow, "_remind", lambda *args: next(each))
        assert world.follow.urge(MEMBER, keys, BOSS) == result


def test_one_failure_does_not_stop_the_others(world, monkeypatch):
    world.another(TEAM, "둘째 회의")
    real, before = world.dm.chat_postMessage, len(world.dm.sent)

    def post(**args):
        world.dm.error = blocked if args["channel"] == MEMBER else None
        return real(**args)

    monkeypatch.setattr(world.dm, "chat_postMessage", post)
    blocked = "account_inactive"
    world.click("urge", "all")
    text, buttons = world.seen()
    #: 거절당한 사람만 다시 누를 수 있다.
    assert "✅ 1명에게 알렸습니다" in text and f"⚠️ <@{MEMBER}> · Slack 이 받지 않아" in text and buttons == {"all": "모두에게 알리기 (1명)", MEMBER: "알리기"}
    #: 갔는지 모르는 사람에게는 오늘 다시 보내지 않는다 (D-045).
    blocked = TimeoutError()
    world.click("urge", MEMBER)
    text, buttons = world.seen()
    assert "갔는지 확인하지 못했습니다" in text and "⚠️ 오늘 14:00 에 보냈지만" in text and buttons == {}
    assert sorted(to for to, _ in world.got(before)) == [MEMBER, MEMBER, OTHER]


def test_broken_store_is_told_and_the_rest_still_go(world, monkeypatch):
    world.another(TEAM, "둘째 회의")
    begin, before = world.store.begin_reminder, len(world.dm.sent)

    def broken(user, *args):
        if user == MEMBER:
            raise sqlite3.OperationalError("disk I/O error")
        return begin(user, *args)

    monkeypatch.setattr(world.store, "begin_reminder", broken)
    world.click("urge", "all")
    assert f"⚠️ <@{MEMBER}> · 다시 알리지 못했습니다" in world.seen()[0] and [to for to, _ in world.got(before)] == [OTHER]


def test_screen_moves_while_telling(world, monkeypatch):
    monkeypatch.setattr(slack_door, "_BEAT", 0.01)
    world.another(TEAM, "둘째 회의")
    real, during = world.dm.chat_postMessage, []

    def slow(**args):
        #: 한 사람에게 보내는 동안 화면이 두 번은 움직인다.
        since, end = len(world.slack.calls("views.publish")), time.monotonic() + 5
        while len(world.slack.calls("views.publish")) < since + 2:
            assert time.monotonic() < end, "홈 탭이 움직이지 않음"
            time.sleep(0.002)
        during.append(world.seen())
        return real(**args)

    monkeypatch.setattr(world.dm, "chat_postMessage", slow)
    world.click("urge", "all")
    first, second = during
    assert "남은 일을 알리는 중입니다" in first[0] and "2건 가운데 0건" in first[0] and "2건 가운데 1건" in second[0]
    #: 보내는 동안에는 버튼이 없고, 이미 간 사람과 가고 있는 사람이 갈려 보인다.
    assert first[1] == second[1] == {} and "⏳ 알리는 중입니다." in first[0] and "🔔 오늘 14:00" not in first[0] and "🔔 오늘 14:00" in second[0]
    #: 결과는 다 보낸 뒤에만 말한다.
    assert not any(words in first[0] + second[0] for words in ("명에게 알렸습니다", "새로 알릴 일이 없습니다"))
    assert "중입니다" not in world.seen()[0] and "✅ 2명에게 알렸습니다" in world.seen()[0]


def test_tasks_the_approver_checks_are_not_sent_to_the_member(world):
    #: 구본혁은 첫 회의에서 외부였고 둘째 회의에서 채널 참여자와 이어졌다. 현황은 한 사람으로 세지만, 첫 회의의 일은 승인자가 체크한다.
    world.another(TEAM, "둘째 회의")
    before = len(world.dm.sent)
    assert f"<@{OTHER}> · *2건 중 0건 완료*" in world.home()[0]
    world.click("urge", OTHER)
    assert world.got(before) == [(OTHER, ["설문 올리기"])] and "봄 워크숍" not in str(world.dm.sent[-1]["blocks"])


def test_my_own_tasks_are_not_told_to_me(world):
    world.another(PEOPLE.replace(MEMBER, BOSS), "둘째 회의")
    text, buttons = world.home()
    assert BOSS not in buttons and f"<@{BOSS}> · *2건 중 0건 완료*" in text and "내가 맡은 일입니다" in text
    assert BOSS in world.home(DEPUTY)[1]


def test_the_three_most_urgent_tasks_are_listed():
    tasks = [task("나중에 할 일", due="2027-04-01"), task("기한 없는 일"), task("지난 일", due="2027-02-01"), task("이번 주 일", due="2027-03-05")]

    def rows(*tasks):
        people = by_person(recent([meeting(*({**t, "key": "r:task:1", "checker": MEMBER} for t in tasks), contacts={"홍나래": MEMBER})], NOW.date()))
        [mine] = [b["text"]["text"] for b in view.home(people, {}, {}, BOSS, "03-01 09:30") if b["type"] == "section" and b["text"]["text"].startswith(f"`홍나래` <@{MEMBER}>")]
        return mine.split("\n")[2:-1]

    assert rows(*tasks) == ["• 지난 일 · 기한 2027-02-01 (월) · *지남*", "• 이번 주 일 · 기한 2027-03-05 (금)", "• 나중에 할 일 · 기한 2027-04-01 (목)", "외 1건"]
    #: 꼭 셋이면 "외 0건" 이라고 적지 않는다.
    assert len(rows(*tasks[:3])) == 3 and "외" not in str(rows(*tasks[:3]))


def test_big_teams_fit_and_nobody_is_called():
    bad = "<!channel> `일` & <@U0MEMBER1> " * 9
    many = [task(bad, owner=f"<!here>`{n}", due="2027-02-01") for n in range(80)] + [task(bad, owner="홍나래") for _ in range(90)] + [task(bad, owner=None)]
    for t in many:
        t |= {"key": "r:task:1", "checker": MEMBER}
    people = by_person(recent([meeting(*many, contacts={"홍나래": MEMBER})], NOW.date()))
    blocks = view.home(people, {MEMBER: ["k"]}, {}, BOSS, "03-01 09:30", said="가")
    assert len(blocks) <= 100
    for block in Block.parse_all(blocks):
        block.validate_json()
    texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert max(map(len, texts)) <= 3000 and not any("<!" in t for t in texts) and "외 12명은 채널의 현황판에서" in json.dumps(blocks, ensure_ascii=False)
    assert sum("건 완료*" in t for t in texts) == view.MAX_HOME + 1
    #: 급한 셋만 보이고 나머지는 수로 적는다. 네모가 너무 많으면 수만 남는다.
    [mine] = [t for t in texts if t.startswith(f"`홍나래` <@{MEMBER}>")]
    assert mine.count("• ") == 3 and "⬜" not in mine and "외 87건" in mine and "*90건 중 0건 완료*" in mine


def test_an_empty_home_says_so():
    assert "할 일이 없습니다" in str(view.home([], {}, {}, BOSS, "03-01 09:30"))


def test_the_app_is_set_up_for_the_home_tab():
    #: 둘 가운데 하나라도 빠지면 탭이 보이지 않거나, 열어도 아무것도 오지 않는다. 고친 뒤에는 앱에 다시 붙여 넣어야 한다 (docs/SLACK.md 1절).
    manifest = (MEMBER_DIR / "slack-manifest.yaml").read_text()
    assert "home_tab_enabled: true" in manifest and "- app_home_opened" in manifest
