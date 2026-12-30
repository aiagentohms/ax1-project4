"""팀 진행 확인과 다시 알리기 시험: 승인자의 DM 에 그려진 버튼을 눌러 새 DM 이 가는지, 60일이 지난 일을 봇이 다시 알리는지 본다. (네트워크 없음)"""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from itertools import count

import pytest
from slack_sdk.models.blocks import Block

from meeting_note_agent import slack_view as view, store as store_module

import test_followup
from test_followup import PEOPLE
from test_slack import BOSS, DEPUTY, MEMBER

OTHER = "U0MEMBER2"

#: 담당자 둘이 모두 자기 DM 에서 체크하고, 담당자 없는 일이 하나 있다.
TEAM = PEOPLE.replace("프로그램 / 외부", f"프로그램 / {OTHER}")


class World(test_followup.World):
    """시계를 돌릴 수 있는 봇. 저장소가 적는 시각과 봇이 보는 시각이 같은 시계다."""

    def __init__(self, tmp_path, monkeypatch):
        self.now = datetime(2027, 2, 23, 14, 0).astimezone()
        monkeypatch.setattr(store_module, "_now", lambda: self.now.isoformat(timespec="seconds"))
        super().__init__(tmp_path)
        self.follow = self.stage.followup
        self.follow.now = lambda: self.now

    def another(self, people, title):
        """회의 하나를 더 등록한다."""
        self.content += "\n[U99] 서정우: 추가".encode()
        #: 실행기는 정해 둔 전사본 하나만 받는다. 이 회의를 새로 정해 준다.
        self.stage.script, self.stage.run_id = self.content.decode(), None
        self.upload()
        assert self.accept(people=people, title=title, date={"selected_date": "2027-02-24"}) == {}
        self.click("approve", self.last_button("approve"), checks=(0, 1, 2))

    def buttons(self, message):
        return [b["accessory"] for b in message["blocks"] if b.get("accessory", {}).get("action_id") == "nudge"]

    def handover(self):
        """승인자가 지금 보고 있는 DM."""
        [first] = [m for m in self.dm.sent if m["channel"] == BOSS and "승인한 뒤" in m["text"]]
        return next((m for m in reversed(self.dm.redrawn) if m["ts"] == f"{self.dm.sent.index(first) + 1}.0"), first)

    def nudge(self, user=BOSS, n=0):
        button = self.buttons(self.dm.sent[1])[n]
        self.send({"type": "block_actions", "user": {"id": user}, "trigger_id": "t", "actions": [{**button, "block_id": "b", "action_ts": "1.0"}]})

    def renewed(self, **later):
        """시계를 옮기고 봇의 차례를 한 번 준다. 그때 새로 간 DM 들."""
        self.now += timedelta(**later)
        before = len(self.dm.sent)
        self.follow.renew()
        return self.dm.sent[before:]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_approver_sees_the_team_and_nudges_one_person(world):
    seen = str(world.handover()["blocks"])
    assert "팀 진행 확인 1명" in seen and "`홍나래` · 1건 가운데 0건 완료" in seen and "• 견적 받기 · 기한 2027-03-02 (화)" in seen and f"<@{MEMBER}>" not in seen
    #: 누르면 다시 묻지 않고 바로 간다.
    assert "confirm" not in world.buttons(world.handover())[0]
    #: 진행만 보이는 일이다. 승인자가 대신 체크할 칸은 없다.
    assert world.box(MEMBER)["options"][0]["value"] not in [o["value"] for b in world.boxes(world.handover()) for o in b["options"]]
    world.nudge()
    sent = world.dm.sent[2]
    assert sent["channel"] == MEMBER and f"<@{BOSS}> 님이 다시 알렸습니다" in str(sent["blocks"]) and "아직 열려 있는 일 1건" in str(sent["blocks"]) and "https://notion.example/" in str(sent["blocks"])
    assert "02-23 14:00 에 다시 알림" in str(world.handover()["blocks"])
    #: 새 DM 에서 체크해도 되고, 처음 DM · 승인자의 DM · 새 DM 이 모두 고쳐진다.
    [box] = world.boxes(sent)
    world.dm.redrawn.clear()
    world.press(box, MEMBER)
    assert world.page(box)[0] == {"name": "완료"} and [m["ts"] for m in world.dm.redrawn] == ["1.0", "2.0", "3.0"]
    assert "모두 끝냈습니다" in str(world.dm.redrawn[2]["blocks"]) and world.boxes(world.dm.redrawn[2])[0]["initial_options"]
    #: 남은 일이 없으면 버튼도 없다. 옛 화면에서 눌러도 보내지 않는다.
    assert world.buttons(world.handover()) == [] and "1건 가운데 1건 완료" in str(world.handover()["blocks"])
    world.now += timedelta(days=1)
    world.nudge()
    assert "이미 모두 끝낸 일" in world.slack.said() and len(world.dm.sent) == 3


