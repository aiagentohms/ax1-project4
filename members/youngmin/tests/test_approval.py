"""승인 흐름 시험: 가짜 LLM 과 가짜 등록으로, 멈춤 · 이어 가기 · 두 번 누름 · 꺼짐을 본다. (API 호출 없음)"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from meeting_note_agent.approval import ApprovalService
from meeting_note_agent.store import AlreadyRunning
from meeting_note_agent.transcript import load_eval_meeting

from test_graph import fake_fail, fake_ok


class FakeTool:
    """등록이 몇 번 불렸는지 세는 가짜 도구. crash=True 면 처음 한 번은 도중에 꺼진 것처럼 예외를 낸다."""

    def __init__(self, crash=False):
        self.calls = 0
        self.crash = crash

    def __call__(self, draft):
        if self.crash:
            self.crash = False
            raise RuntimeError("등록 도중 꺼짐")
        self.calls += 1
        return [{"tool": "other", "action": "create", "external_id": "fake-1", "status": "ok"}]


def service(tmp_path, tool, llm_extract=fake_ok):
    #: 같은 tmp_path 로 다시 부르면 "프로세스를 껐다 켠 것" 과 같다. 파일만 같고 나머지는 모두 새로 만들기 때문이다.
    return ApprovalService(register=tool, db_path=tmp_path / "runs.db", llm_extract=llm_extract)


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


def test_recover_closes_a_run_that_never_reached_the_graph(tmp_path):
    svc = service(tmp_path, FakeTool())
    run_id = svc.store.create_run("P1", "영민")
    svc.recover()
    assert svc.store.get_run(run_id)["status"] == "FAILED"
    assert start(svc)["status"] == "WAITING_APPROVAL"


def test_failed_extraction_never_asks_for_approval(tmp_path):
    svc = service(tmp_path, FakeTool(), llm_extract=fake_fail)
    run = start(svc)
    assert run["status"] == "FAILED" and "응답 없음" in run["reason"] and run["draft_version"] is None
