"""등록 시험: 가짜 바깥 세상에 쓰면서, 꺼짐 · 응답 없음 · 거절에도 두 번 쓰지 않고 거짓 성공을 말하지 않는지 본다. (네트워크 없음)"""
import pytest

from meeting_note_agent.approval import ApprovalService
from meeting_note_agent.registration import Refused, Registrar, Unclear, build_plan, count, outcome, progress, _told
from meeting_note_agent.store import AlreadyRunning

from test_approval import start
from test_graph import fake_ok


class FakeWorld:
    """바깥 서비스 셋을 하나로 흉내 낸다. made 가 실제로 만들어진 것이다."""
    #: 봇을 껐다 켜도 바깥은 그대로다. 그래서 시험에서 service 는 새로 만들어도 FakeWorld 는 같은 것을 쓴다.

    def __init__(self):
        self.made = []
        self.sent = []
        self.trouble = {}
        self.blind = set()
        self.held = {}
        self.removed = []
        self.tidied = 0
        self.closed = None

    def on(self, kind, *what):
        """kind 를 쓸 때마다 차례로 일어날 일: lost(쓰였는데 답이 없음) · dropped(안 쓰였고 답도 없음) · refused · crash(쓰인 직후 꺼짐)."""
        self.trouble[kind] = list(what)

    def check(self):
        if self.closed:
            raise Refused(self.closed)

    def find(self, step):
        if step.kind in self.blind:
            raise Refused("찾아볼 권한 없음")
        return f"id-{step.key}" if step.key in self.made else None

    def create(self, step, ids):
        self.sent.append(step.key)
        if step.kind == "task":
            assert ids[step.key.split(":")[0] + ":minutes:1"], "할 일보다 회의록이 먼저 있어야 한다"
        what = self.trouble[step.kind].pop(0) if self.trouble.get(step.kind) else "ok"
        if what == "refused":
            raise Refused("400")
        if what != "dropped":
            self.made.append(step.key)
        if what in ("lost", "dropped"):
            raise Unclear("시간 초과")
        if what == "crash":
            raise KeyboardInterrupt
        return f"id-{step.key}"

    def remove(self, step, external_id):
        """held 에 적은 종류는 차례로 그 오류를 낸다. 쓰였는지 모르는 것(external_id 없음)은 찾아보고, 못 찾으면 모른다고 한다."""
        if self.held.get(step.kind):
            raise self.held[step.kind].pop(0)
        if external_id is None and (step.kind in self.blind or step.key not in self.made):
            raise Unclear("찾지 못함")
        self.removed.append(step.key)
        self.made = [k for k in self.made if k != step.key]

    def tidy(self, run_id):
        self.tidied += 1


def service(tmp_path, world):
    return ApprovalService(dict.fromkeys(("notion", "calendar", "slack"), world), db_path=tmp_path / "runs.db", llm_extract=fake_ok)


def approve(svc):
    run = start(svc)
    svc.decide(run["run_id"], "영민", "approve", run["draft_version"])
    return svc.store.get_run(run["run_id"])


def kinds(keys):
    return [k.split(":")[1] for k in keys]


#: 평가셋 회의에는 멤버 ID 가 없다. 그래서 알림은 모두 승인자에게 가는 직접 전달 목록이다.
ALL = ["minutes", "task", "meeting", "due", "handover"]


def test_everything_is_written_once_in_order_and_recorded(tmp_path):
    world = FakeWorld()
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "SUCCEEDED" and kinds(world.made) == ALL
    ledger = svc.store.ledger(run["run_id"])
    assert [(r["item_key"], r["state"]) for r in ledger] == [(k, "done") for k in world.made]
    assert all(r["external_id"] and r["received_at"] >= r["sent_at"] for r in ledger)
    assert {(e["tool"], e["action"], e["status"]) for e in svc.review(run["run_id"])["effects"]} == {("notion", "create", "ok"), ("calendar", "create", "ok"), ("slack", "notify", "ok")}


