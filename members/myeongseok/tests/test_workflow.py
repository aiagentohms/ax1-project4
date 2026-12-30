"""실제 API를 호출하지 않고 성공·실패 경로와 요청 형식을 검사합니다."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import OpenAI, RateLimitError

from members.myeongseok.src import workflow as wf


@pytest.fixture
def sample() -> dict[str, Any]:
    return json.loads((wf.MEMBER / "examples" / "demo_response.json").read_text(encoding="utf-8"))


def test_input_uses_only_allowed_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "shared" / "eval-set" / "P1"
    folder.mkdir(parents=True)
    original = wf.read_practice("P1")[0]
    (folder / "input.json").write_text(original.model_dump_json(), encoding="utf-8")
    (folder / "script.md").write_text(
        "# 안내\n[U99] 안내: 넣지 마세요.\n## 대본\n\n[U01] 배수현: 안녕하세요.\n"
        "## 다른 부분\n[U02] 안내: 넣지 마세요.\n",
        encoding="utf-8",
    )
    read_text = Path.read_text
    accessed = []

    def guarded(path: Path, *args: Any, **kwargs: Any) -> str:
        accessed.append(path.name)
        assert path.name not in {"answer.json", "conditions.md", "cuts.md", "check.py"}
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    _, transcript = wf.read_practice("P1", tmp_path)
    assert transcript == "배수현: 안녕하세요."
    assert accessed == ["input.json", "script.md"]


@pytest.mark.parametrize("meeting_id,lines", [("P1", 12), ("P2", 26)])
def test_practice_input(meeting_id: str, lines: int) -> None:
    meeting, transcript = wf.read_practice(meeting_id)
    assert meeting.meeting_id == meeting_id
    assert len(transcript.splitlines()) == lines
    assert "[U" not in transcript and "##" not in transcript


@pytest.mark.parametrize("meeting_id", ["P3", "M1", "../P1"])
def test_non_practice_input_is_blocked(meeting_id: str) -> None:
    with pytest.raises(ValueError):
        wf.read_practice(meeting_id)


def test_key_only_from_explicit_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-environment-value")
    with pytest.raises(ValueError):
        wf.load_api_key(tmp_path / ".env")
    (tmp_path / ".env").write_text("OPENAI_API_KEY=test-file-value\n", encoding="utf-8")
    assert wf.load_api_key(tmp_path / ".env") == "test-file-value"


def test_success_and_no_overwrite(tmp_path: Path, sample: dict[str, Any]) -> None:
    calls = []

    def extractor(meeting: wf.Meeting, transcript: str) -> wf.Reply:
        calls.append(meeting.meeting_id)
        return wf.Reply(json.dumps(sample), input_tokens=1000, output_tokens=200, cached_tokens=100)

    output = tmp_path / "practice" / "P1_transcript_r1.json"
    state = wf.run("P1", 1, output, extractor)
    assert state["passed"] and state["result"].run.final_status == "PLANNED"
    assert state["result"].run.metrics.cost_usd == pytest.approx(0.000191)
    assert state["result"].run.metrics.llm_calls == 1
    assert not state["result"].run.effects and state["result"].run.approval is None
    before = output.read_bytes()
    with pytest.raises(FileExistsError):
        wf.run("P1", 1, output, extractor)
    assert calls == ["P1"] and output.read_bytes() == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner", "명단에없는사람"),
        ("due", "2020-01-01"),
        ("evidence", "이 문장은 전사본에 없습니다."),
        ("status", "알수없는상태"),
    ],
)
def test_invalid_response_stops_without_retry(
    tmp_path: Path,
    sample: dict[str, Any],
    field: str,
    value: str,
) -> None:
    sample["action_items"][0][field] = value
    calls = []

    def extractor(meeting: wf.Meeting, transcript: str) -> wf.Reply:
        calls.append(1)
        return wf.Reply(json.dumps(sample), input_tokens=500, output_tokens=100)

    state = wf.run("P1", 1, tmp_path / "practice" / "P1_transcript_r1.json", extractor)
    result = state["result"]
    assert len(calls) == 1 and result.run.final_status == "FAILED"
    assert result.action_items == [] and result.decisions == []
    assert result.run.metrics.usage[0].type == "invalid"
    assert result.run.metrics.output_tokens == 100 and result.run.metrics.cost_usd > 0
    assert result.run.effects == [] and result.run.errors


@pytest.mark.parametrize("text,complete", [("not-json", True), ("", True), ("{}", False)])
def test_unusable_response(tmp_path: Path, text: str, complete: bool) -> None:
    reply = wf.Reply(text, input_tokens=10, output_tokens=10, complete=complete)
    state = wf.run("P1", 1, tmp_path / "practice" / "P1_transcript_r1.json", lambda *_: reply)
    assert state["result"].run.final_status == "FAILED"


def test_missing_usage_is_not_invented(tmp_path: Path, sample: dict[str, Any]) -> None:
    state = wf.run(
        "P1",
        1,
        tmp_path / "practice" / "P1_transcript_r1.json",
        lambda *_: wf.Reply(json.dumps(sample)),
    )
    assert state["result"].run.final_status == "FAILED"
    assert state["result"].run.metrics.cost_usd is None


def test_api_failure_is_recorded_and_redacted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []

    def fail(*_: Any) -> wf.Reply:
        calls.append(1)
        response = httpx.Response(429, request=httpx.Request("POST", "https://example.invalid"))
        raise RateLimitError("secret-test-marker", response=response, body=None)

    state = wf.run("P2", 1, tmp_path / "practice" / "P2_transcript_r1.json", fail)
    assert len(calls) == 1
    result = state["result"]
    assert result.run.final_status == "FAILED" and result.run.metrics.llm_calls == 1
    assert result.run.metrics.usage[0].type == "error"
    assert "secret-test-marker" not in result.model_dump_json() + capsys.readouterr().out


def test_demo_has_no_llm_calls(tmp_path: Path) -> None:
    state = wf.run(
        "P1", 1, tmp_path / "practice" / "P1_transcript_r1.json", wf.demo_extractor, demo=True
    )
    assert state["passed"]
    assert state["result"].run.metrics.llm_calls == 0
    assert state["result"].run.models[0].provider == "local"
    assert "실제 LLM 결과가 아니" in state["result"].run.notes


def test_openai_sdk_request_without_network(
    monkeypatch: pytest.MonkeyPatch, sample: dict[str, Any]
) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": wf.MODEL,
                "output": [
                    {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": json.dumps(sample), "annotations": []}
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "total_tokens": 1200,
                    "input_tokens_details": {"cached_tokens": 100},
                    "output_tokens_details": {"reasoning_tokens": 20},
                },
            },
        )

    def client(**kwargs: Any) -> OpenAI:
        assert kwargs["max_retries"] == 0 and kwargs["timeout"] == 90
        return OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(wf, "OpenAI", client)
    meeting, transcript = wf.read_practice("P1")
    reply = wf.openai_extractor("test-not-a-real-key")(meeting, transcript)
    assert reply.complete and reply.cached_tokens == 100
    assert len(requests) == 1
    body = requests[0]
    assert body["model"] == "gpt-6-luna" and body["store"] is False
    assert body["text"]["format"]["strict"] is True
    assert body["reasoning"] == {"effort": "medium"}
    assert "[U01]" not in body["input"]


def test_long_context_price() -> None:
    assert wf.cost_usd(wf.Reply("", input_tokens=300_000, output_tokens=1000)) == pytest.approx(
        0.06075
    )
