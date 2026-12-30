"""등록 뒤 [고치기] 시험: 승인자의 DM 에 그려진 버튼과 창을 눌러, 저장소 · DM · 현황판 · Notion · 캘린더가 어떻게 되는지 본다. (네트워크 없음)"""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from slack_sdk.models.blocks import Block

from meeting_note_agent import slack_view as view
from meeting_note_agent.board import Board

import test_nudge
from test_nudge import OTHER, TEAM
from test_slack import BOSS, CHANNEL, DEPUTY, MEMBER
from test_tools import prop

QUOTE, SURVEY, SNACK = 1, 2, 3


class World(test_nudge.World):
    """승인자가 창을 열어 고치는 봇. 할 일 셋: 견적 받기(홍나래) · 설문 올리기(구본혁) · 간식 준비하기(담당자 없음)."""

    def __init__(self, tmp_path, monkeypatch, people=TEAM):
        monkeypatch.setattr("test_followup.PEOPLE", people)
        super().__init__(tmp_path, monkeypatch)
        self.board = Board(self.stage.service, CHANNEL, now=lambda: self.now)
        self.follow.show = self.board.draw

    def key(self, n):
        return f"{self.run_id}:task:{n}"

    def press_change(self, user=BOSS, message=None):
        """[고치기] 를 누른다. 열린 창이 있으면 그 창."""
        [button] = [b["accessory"] for b in (message or self.handover())["blocks"] if b.get("accessory", {}).get("action_id") == "open_change"]
        before = len(self.slack.calls("views.open"))
        self.click("open_change", button["value"], user)
        return next((a["view"] for a in self.slack.calls("views.open")[before:]), None)

    def pick(self, n):
        """할 일을 고른 뒤 바뀐 창."""
        modal = {"type": "modal", "callback_id": "pick", "private_metadata": self.run_id, "state": {"values": {"item": {"v": {"selected_option": {"value": self.key(n)}}}}}}
        answer = json.loads(self.send({"type": "view_submission", "user": {"id": BOSS}, "view": modal}).body)
        assert answer["response_action"] == "update"
        for block in Block.parse_all(answer["view"]["blocks"]):
            block.validate_json()
        return answer["view"]

    def save(self, modal, user=BOSS, **now):
        """창에 처음부터 들어 있던 값에서 now 만 바꿔 저장한다. 돌아오는 것은 칸별 오류."""
        first = {b["block_id"]: b["element"] for b in modal["blocks"] if b["type"] == "input"}
        values = {
            "owner:now": {"selected_option": {"value": now["owner"]} if "owner" in now else first["owner:now"]["initial_option"]},
            "other:now": {"value": now.get("other")},
            "due:now": {"selected_date": now["due"] if "due" in now else first["due:now"].get("initial_date")},
            "flags": {"selected_options": [{"value": "cancel"}] if now.get("cancel", "initial_options" in first["flags"]) else []},
        }
        return self.submit("change", modal["private_metadata"], values, user)

    def change(self, n, **now):
        return self.save(self.pick(n), **now)

    def row(self, n):
        """Notion 의 그 할 일 줄: (상태, 담당자, 기한)."""
        [page] = [p for p in self.net.pages.values() if prop(p, "항목 키") == self.key(n)]
        name, owner, due = (prop(page, k) for k in ("상태", "담당자", "기한"))
        return name["name"], owner and owner["name"], due and due["start"]

    def dates(self, title):
        """살아 있는 일정: (캘린더 이름, 날짜)."""
        return [(self.net.calendars[c]["summary"], e["start"]["date"]) for (c, _), e in self.net.events.items() if e["summary"] == title and e.get("status") != "cancelled"]

    def news(self, act):
        """act 를 하는 동안 새로 간 DM 을 {받은 사람: 글} 로."""
        before = len(self.dm.sent)
        act()
        return {m["channel"]: json.dumps(m["blocks"], ensure_ascii=False) for m in self.dm.sent[before:]}

    def now_shown(self, ts):
        """그 자리의 DM 이 지금 보이는 모양."""
        return next(m for m in [*reversed(self.dm.redrawn), self.dm.sent[int(ts) - 1]] if m.get("ts", f"{ts}.0") == f"{ts}.0")


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_new_due_date_reaches_every_copy(world):
    assert world.dates("견적 받기") == [("할 일 · 홍나래", "2027-03-02")]
    options = world.press_change()["blocks"][0]["element"]["options"]
    assert [o["text"]["text"] for o in options] == ["견적 받기", "설문 올리기", "간식 준비하기"]
    news = world.news(lambda: world.change(QUOTE, due="2027-03-05"))
    #: 바뀐 사람에게만 새 DM 이 간다. 고친 승인자에게는 가지 않는다.
    assert list(news) == [MEMBER] and "할 일이 바뀌었습니다" in news[MEMBER] and f"<@{BOSS}> 님이 할 일을 고쳤습니다" in news[MEMBER]
    assert "기한 2027-03-05 (금) (처음 2027-03-02)" in news[MEMBER]
    #: 처음 DM 과 승인자의 DM 도 고쳐진다.
    assert "2027-03-05" in str(world.now_shown(1)["blocks"]) and "견적 받기 · 기한 2027-03-05 (금) (바뀜)" in str(world.handover()["blocks"])
    assert "**견적 받기** · 2027-03-05" in world.dm.canvas
    assert world.row(QUOTE) == ("열림", "홍나래", "2027-03-05") and world.dates("견적 받기") == [("할 일 · 홍나래", "2027-03-05")]
    #: 다른 할 일은 그대로이고, 승인된 초안도 그대로다.
    assert world.row(SURVEY) == ("열림", "구본혁", "2027-02-24") and world.dates("설문 올리기") == [("할 일 · 구본혁", "2027-02-24")]
    assert world.stage.service.review(world.run_id)["draft"]["action_items"][0]["due"] == "2027-03-02"
    assert [world.store.pending(m) for m in ("told_at", "copied_at", "moved_at")] == [[], [], []]