def test_plan_leaves_out_what_has_no_owner_or_no_date():
    items = [
        {"task": "가", "owner": "한지우", "due": "2027-02-05"}, {"task": "나", "owner": "한지우", "due": None},
        {"task": "다", "owner": None, "due": "2027-02-05"}, {"task": "라", "owner": "임준혁", "due": None},
    ]
    contacts = {"한지우": "U0HAN", "임준혁": "외부"}
    #: 참석자 명단에 없으면 불참자다. 고치기 창에서 이름을 적어 더한 사람도 같다.
    meeting = {"attendees": [{"name": "한지우", "role": ""}]}
    plan = build_plan("r", {"meeting": meeting, "draft": {"action_items": items}, "contacts": contacts, "approval": {"approver": "U0BOSS"}})
    assert [s.key for s in plan if s.kind == "task"] == ["r:task:1", "r:task:2", "r:task:3", "r:task:4"]
    assert [s.key for s in plan if s.kind == "due"] == ["r:due:1"]
    #: 멤버 ID 가 있는 사람은 본인에게, 외부 인원의 일은 승인자에게 간다. 외부 인원을 받는 사람으로 하는 메시지는 없다.
    told = [(s.kind, s.data["to"], [(p["name"], len(p["items"]), p["absent"]) for p in s.data["people"]]) for s in plan if s.tool == "slack"]
    assert told == [("notice", "U0HAN", [("한지우", 2, False)]), ("handover", "U0BOSS", [("임준혁", 1, True)])]
    #: 담당자가 없는 일은 승인자에게 정해 달라고 한다. 아무에게도 가지 않는 할 일이 없어야 한다.
    assert [i["task"] for i in plan[-1].data["unowned"]] == ["다"] and plan[-1].data["mine"] == []
    assert count(plan) == {"minutes": 1, "task": 4, "meeting": 1, "due": 1, "notice": 1, "handover": 1, "unowned": 1}


def test_approver_gets_one_message_with_everything_to_do():
    item = {"task": "가", "owner": "한지우", "due": None}
    def told(items, contacts):
        plan = build_plan("r", {"meeting": {"attendees": []}, "draft": {"action_items": items}, "contacts": contacts, "approval": {"approver": "U0BOSS"}})
        return [(s.kind, s.data["to"], [p["name"] for p in s.data.get("mine", [])], len(s.data.get("unowned", []))) for s in plan if s.tool == "slack"], count(plan)
    #: 승인자가 맡은 일도 있고 전할 일도 있으면 한 통이다. 화면에는 본인도 알림 1명으로 센다.
    messages, counts = told([item, {**item, "owner": None}], {"한지우": "U0BOSS"})
    assert messages == [("handover", "U0BOSS", ["한지우"], 1)] and counts["notice"] == counts["unowned"] == 1 and "handover" not in counts
    #: 맡은 일뿐이면 다른 담당자와 같은 알림을 받는다.
    assert told([item], {"한지우": "U0BOSS"})[0] == [("notice", "U0BOSS", [], 0)]
    #: 본인이 체크하는 사람만 있어도 진행을 보는 한 통이 간다. 승인자가 맡은 일도 있으면 거기에 합친다.
    assert told([item], {"한지우": "U0HAN"})[0] == [("notice", "U0HAN", [], 0), ("handover", "U0BOSS", [], 0)]
    assert told([item, {**item, "owner": "임준혁"}], {"한지우": "U0BOSS", "임준혁": "U0LIM"})[0] == [("notice", "U0LIM", [], 0), ("handover", "U0BOSS", ["한지우"], 0)]
    #: 그 한 통이 가지 않으면 끝 안내가 무엇이 안 갔는지 말한다.
    plan = build_plan("r", {"meeting": {"attendees": []}, "draft": {"action_items": [item]}, "contacts": {"한지우": "U0HAN"}, "approval": {"approver": "U0BOSS"}})
    assert _told(plan[-1]) == ["팀 진행 확인"]


@pytest.mark.parametrize("kind", ALL)
def test_turned_off_right_after_a_write_does_not_write_it_again(tmp_path, kind):
    #: 가장 위험한 순간이다. 밖에는 쓰였는데 대장에는 아직 "보내는 중" 이다.
    world = FakeWorld()
    world.on(kind, "crash")
    svc = service(tmp_path, world)
    run = start(svc)
    with pytest.raises(KeyboardInterrupt):
        svc.decide(run["run_id"], "영민", "approve", run["draft_version"])
    assert svc.store.ledger(run["run_id"])[-1]["state"] == "sending"
    svc = service(tmp_path, world)
    assert svc.recover() == [run["run_id"]]
    assert svc.store.get_run(run["run_id"])["status"] == "SUCCEEDED" and kinds(world.sent) == ALL


@pytest.mark.parametrize("kind", ALL)
def test_lost_answer_is_looked_up_not_resent(tmp_path, kind):
    world = FakeWorld()
    world.on(kind, "lost")
    assert approve(service(tmp_path, world))["status"] == "SUCCEEDED" and kinds(world.sent) == ALL


