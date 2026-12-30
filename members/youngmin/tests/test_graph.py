"""그래프 전체 시험: 가짜 LLM 으로 평가 실행기를 돌려, 쓴 결과 파일이 팀 검사기를 통과하는지 본다."""
import json

from meeting_note_agent import eval_run
from meeting_note_agent.llm import LLMResult
from meeting_note_agent.usage import usage_row
from shared.tools.validate import check


def fake_ok(meeting, utterances, absent_recipients):
    extraction = {
        "action_items": [
            {"task": "식당 예약하기", "owner": "임준혁", "due": "2027-02-05", "due_phrase": "2월 5일 금요일까지", "status": "확정", "evidence_lines": [6]}
        ],
        "decisions": [{"text": "장소는 회사 앞 한식집", "evidence_lines": [8]}],
        "open_items": [],
    }
    return LLMResult(extraction=extraction, usage=[usage_row("extract", "gpt-6-luna", "ok", input_tokens=1000, output_tokens=200, cost=0.0002)], model_version="gpt-6-luna")


def fake_fail(meeting, utterances, absent_recipients):
    return LLMResult(usage=[usage_row("extract", "gpt-6-luna", "error")] * 3, errors=["응답 없음"] * 3)


def test_planned_result_passes_team_validator(tmp_path):
    path = eval_run.run("P1", 1, out_dir=tmp_path, llm_extract=fake_ok)
    assert path == tmp_path / "practice" / "P1_transcript_r1.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["run"]["final_status"] == "PLANNED"
    assert data["action_items"][0]["evidence"].startswith("식당 예약은 제가 2월 5일 금요일까지")
    assert check(path)


def test_failed_run_still_writes_a_valid_empty_result(tmp_path):
    #: 실패한 실행도 결과 파일을 남긴다 (팀 규칙). 같은 type 의 usage 세 줄은 한 줄(calls=3)로 합쳐져야 검사기를 통과한다.
    path = eval_run.run("P1", 2, out_dir=tmp_path, llm_extract=fake_fail)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["run"]["final_status"] == "FAILED" and data["action_items"] == []
    assert data["run"]["metrics"]["usage"][0]["calls"] == 3
    assert check(path)