def test_new_owner_takes_over(world):
    old_box = world.box(MEMBER)
    news = world.news(lambda: world.change(QUOTE, owner="구본혁"))
    assert set(news) == {MEMBER, OTHER}
    #: 앞사람은 할 일이 아니게 된 것을, 새 사람은 맡게 된 것을 안다. 체크할 칸은 새 사람에게만 있다.
    assert "담당자가 바뀌었습니다 (구본혁)" in news[MEMBER] and "done:" not in news[MEMBER] and "끝난 일은 체크" not in news[MEMBER]
    assert "담당자 바뀜" in news[OTHER] and world.key(QUOTE) in news[OTHER]
    assert world.boxes(world.now_shown(1)) == [] and "지금 맡은 일이 없습니다" in str(world.now_shown(1)["blocks"]) and "내 할 일 0건" in str(world.now_shown(1)["blocks"])
    assert "`구본혁` · 2건 가운데 0건 완료" in str(world.handover()["blocks"]) and "`홍나래`" not in str(world.handover()["blocks"])
    assert world.row(QUOTE) == ("열림", "구본혁", "2027-03-02") and world.dates("견적 받기") == [("할 일 · 구본혁", "2027-03-02")]
    #: 옛 화면에서 앞사람이 체크해도 받지 않는다.
    world.press(old_box, MEMBER)
    assert "담당자가 바뀌었을 수 있습니다" in world.slack.said() and world.last(old_box) is None
    [box] = [b for m in world.dm.sent if m["channel"] == OTHER for b in world.boxes(m) if b["options"][0]["value"] == world.key(QUOTE)]
    world.press(box, OTHER)
    assert world.page(box)[0] == {"name": "완료"} and world.page(box)[2] == {"name": "구본혁"} and world.row(QUOTE)[1] == "구본혁"


def test_going_back_to_the_first_owner(world):
    #: 구글은 지운 일정의 ID 를 들고 있다. 처음 사람에게 되돌려도 그 캘린더에 일정이 다시 있어야 한다.
    for owner in ("구본혁", "홍나래", "구본혁", "홍나래"):
        world.change(QUOTE, owner=owner)
        assert world.dates("견적 받기") == [(f"할 일 · {owner}", "2027-03-02")]
    assert world.boxes(world.now_shown(1)) and "담당자 바뀜" not in str(world.now_shown(1)["blocks"])


