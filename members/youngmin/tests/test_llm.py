"""LLM 호출 시험: 가짜 client 로 검증 실패 → 재시도, 응답 없음 → 재시도 끝 을 본다."""
import json
from types import SimpleNamespace

import openai
import pytest
from pydantic import ValidationError

from meeting_note_agent import llm
from meeting_note_agent.schemas import ExtractedAction

MEETING = {"meeting_id": "X1", "title": "시험", "date": "2027-02-03", "meeting_type": "시험", "attendees": [{"name": "가나", "role": "진행"}]}
UTTERANCES = [{"no": 1, "speaker": "가나", "text": "자료는 제가 보낼게요."}]


def response(evidence_lines):
    body = {
        "action_items": [{"task": "자료 보내기", "owner": "가나", "due": None, "due_phrase": None, "status": "확정", "evidence_lines": evidence_lines}],
        "decisions": [],
        "open_items": [],
    }
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200, input_tokens_details=SimpleNamespace(cached_tokens=0, cache_write_tokens=0))
    return SimpleNamespace(status="completed", output_text=json.dumps(body, ensure_ascii=False), model="gpt-6-luna", usage=usage)


class FakeClient:
    """responses.create 가 불릴 때마다 준비한 것을 차례로 돌려준다 (예외면 던진다)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.inputs = []
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.inputs.append(kwargs["input"])
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_invalid_output_is_retried_with_the_error_attached():
    #: 첫 응답은 전사본에 없는 5번 줄을 근거로 댔다 → invalid. 둘째 응답은 맞다 → retry.
    client = FakeClient(response([5]), response([1]))
    result = llm.extract(MEETING, UTTERANCES, [], client=client, sleep=lambda s: None)
    assert [u["type"] for u in result.usage] == ["invalid", "retry"]
    assert result.extraction["action_items"][0]["evidence_lines"] == [1]
    assert "검증에 실패" in client.inputs[1] and "검증에 실패" not in client.inputs[0]
    #: 버린 호출의 토큰과 비용도 센다: 1000 × 0.10 + 200 × 0.50 = 200 → 100만으로 나눠 0.0002 달러.
    assert result.usage[0]["cost_usd"] == 0.0002


def test_gives_up_after_three_calls_without_a_response():
    #: 진짜 예외는 HTTP 요청 객체가 있어야 만들어진다. 시험에서는 종류만 필요해서 __init__ 을 건너뛰고 만든다.
    timeout = openai.APITimeoutError.__new__(openai.APITimeoutError)
    client = FakeClient(timeout, timeout, timeout)
    result = llm.extract(MEETING, UTTERANCES, [], client=client, sleep=lambda s: None)
    assert result.extraction is None
    assert [u["type"] for u in result.usage] == ["error"] * 3 and len(result.errors) == 3


def test_due_must_be_written_as_yyyy_mm_dd():
    item = {"task": "자료 보내기", "owner": "가나", "due": "2027-02-25", "due_phrase": "2월 25일까지", "status": "확정", "evidence_lines": [1]}
    assert ExtractedAction(**item).due == "2027-02-25"
    #: 파이썬은 아래 둘도 날짜로 읽지만 팀 결과 형식은 받지 않는다. 여기서 걸려야 다시 묻는다.
    for due in ("20270225", "2027-W08-4"):
        with pytest.raises(ValidationError, match="YYYY-MM-DD"):
            ExtractedAction(**{**item, "due": due})