def test_once_a_day(world):
    world.nudge()
    world.nudge()
    assert len(world.dm.sent) == 3 and "오늘 이미 다시 알렸습니다" in world.slack.said()
    world.now += timedelta(hours=10)
    world.nudge()
    assert len(world.dm.sent) == 4 and "02-24 00:00 에 다시 알림" in str(world.handover()["blocks"])
    #: 정말 동시에 눌러도 하나만 간다. 사람이나 할 일이 다르면 막지 않는다.
    world.now += timedelta(days=1)
    with ThreadPoolExecutor(8) as pool:
        assert sum(n is not None for n in pool.map(lambda _: world.store.begin_reminder(MEMBER, ["k"], world.run_id, BOSS), range(8))) == 1
    assert world.store.begin_reminder(OTHER, ["k"], world.run_id, BOSS) and world.store.begin_reminder(MEMBER, ["other"], world.run_id, BOSS)
    #: 여럿 가운데 하나만 겹쳐도 막는다. 봇이 스스로 보내는 것(회의가 비어 있음)은 막지 않는다.
    assert world.store.begin_reminder(MEMBER, ["new", "k"], "all", BOSS) is None and world.store.begin_reminder(MEMBER, ["k"]) and world.store.begin_reminder(MEMBER, ["k"], None, BOSS)


def test_only_the_approver_of_the_meeting_can_nudge(world):
    #: DEPUTY 는 승인자 명단에 있어도 이 회의를 승인한 사람이 아니다.
    for user in (DEPUTY, MEMBER):
        world.nudge(user)
        assert "승인자만 다시 알릴 수 있습니다" in world.slack.said()
    #: 등록이 취소된 일은 알리지 않는다.
    world.store.ledger_end(world.box(MEMBER)["options"][0]["value"], "undone")
    world.nudge()
    assert "기록이 없어" in world.slack.said() and len(world.dm.sent) == 2


def test_refused_can_be_tried_again_and_unclear_cannot(world):
    box = world.box(MEMBER)
    world.dm.error = "channel_not_found"
    world.nudge()
    assert "Slack 이 받지 않아" in world.slack.said() and "다시 알림" not in str(world.handover()["blocks"])
    #: 갔는지 모르는 것은 다시 보내지 않는다 (D-045). 보냈다고 적지도 않는다.
    world.dm.error = TimeoutError()
    world.nudge()
    assert "확인하지 못했습니다" in world.slack.said()
    world.dm.error = None
    world.nudge()
    assert "오늘 이미" in world.slack.said()
    #: 자리를 모르는 새 DM 이 있어도 체크는 그대로 되고, 승인자의 DM 에는 여전히 보냈다는 말이 없다.
    world.press(box, MEMBER)
    assert world.page(box)[0] == {"name": "완료"} and [m["ts"] for m in world.dm.redrawn] == ["1.0", "2.0"]
    assert "에 다시 알림" not in str(world.handover()["blocks"])


