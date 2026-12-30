"""승인 흐름 시험: 가짜 LLM 과 가짜 등록으로, 멈춤 · 이어 가기 · 두 번 누름 · 꺼짐을 본다. (API 호출 없음)"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from meeting_note_agent.approval import ApprovalService
from meeting_note_agent.graph import draft_version
from meeting_note_agent.store import AlreadyRunning
from meeting_note_agent.transcript import load_eval_meeting

from test_graph import fake_fail, fake_ok


class FakeTool:
    """회의록이 몇 번 쓰였는지 세는 가짜 도구. crash=True 면 처음 한 번은 쓰다가 꺼진 것처럼 예외를 낸다."""
    #: 회의록은 승인 하나에 하나뿐이라, 이 수가 곧 "등록이 몇 번 돌았나" 다. 등록 안쪽의 시험은 test_registration.py 에 있다.

    def __init__(self, crash=False):
        self.drafts = []
        self.crash = crash

    @property
    def calls(self):
        return len(self.drafts)

    def check(self):
        pass

    def find(self, step):
        return f"fake-{step.key}" if step.kind != "minutes" or self.drafts else None

    def create(self, step, ids):
        if self.crash:
            self.crash = False
            raise RuntimeError("등록 도중 꺼짐")
        if step.kind == "minutes":
            self.drafts.append(step.data["draft"])
        return f"fake-{step.key}"

    def remove(self, step, external_id):
        pass

    def tidy(self, run_id):
        pass


def service(tmp_path, tool, llm_extract=fake_ok):
    #: 같은 tmp_path 로 다시 부르면 "프로세스를 껐다 켠 것" 과 같다. 파일만 같고 나머지는 모두 새로 만들기 때문이다.
    return ApprovalService(dict.fromkeys(("notion", "calendar", "slack"), tool), db_path=tmp_path / "runs.db", llm_extract=llm_extract)


def start(svc):
    return svc.start(*load_eval_meeting("P1"), approver="영민")


def test_nothing_is_registered_before_approval(tmp_path):
    tool = FakeTool()
    svc = service(tmp_path, tool)
    run = start(svc)
    assert run["status"] == "WAITING_APPROVAL" and tool.calls == 0
    #: 결정 없이 억지로 재개해도 등록으로 넘어가지 않는다. interrupt() 를 고른 이유다 (D-024).
    svc.graph.invoke(None, svc._thread(run["run_id"]))
    assert tool.calls == 0
    assert svc.recover() == []


def test_approve_after_restart_registers_once(tmp_path):
    tool = FakeTool()
    run = start(service(tmp_path, tool))
    svc = service(tmp_path, tool)
    assert svc.decide(run["run_id"], "영민", "approve", run["draft_version"]) == "applied"
    assert svc.store.get_run(run["run_id"])["status"] == "SUCCEEDED" and tool.calls == 1
    #: 두 번째 누름은 기록만 남고 등록은 늘지 않는다.
    assert svc.decide(run["run_id"], "영민", "approve", run["draft_version"]) == "already"
    assert tool.calls == 1
    #: 끝난 실행의 옛 버튼도 "초안이 바뀌었다" 가 아니라 "이미 처리됨" 으로 답한다.
    assert svc.decide(run["run_id"], "영민", "approve", "옛날판") == "already"
    assert [p["result"] for p in svc.store.presses(run["run_id"])] == ["applied", "already", "already"]


def test_simultaneous_presses_register_once(tmp_path):
    tool = FakeTool()
    svc = service(tmp_path, tool)
    run = start(svc)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: svc.decide(run["run_id"], "영민", "approve", run["draft_version"]), range(8)))
    assert sorted(results) == ["already"] * 7 + ["applied"] and tool.calls == 1


def test_reject_registers_nothing_and_allows_a_new_run(tmp_path):
    tool = FakeTool()
    svc = service(tmp_path, tool)
    run = start(svc)
    with pytest.raises(AlreadyRunning):
        start(svc)
    assert svc.decide(run["run_id"], "영민", "reject", run["draft_version"], reason="담당자가 틀림") == "applied"
    closed = svc.store.get_run(run["run_id"])
    assert closed["status"] == "REJECTED" and closed["reason"] == "담당자가 틀림" and tool.calls == 0
    assert start(svc)["run_id"] != run["run_id"]


def test_wrong_person_and_stale_version_change_nothing(tmp_path):
    tool = FakeTool()
    svc = service(tmp_path, tool)
    run = start(svc)
    assert svc.decide(run["run_id"], "다른 사람", "approve", run["draft_version"]) == "denied"
    assert svc.decide(run["run_id"], "영민", "approve", "옛날판") == "stale"
    assert svc.store.get_run(run["run_id"])["status"] == "WAITING_APPROVAL" and tool.calls == 0


def test_recover_after_decision_was_saved_but_graph_not_resumed(tmp_path):
    tool = FakeTool()
    svc = service(tmp_path, tool)
    run = start(svc)
    svc.store.press(run["run_id"], "영민", "approve", run["draft_version"])
    svc = service(tmp_path, tool)
    assert svc.recover() == [run["run_id"]]
    assert svc.store.get_run(run["run_id"])["status"] == "SUCCEEDED" and tool.calls == 1


def test_recover_after_crash_inside_register(tmp_path):
    tool = FakeTool(crash=True)
    svc = service(tmp_path, tool)
    run = start(svc)
    with pytest.raises(RuntimeError):
        svc.decide(run["run_id"], "영민", "approve", run["draft_version"])
    svc = service(tmp_path, tool)
    assert svc.store.get_run(run["run_id"])["status"] == "EXECUTING"
    svc.recover()
    assert svc.store.get_run(run["run_id"])["status"] == "SUCCEEDED" and tool.calls == 1


def test_recover_starts_a_run_that_never_reached_the_graph(tmp_path):
    #: 3단계에서 바뀐 시험이다. 재료가 저장소에 남으므로 FAILED 로 닫지 않고 처음부터 돌린다.
    svc = service(tmp_path, FakeTool())
    meeting, utterances = load_eval_meeting("P1")
    run_id = svc.store.create_run("P1", "영민", {"meeting": meeting, "utterances": utterances, "absent_recipients": []})
    assert svc.recover() == [run_id]
    assert svc.store.get_run(run_id)["status"] == "WAITING_APPROVAL"


def test_edited_draft_is_what_gets_registered_even_after_a_restart(tmp_path):
    tool = FakeTool()
    svc = service(tmp_path, tool)
    run = start(svc)
    original = svc.store.get_draft(run["run_id"], run["draft_version"])
    edited = {**original, "action_items": [{**original["action_items"][0], "owner": "한지우"}]}
    #: 고쳐서 승인한 결정을 적자마자 꺼졌다가 다시 켜진 경우다.
    pressed = svc.store.press(run["run_id"], "영민", "approve", run["draft_version"], new_draft=(draft_version(edited), edited))
    assert pressed == "applied"
    svc = service(tmp_path, tool)
    svc.recover()
    assert tool.drafts == [edited]
    state = svc.review(run["run_id"])
    assert state["approval"]["edited"] is True and state["draft_version"] == svc.store.get_run(run["run_id"])["draft_version"]
    #: AI 가 낸 처음 판은 그대로 남아 있다.
    assert svc.store.get_draft(run["run_id"], run["draft_version"]) == original


def test_failed_extraction_never_asks_for_approval(tmp_path):
    svc = service(tmp_path, FakeTool(), llm_extract=fake_fail)
    run = start(svc)
    assert run["status"] == "FAILED" and "응답 없음" in run["reason"] and run["draft_version"] is None