def test_cancel_and_bring_back(world):
    old_box = world.box(MEMBER)
    news = world.news(lambda: world.change(QUOTE, cancel=True))
    assert list(news) == [MEMBER] and "취소된 일입니다" in news[MEMBER] and "done:" not in news[MEMBER]
    assert "취소한 일 1건" in str(world.handover()["blocks"]) and "담당자 홍나래" in str(world.handover()["blocks"]) and "팀 진행 확인 1명" in str(world.handover()["blocks"])
    assert "견적 받기" not in world.dm.canvas and world.row(QUOTE)[0] == "취소" and world.dates("견적 받기") == []
    world.press(old_box, MEMBER)
    assert "취소된 할 일이라" in world.slack.said() and world.last(old_box) is None
    #: 60일이 지나도 취소한 일은 다시 알리지 않는다.
    assert [m["channel"] for m in world.renewed(days=61)] == [OTHER, BOSS]
    assert "[취소됨] 견적 받기" in str(world.press_change())
    #: 취소한 일의 창에는 취소가 켜져 있다. 그대로 저장하면 되살아나지 않는다.
    assert world.change(QUOTE) == {} and world.row(QUOTE)[0] == "취소"
    assert {r["item_key"]: r["state"] for r in world.store.ledger(world.run_id)}[f"{world.run_id}:due:{QUOTE}"] == "undone"
    world.change(QUOTE, cancel=False)
    assert world.row(QUOTE) == ("열림", "홍나래", "2027-03-02") and world.dates("견적 받기") == [("할 일 · 홍나래", "2027-03-02")] and "견적 받기" in world.dm.canvas
    world.press(old_box, MEMBER)
    assert world.row(QUOTE)[0] == "완료"


def test_task_without_owner_gets_one(world):
    #: 등록할 때 캘린더에 없던 일이다. 담당자와 기한이 모두 생겨야 일정이 만들어진다.
    world.change(SNACK, due="2027-03-03")
    assert world.dates("간식 준비하기") == [] and world.row(SNACK) == ("열림", None, "2027-03-03")
    world.change(SNACK, due=None)
    news = world.news(lambda: world.change(SNACK, owner="홍나래"))
    assert list(news) == [MEMBER] and world.dates("간식 준비하기") == [] and "담당자를 정해 주세요" not in str(world.handover()["blocks"])
    world.change(SNACK, due="2027-03-04")
    assert world.dates("간식 준비하기") == [("할 일 · 홍나래", "2027-03-04")] and world.row(SNACK) == ("열림", "홍나래", "2027-03-04")
    world.change(SNACK, owner="-", due=None)
    assert world.dates("간식 준비하기") == [] and world.row(SNACK) == ("열림", None, None) and "담당자를 정해 주세요 1건" in str(world.handover()["blocks"])


def test_owner_outside_the_list_is_checked_by_the_approver(world):
    news = world.news(lambda: world.change(QUOTE, other="새 사람"))
    assert list(news) == [MEMBER] and "직접 전해 주세요 1명" in str(world.handover()["blocks"])
    [box] = [b for b in world.boxes(world.handover()) if b["options"][0]["value"] == world.key(QUOTE)]
    world.press(box, BOSS)
    assert world.row(QUOTE)[:2] == ("완료", "새 사람") and world.dates("견적 받기") == [("할 일 · 새 사람", "2027-03-02")]
    #: 명단에 없는 담당자도 창을 다시 열면 그대로 골라져 있다. 기한만 고쳤는데 담당자가 사라지면 안 된다.
    world.press(box, BOSS, on=False)
    world.change(QUOTE, due="2027-03-09")
    assert world.row(QUOTE) == ("열림", "새 사람", "2027-03-09")


def test_only_the_approver_of_the_meeting_can_change(world):
    for user in (DEPUTY, MEMBER):
        assert world.press_change(user) is None and "승인자만 고칠 수 있습니다" in world.slack.said()
        assert world.save(world.pick(QUOTE), user=user, due="2027-03-05") == {}
    assert world.store.changes(world.run_id) == {} and world.row(QUOTE)[2] == "2027-03-02"