def test_failed_save_is_told(world, monkeypatch):
    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(world.store, "begin_reminder", broken)
    world.nudge()
    assert "다시 알리지 못했습니다" in world.slack.said() and len(world.dm.sent) == 2


def test_old_open_tasks_are_told_again_by_person(world):
    world.another(TEAM, "둘째 회의")
    first = len(world.dm.sent)
    #: 60일이 되기 전에도, 60일이 지난 날의 이른 아침에도 보내지 않는다.
    assert world.renewed(days=59, hours=23) == [] and world.renewed(hours=19, minutes=50) == []
    sent = world.renewed(minutes=20)
    #: 회의가 둘이어도 사람마다 한 통이다. 외부 인원과 담당자 없는 일은 승인자에게 누구의 일인지와 함께 간다.
    assert [m["channel"] for m in sent] == [MEMBER, BOSS, OTHER]
    mine, boss, other = (json.dumps(m["blocks"], ensure_ascii=False) for m in sent)
    assert "아직 열려 있는 일 2건" in mine and "봄 워크숍 준비 회의" in mine and "둘째 회의" in mine and "알린 지 60일이 지나" in mine
    assert "아직 열려 있는 일 3건" in boss and "구본혁" in boss and "담당자 없음" in boss and "견적 받기" not in boss
    assert "아직 열려 있는 일 1건" in other and "봄 워크숍" not in other
    #: 하루에 한 번만 세고, 다시 60일이 지나야 또 보낸다. 봇을 껐다 켜도 같다.
    world.follow._renewed_on = None
    assert world.renewed(minutes=10) == [] and world.renewed(days=59) == []
    assert len(world.renewed(days=2)) == 3 and len(world.dm.sent) == first + 6


def test_done_and_undone_tasks_are_not_told_again(world):
    world.press(world.box(MEMBER), MEMBER)
    world.store.ledger_end(world.box(BOSS)["options"][0]["value"], "undone")
    [sent] = world.renewed(days=61)
    assert sent["channel"] == BOSS and "아직 열려 있는 일 1건" in str(sent["blocks"])
    #: 되돌려진 회의와 회의록을 확인하지 못한 회의는 건너뛴다.
    world.store.ledger_end(f"{world.run_id}:minutes:1", "stuck")
    assert world.renewed(days=61) == []


def test_meetings_left_to_a_person_still_have_open_tasks(world):
    world.store.transition(world.run_id, "SUCCEEDED", "MANUAL_REQUIRED")
    assert len(world.renewed(days=61)) == 2


def test_nudging_in_one_meeting_is_not_shown_in_another(world):
    world.another(PEOPLE, "둘째 회의")
    world.nudge()
    second = [m for m in world.dm.sent if m["channel"] == BOSS][1]
    key = world.buttons(second)[0]["value"]
    world.follow.check(key, MEMBER, True)
    assert world.dm.redrawn[-1]["ts"] == "4.0" and "둘째 회의" in str(world.dm.redrawn[-1]["blocks"]) and "에 다시 알림" not in str(world.dm.redrawn[-1]["blocks"])


def test_a_nudge_starts_the_sixty_days_again(world):
    world.now += timedelta(days=30)
    world.nudge()
    #: 홍나래의 일은 30일 전에 다시 알렸다. 승인자가 챙기는 일만 60일이 지났다.
    assert [m["channel"] for m in world.renewed(days=31)] == [BOSS] and [m["channel"] for m in world.renewed(days=30)] == [MEMBER]


def test_one_blocked_person_does_not_stop_the_others(world):
    real = world.dm.chat_postMessage
    def post(**args):
        world.dm.error = "account_inactive" if args["channel"] == MEMBER else None
        return real(**args)
    world.dm.chat_postMessage = post
    assert [m["channel"] for m in world.renewed(days=61)] == [MEMBER, BOSS]
    #: 같은 날에는 다시 해 보지 않고, 다음 날 못 간 사람에게만 다시 보낸다.
    assert world.renewed(hours=1) == [] and [m["channel"] for m in world.renewed(days=1)] == [MEMBER]


