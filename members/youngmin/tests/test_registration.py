"""등록 시험: 가짜 바깥 세상에 쓰면서, 꺼짐 · 응답 없음 · 거절에도 두 번 쓰지 않고 거짓 성공을 말하지 않는지 본다. (네트워크 없음)"""
import pytest

from meeting_note_agent.approval import ApprovalService
from meeting_note_agent.registration import Refused, Registrar, Unclear, build_plan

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


def service(tmp_path, world):
    return ApprovalService(dict.fromkeys(("notion", "calendar", "slack"), world), db_path=tmp_path / "runs.db", llm_extract=fake_ok)


def approve(svc):
    run = start(svc)
    svc.decide(run["run_id"], "영민", "approve", run["draft_version"])
    return svc.store.get_run(run["run_id"])


def kinds(keys):
    return [k.split(":")[1] for k in keys]


ALL = ["minutes", "task", "meeting", "due", "notice"]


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
    plan = build_plan("r", {}, {"action_items": items})
    assert [s.key for s in plan if s.kind == "task"] == ["r:task:1", "r:task:2", "r:task:3", "r:task:4"]
    assert [s.key for s in plan if s.kind == "due"] == ["r:due:1"]
    assert [(s.data["owner"], len(s.data["items"])) for s in plan if s.kind == "notice"] == [("한지우", 2), ("임준혁", 1)]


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
    #: 막힌 뒤의 것은 보내지 않는다.
    assert kinds(world.sent) == ["minutes", "task", "task"]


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
    world.on("notice", "refused")
    svc = service(tmp_path, world)
    run = approve(svc)
    assert run["status"] == "MANUAL_REQUIRED" and kinds(world.made) == ["minutes", "task", "meeting", "due"]
    assert svc.store.ledger(run["run_id"])[-1]["state"] == "failed"


def test_success_is_not_claimed_for_something_that_disappeared(tmp_path):
    world = FakeWorld()
    seen = world.find
    world.find = lambda step: None if step.kind == "task" else seen(step)
    run = approve(service(tmp_path, world))
    assert run["status"] == "MANUAL_REQUIRED" and "쓴 뒤에 사라짐" in run["reason"]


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