def test_what_cannot_be_changed(world):
    #: 회의한 날보다 앞선 기한은 창에서 막는다. 바꾼 것이 없으면 아무 일도 없다.
    assert "앞설 수 없습니다" in world.change(QUOTE, due="2027-02-22")["due:now"]
    calls = len(world.net.calls)
    assert world.change(QUOTE) == {} and world.store.changes(world.run_id) == {} and len(world.net.calls) == calls
    #: 끝난 일은 고를 수 없고, 창을 연 사이에 끝났으면 저장하지 않는다.
    modal = world.pick(QUOTE)
    world.press(world.box(MEMBER), MEMBER)
    world.save(modal, cancel=True)
    assert "이미 끝난 일이라" in world.slack.said() and world.row(QUOTE)[0] == "완료" and "견적 받기" not in str(world.press_change())
    #: 창 두 개를 열어 두고 차례로 저장하면 나중 것은 받지 않는다.
    first, second = world.pick(SURVEY), world.pick(SURVEY)
    world.save(first, due="2027-03-10")
    world.save(second, due="2027-03-11")
    assert "창을 열어 둔 사이에" in world.slack.said() and world.row(SURVEY)[2] == "2027-03-10"
    #: 등록이 취소된 회의.
    world.store.ledger_end(f"{world.run_id}:minutes:1", "undone")
    assert world.press_change() is None and "등록 기록이 없어" in world.slack.said()


def test_nothing_left_to_change(world):
    for n, who in ((QUOTE, MEMBER), (SURVEY, OTHER), (SNACK, BOSS)):
        world.follow.check(world.key(n), who, True)
    assert "open_change" not in str(world.handover()["blocks"])
    world.click("open_change", world.run_id)
    assert "이미 끝난 일이라" in world.slack.said()


def test_done_and_cancel_at_the_same_time_leave_one(world):
    for n in range(20):
        key, now = f"k{n}", {"owner": None, "due": None, "cancelled": True}
        both = (lambda: world.store.check(world.run_id, key, MEMBER, True), lambda: world.store.change(world.run_id, key, BOSS, now, None, 0))
        with ThreadPoolExecutor(2) as pool:
            assert sum(pool.map(lambda act: act(), both)) == 1


def test_copies_follow_after_an_outage(world):
    #: Notion 이 멈춘 동안 완료를 켰다 끄고, 이어서 취소했다. 풀린 뒤에 남는 것은 마지막 값이다.
    box = world.box(MEMBER)
    world.net.trouble["PATCH /v1/pages/*"] = [403] * 9
    world.press(box, MEMBER)
    world.press(box, MEMBER, on=False)
    world.change(QUOTE, cancel=True)
    assert world.row(QUOTE)[0] == "열림" and world.dates("견적 받기") == []
    world.net.trouble.clear()
    world.follow.catch_up()
    assert world.row(QUOTE)[0] == "취소" and world.store.uncopied() == world.store.pending("copied_at") == []


@pytest.mark.parametrize("name, what", [("POST /calendar/v3/calendars/*/events", 403), ("POST /calendar/v3/calendars/*/events", "lost"), ("DELETE /calendar/v3/calendars/*/events/*", 403)])
def test_calendar_never_keeps_two(world, name, what):
    #: 새 일정을 만들다 막혀도, 만들고 답을 놓쳐도, 옛 일정을 지우다 막혀도 옛 일정은 다음에 정리된다. 그 사이에 또 고쳐도 같다.
    world.net.trouble[name] = [what]
    world.change(QUOTE, owner="구본혁")
    assert len(world.store.pending("moved_at")) == 1 and world.row(QUOTE)[1] == "구본혁"
    world.net.trouble[name] = [what]
    world.change(QUOTE, owner="안소희", due="2027-03-08")
    assert len(world.store.pending("moved_at")) == 2
    world.follow.catch_up()
    assert world.dates("견적 받기") == [("할 일 · 안소희", "2027-03-08")] and world.store.pending("moved_at") == []
    #: 다른 할 일의 고침은 막힌 것을 기다리지 않는다.
    world.net.trouble[name] = [what, what]
    world.change(QUOTE, due="2027-03-09")
    world.change(SURVEY, due="2027-03-10")
    assert [r["item_key"] for r in world.store.pending("moved_at")] == [world.key(QUOTE)] and world.dates("설문 올리기") == [("할 일 · 구본혁", "2027-03-10")]
    world.follow.catch_up()
    assert world.dates("견적 받기") == [("할 일 · 안소희", "2027-03-09")] and world.dates("설문 올리기") == [("할 일 · 구본혁", "2027-03-10")]