def test_many_old_tasks_are_split(world, monkeypatch):
    calls = []
    monkeypatch.setattr(world.follow, "_stale", lambda before: {MEMBER: [f"r:task:{n}" for n in range(45)]})
    monkeypatch.setattr(world.follow, "_remind", lambda user, keys, *asked: calls.append(len(keys)))
    world.follow.renew()
    assert calls == [20, 20, 5]


def test_audit_log_has_every_meeting_and_no_text(world, monkeypatch):
    world.another(TEAM, "둘째 회의")
    notes = []
    monkeypatch.setattr(world.store, "note", lambda run_id, event, **facts: notes.append((run_id, event, facts)))
    world.nudge()
    assert [(e, f.get("action"), f["result"]) for _, e, f in notes] == [("tool", "remind", "ok"), ("nudge", None, "sent"), ("tool", "redraw", "ok")]
    notes.clear()
    world.renewed(days=61)
    #: 두 회의의 일을 한 통에 모았으면 두 회의의 기록에 모두 남는다.
    assert [f["item_key"].startswith(r) for r, _, f in notes] == [True] * 5 and len({r for r, _, _ in notes}) == 2
    assert not any(word in json.dumps(notes, ensure_ascii=False) for word in ("견적", "홍나래", "둘째"))


def test_messages_fit_and_cannot_mention_everyone():
    keys = count(1)
    many = lambda n: [{"key": f"r_x:task:{next(keys)}", "task": "<!channel> 일" * 50, "owner": "가", "due": "2027-01-04", "status": "확인 필요", "evidence": "가" * 1000} for _ in range(n)]
    meeting = {"title": "<!here> 점검" * 9, "date": "2026-12-28"}
    person = lambda n, items: {"name": f"<!here>`{n}", "contact": f"U{n}", "absent": False, "items": many(items)}
    data = {"meeting": meeting, "people": [{**person(n, 5), "contact": "외부"} for n in range(60)], "mine": [person(0, 5)], "unowned": many(40), "team": [person(n, 12) for n in range(25)], "nudged": {"U1": "2027-01-05T10:00:00+09:00"}}
    apart = {"meetings": [{"meeting": meeting, "minutes_id": "m", "items": [{**many(1)[0], "whose": "나"}]} for _ in range(20)], "asked_by": None, "days": 60}
    for text, blocks in (view.handover_message(data, "https://n/x", {}), view.reminder_message(apart, ["https://n/x"] * 20, {})):
        for block in Block.parse_all(blocks):
            block.validate_json()
        assert len(blocks) <= 50 and "<!" not in text
        for b in blocks:
            if b["type"] == "section":
                assert len(b["text"]["text"]) <= 3000 and "<!" not in b["text"]["text"]
    seen = json.dumps(view.handover_message(data, "https://n/x", {})[1], ensure_ascii=False)
    assert "외 5명은 채널의 현황판에서" in seen and seen.count("• 외 2건") == 20 and "01-05 10:00 에 다시 알림" in seen


def test_message_with_only_the_team_does_not_ask_to_check():
    item = {"key": "r_x:task:1", "task": "가", "due": None, "status": "확정", "evidence": ""}
    data = {"meeting": {"title": "점검", "date": "2027-02-23"}, "people": [], "mine": [], "unowned": [], "team": [{"name": "나", "contact": MEMBER, "absent": False, "items": [item]}]}
    _, blocks = view.handover_message(data, "https://n/x", {})
    assert blocks[-1]["elements"][0]["text"] == "이 메시지는 승인자에게만 갑니다." and not [b for b in blocks if b["type"] == "actions"]