def test_lost_request_is_resent_only_once(tmp_path):
    world = FakeWorld()
    world.on("task", "dropped")
    assert approve(service(tmp_path, world))["status"] == "SUCCEEDED"
    assert kinds(world.sent).count("task") == 2 and kinds(world.made).count("task") == 1

    world = FakeWorld()
    world.on("task", "dropped", "dropped", "dropped")
    svc = service(tmp_path / "둘째", world)
    run = approve(svc)
    assert run["status"] == "MANUAL_REQUIRED" and "Notion 할 일: 쓰였는지 알 수 없음" in run["reason"]
    #: 막힌 뒤의 것은 보내지 않는다. 쓰인 회의록은 되돌리지만, 쓰였는지 모르는 할 일이 있어 되돌렸다고 말하지 않는다.
    assert kinds(world.sent) == ["minutes", "task", "task"] and world.made == []
    assert [r["state"] for r in svc.store.ledger(run["run_id"])] == ["undone", "unknown"]


def test_nothing_written_is_failed_and_the_meeting_can_start_again(tmp_path):
    world = FakeWorld()
    world.on("minutes", "refused")
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "FAILED" and "Notion 회의록: 쓰지 못함 (400)" in run["reason"] and world.made == []
    assert approve(svc)["status"] == "SUCCEEDED"


def test_unknown_first_write_is_not_failed(tmp_path):
    #: 회의록이 쓰였는지 모르는데 FAILED 로 닫으면 다시 올릴 수 있게 되고, 그러면 회의록이 둘이 된다.
    #: 찾아보기를 "거절" 당한 것도 없다는 뜻이 아니라 모른다는 뜻이다.
    world = FakeWorld()
    world.on("minutes", "lost")
    world.blind = {"minutes"}
    assert approve(service(tmp_path, world))["status"] == "MANUAL_REQUIRED" and kinds(world.sent) == ["minutes"]


def test_unready_tool_stops_before_the_first_write(tmp_path):
    world = FakeWorld()
    world.closed = "DB 가 공유되지 않음"
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "FAILED" and "DB 가 공유되지 않음" in run["reason"]
    assert world.sent == [] and svc.store.ledger(run["run_id"]) == []


def test_failed_notice_keeps_what_was_registered(tmp_path):
    world = FakeWorld()
    world.on("handover", "refused")
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "MANUAL_REQUIRED" and kinds(world.made) == ["minutes", "task", "meeting", "due"]
    assert svc.store.ledger(run["run_id"])[-1]["state"] == "failed"
    result = outcome(run["run_id"], svc.review(run["run_id"]), svc.store.ledger(run["run_id"]))
    #: 등록은 다 됐고 알리지 못한 사람의 이름만 남는다.
    assert result["untold"] and "handover" not in result["counts"] and result["counts"]["task"] == 1 and result["remains"] == []


def test_success_is_not_claimed_for_something_that_disappeared(tmp_path):
    world = FakeWorld()
    seen = world.find
    world.find = lambda step: None if step.kind == "task" else seen(step)
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "MANUAL_REQUIRED" and "쓴 뒤에 사라짐" in run["reason"]
    #: 끝 안내도 사라진 것을 만들었다고 세지 않고, "알림만 남았다" 고 말하지도 않는다.
    result = outcome(run["run_id"], svc.review(run["run_id"]), svc.store.ledger(run["run_id"]))
    assert "task" not in result["counts"] and result["untold"] == []


def test_writes_are_refused_without_a_matching_approval(tmp_path):
    #: 그래프를 거치지 않고 쓰기를 직접 불러 본다. 코드를 잘못 이은 경우다.
    world = FakeWorld()
    svc = service(tmp_path, world)
    run = start(svc)
    registrar, state = Registrar(svc.store, {"notion": world}), svc.review(run["run_id"])
    with pytest.raises(RuntimeError):
        registrar.write(run["run_id"], state, ("minutes",))
    svc.store.press(run["run_id"], "영민", "approve", run["draft_version"])
    with pytest.raises(RuntimeError):
        registrar.write(run["run_id"], {**state, "draft_version": "다른판"}, ("minutes",))
    assert world.sent == []


def last(svc, run):
    return outcome(run["run_id"], svc.review(run["run_id"]), svc.store.ledger(run["run_id"]))