def test_turned_off_right_after_saving(world, monkeypatch):
    #: 저장만 하고 꺼졌다. 켤 때 부르는 catch_up 이 알림부터 이어서 하고, 두 번 부르면 두 번 알리지 않는다.
    with monkeypatch.context() as m:
        m.setattr(world.follow, "_tell", lambda: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            world.follow.change(f"{world.key(QUOTE)}:0", BOSS, {"owner": "홍나래", "due": "2027-03-05", "cancelled": False})
    assert list(world.news(world.follow.catch_up)) == [MEMBER] and world.news(world.follow.catch_up) == {}
    assert world.row(QUOTE)[2] == "2027-03-05" and world.dates("견적 받기") == [("할 일 · 홍나래", "2027-03-05")]


def test_turned_off_right_after_moving_the_event(world, monkeypatch):
    #: 일정을 옮기고 "옮겼다" 고 적기 전에 꺼졌다. 다시 옮길 때 방금 만든 일정을 옛것으로 알고 지우면 안 된다.
    real = world.store.mark
    with monkeypatch.context() as m:
        m.setattr(world.store, "mark", lambda n, mark: False if mark == "moved_at" else real(n, mark))
        world.change(QUOTE, due="2027-03-05")
    assert len(world.store.pending("moved_at")) == 1
    world.follow.catch_up()
    assert world.dates("견적 받기") == [("할 일 · 홍나래", "2027-03-05")] and world.store.pending("moved_at") == []


def test_owner_changed_while_the_old_owner_was_checking(world, monkeypatch):
    #: 앞사람이 체크한 것을 살펴보는 사이에 담당자가 바뀌었다. 그 체크는 받지 않는다.
    real, key = world.stage.service.current, world.key(QUOTE)
    def current(run_id):
        state = real(run_id)
        world.store.change(run_id, key, BOSS, {"owner": "구본혁", "due": None, "cancelled": False}, "홍나래", 0)
        return state
    monkeypatch.setattr(world.stage.service, "current", current)
    assert world.follow.check(key, MEMBER, True) == "already" and world.store.checks(world.run_id) == {}


def test_a_change_is_told_by_only_one(world):
    world.store.change(world.run_id, world.key(QUOTE), BOSS, {"owner": "홍나래", "due": None, "cancelled": False}, "홍나래", 0)
    [row] = world.store.pending("told_at")
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda _: world.store.mark(row["change_id"], "told_at"), range(8))) == 1


def test_checking_keeps_what_a_person_wrote_in_notion(world):
    #: Slack 에서 고친 적이 없는 할 일의 기한을 사람이 Notion 에서 고쳐 두었다. 체크 한 번으로 되돌리지 않는다 (D-055).
    [page] = [p for p in world.net.pages.values() if prop(p, "항목 키") == world.key(QUOTE)]
    page["properties"]["기한"] = {"date": {"start": "2027-04-01"}}
    world.press(world.box(MEMBER), MEMBER)
    assert world.row(QUOTE) == ("완료", "홍나래", "2027-04-01")


def test_untold_change_is_said_and_not_resent(world):
    world.dm.error = "channel_not_found"
    world.change(QUOTE, due="2027-03-05")
    assert "저장했지만 바뀐 사람에게 알림이 갔는지" in world.slack.said() and world.row(QUOTE)[2] == "2027-03-05"
    world.dm.error = None
    assert world.news(world.follow.catch_up) == {}


def test_change_message_does_not_use_up_the_nudge(world):
    #: 고쳐서 알린 날에도 [다시 알리기] 를 누를 수 있고, 같은 날 두 번 고쳐도 둘 다 알린다.
    assert all(world.news(lambda due=due: world.change(QUOTE, due=due)) for due in ("2027-03-05", "2027-03-06"))
    assert "에 다시 알림" not in str(world.handover()["blocks"])
    before = len(world.dm.sent)
    world.click("nudge", world.buttons(world.handover())[0]["value"])
    assert [m["channel"] for m in world.dm.sent[before:]] == [MEMBER] and "님이 다시 알렸습니다" in str(world.dm.sent[-1]["blocks"])
    #: 다시 알린 DM 도 그 뒤의 고침을 따라간다.
    nudged = len(world.dm.sent)
    world.change(QUOTE, owner="구본혁")
    assert "지금 맡은 일이 없습니다" in str(world.now_shown(nudged)["blocks"]) and world.boxes(world.now_shown(nudged)) == []