def test_blocked_registration_is_undone_backwards(tmp_path):
    #: T7: Calendar 가 거절한다. 그 앞에 쓴 것이 거꾸로 없어지고, 같은 회의를 다시 올릴 수 있다.
    world = FakeWorld()
    world.on("due", "refused")
    svc = service(tmp_path, world)
    seen, remove = [], world.remove

    def watched(step, external_id):
        run_id = step.key.split(":")[0]
        seen.append((svc.store.get_run(run_id)["status"], *progress(run_id, svc.review(run_id), svc.store.ledger(run_id), undoing=True)))
        return remove(step, external_id)

    world.remove = watched
    run = approve(svc)
    assert run["status"] == "COMPENSATED" and "담당자 캘린더의 기한: 쓰지 못함" in run["reason"]
    assert kinds(world.removed) == ["meeting", "task", "minutes"] and world.made == [] and world.tidied == 2
    #: 막힌 뒤에는 알리지 않는다. 하나를 없앨 때마다 화면에 보일 수가 오른다. 쓰지 못한 것은 세지 않는다.
    assert "handover" not in kinds(world.sent) and seen == [("COMPENSATING", 0, 3), ("COMPENSATING", 1, 3), ("COMPENSATING", 2, 3)]
    assert [e["status"] for e in svc.review(run["run_id"])["effects"]] == ["compensated"] * 3 + ["failed"]
    assert last(svc, run)["counts"] == {} and last(svc, run)["remains"] == []
    assert approve(svc)["status"] == "SUCCEEDED"


def test_only_what_is_gone_counts_as_undone():
    #: 없애지 못한 것과 없앴는지 모르는 것까지 세면, 남아 있는 것이 있는데도 막대가 가득 찬다.
    rows = [{"state": s} for s in ("undone", "done", "stuck", "unknown", "failed")]
    assert progress("r", {}, rows, undoing=True) == (1, 4)


def test_what_could_not_be_undone_is_left_to_a_person(tmp_path):
    #: T8: 회의록을 휴지통에 넣지 못한다. 하나가 막혀도 나머지는 없애고, 되돌렸다고 말하지 않는다.
    world = FakeWorld()
    world.on("due", "refused")
    world.held["task"] = [Refused("403")]
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "MANUAL_REQUIRED" and "Notion 할 일: 되돌리지 못함 (403)" in run["reason"]
    assert kinds(world.removed) == ["meeting", "minutes"] and kinds(world.made) == ["task"]
    assert [e["status"] for e in svc.review(run["run_id"])["effects"]] == ["compensated", "compensation_failed", "compensated", "failed"]
    assert last(svc, run)["remains"] == [("Notion 할 일", f"id-{run['run_id']}:task:1")]
    #: 밖에 남은 것이 있는 회의는 다시 시작하지 않는다.
    with pytest.raises(AlreadyRunning):
        start(svc)


def test_leftover_calendar_is_not_called_undone(tmp_path):
    world = FakeWorld()
    world.on("due", "refused")

    def tidy(run_id):
        raise Unclear("시간 초과")

    world.tidy = tidy
    run = approve(service(tmp_path, world))
    assert run["status"] == "MANUAL_REQUIRED" and "새로 만든 빈 캘린더: 지우지 못함" in run["reason"]


def test_write_that_may_have_landed_is_looked_for_and_undone(tmp_path):
    #: 답을 두 번 다 놓쳤는데 사실은 쓰였다. 되돌릴 때 찾아서 없앤다.
    world = FakeWorld()
    world.on("task", "lost")
    world.blind = {"task"}
    svc = service(tmp_path, world)
    seen, world.remove = world.remove, lambda step, external_id: (world.blind.clear(), seen(step, external_id))
    run = approve(svc)
    assert run["status"] == "COMPENSATED" and kinds(world.removed) == ["task", "minutes"] and world.made == []


@pytest.mark.parametrize("kind", ["meeting", "task", "minutes"])
def test_turned_off_while_undoing_continues(tmp_path, kind):
    world = FakeWorld()
    world.on("due", "refused")
    world.held[kind] = [KeyboardInterrupt()]
    svc = service(tmp_path, world)
    run = start(svc)
    with pytest.raises(KeyboardInterrupt):
        svc.decide(run["run_id"], "영민", "approve", run["draft_version"])
    assert svc.store.get_run(run["run_id"])["status"] == "COMPENSATING"
    #: 되돌리기 시작한 실행은 더 쓰지 못한다.
    with pytest.raises(RuntimeError):
        svc.registrar.write(run["run_id"], svc.review(run["run_id"]), ("task",))
    svc = service(tmp_path, world)
    assert svc.recover() == [run["run_id"]]
    #: 이미 없앤 것은 다시 부르지 않는다.
    assert svc.store.get_run(run["run_id"])["status"] == "COMPENSATED" and kinds(world.removed) == ["meeting", "task", "minutes"]


def test_nothing_is_undone_once_people_were_told(tmp_path):
    #: 알림이 나간 뒤에 무언가를 다시 찾지 못해도 등록은 그대로 둔다. 간 알림은 거둘 수 없다.
    world = FakeWorld()
    seen = world.find
    world.find = lambda step: None if step.kind == "task" else seen(step)
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "MANUAL_REQUIRED" and world.removed == [] and kinds(world.made) == ALL
    assert last(svc, run)["remains"] == [("Notion 할 일", f"id-{run['run_id']}:task:1")]