def test_sixty_days_go_to_the_new_owner(world):
    world.now += test_nudge.timedelta(days=30)
    world.change(QUOTE, owner="구본혁")
    #: 바뀐 일은 바뀐 날부터 센다.
    assert [m["channel"] for m in world.renewed(days=31)] == [OTHER, BOSS] and "견적 받기" not in str(world.dm.sent[-2:])
    assert [m["channel"] for m in world.renewed(days=30)] == [OTHER] and "견적 받기" in str(world.dm.sent[-1]["blocks"])


def test_meeting_with_only_the_approvers_tasks(tmp_path, monkeypatch):
    #: 승인자가 맡은 일만 있으면 DM 은 담당자의 것과 같은 한 통이다. 거기에도 [고치기] 가 있고, 남에게 넘기면 챙길 사람이 생긴다.
    monkeypatch.setattr("test_slack.BOSS", "U0BOSS")
    item = {"key": "r_x:task:1", "task": "가", "owner": "나", "due": None, "status": "확정", "evidence": ""}
    data = {"meeting": {"title": "점검", "date": "2027-02-23"}, "to": MEMBER, "people": [{"name": "나", "contact": MEMBER, "absent": False, "items": [item]}], "approver": MEMBER}
    assert "open_change" in str(view.notice_message(data, "https://n/x", {})[1]) and "open_change" not in str(view.notice_message({**data, "approver": BOSS}, "https://n/x", {})[1])


def test_approvers_own_message_grows_a_team(world, monkeypatch):
    state = world.stage.service.review(world.run_id)
    only = {**state["draft"], "action_items": [{**i, "owner": "홍나래"} for i in state["draft"]["action_items"]]}
    monkeypatch.setattr(world.stage.service, "review", lambda run_id: {**state, "draft": only, "approval": {**state["approval"], "approver": MEMBER}})
    [before] = world.follow._messages(world.run_id)
    assert before.kind == "notice"
    world.follow.change(f"{world.key(QUOTE)}:0", MEMBER, {"owner": "구본혁", "due": "2027-03-02", "cancelled": False})
    [after] = world.follow._messages(world.run_id)
    assert (after.key, after.kind, [p["name"] for p in after.data["team"]]) == (before.key, "handover", ["구본혁"])
    assert "팀 진행 확인 1명" in str(world.now_shown(1)["blocks"]) and "내가 맡은 일 2건" in str(world.now_shown(1)["blocks"])


def test_changes_are_in_the_audit_log_without_text(world, monkeypatch):
    notes = []
    monkeypatch.setattr(world.store, "note", lambda run_id, event, **facts: notes.append((event, facts)))
    world.change(QUOTE, owner="구본혁", due="2027-03-05")
    [change] = [f for e, f in notes if e == "change"]
    assert (change["fields"], change["result"], change["item_key"], change["actor"]) == (["owner", "due"], "applied", world.key(QUOTE), BOSS)
    done = [(f["tool"], f["action"]) for e, f in notes if e == "tool"]
    assert all(f["external_id"] for _, f in notes if f.get("tool") == "calendar")
    assert done.index(("slack", "remind")) < done.index(("slack", "redraw")) < done.index(("canvas", "create")) < done.index(("notion", "report")) < done.index(("calendar", "create")) < done.index(("calendar", "remove"))
    assert not any(word in json.dumps(notes, ensure_ascii=False) for word in ("견적", "구본혁", "홍나래", "2027-03-05"))


def test_many_cancelled_tasks_still_fit():
    items = [{"key": f"r_x:task:{n}", "task": "<!channel> 일" * 50, "owner": "가", "due": "2027-01-04", "status": "확인 필요", "evidence": "가" * 1000, "cancelled": True, "first": {"owner": None, "due": None}} for n in range(120)]
    data = {"meeting": {"title": "점검", "date": "2026-12-28"}, "people": [], "mine": [], "unowned": [], "team": [], "cancelled": items}
    review = {"meeting": {"attendees": [{"name": f"<!here>{n}"} for n in range(5)]}}
    for blocks in (view.handover_message(data, "https://n/x", {})[1], view.pick_modal("r_x", items)["blocks"], view.change_modal("r_x:task:1:0", items[0], review)["blocks"]):
        for block in Block.parse_all(blocks):
            block.validate_json()
        assert len(blocks) <= 50
    assert len(view.pick_modal("r_x", items)["blocks"][0]["element"]["options"]) == 100
    assert view.change_modal("r_x:task:1:0", items[0], review)["blocks"][1]["element"]["initial_option"]["value"] == "가"
