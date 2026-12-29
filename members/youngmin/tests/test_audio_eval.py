"""녹음 평가 시험: 가짜 전사 서비스와 가짜 LLM 으로 녹음부터 돌려, 쓴 파일이 팀 검사기를 통과하는지 본다. (네트워크 없음)"""
import json
import shutil
import wave
from types import SimpleNamespace

import pytest

from meeting_note_agent import eval_run, naming
from meeting_note_agent.llm import LLMResult
from meeting_note_agent.registration import Refused
from meeting_note_agent.stt import Line
from meeting_note_agent.usage import usage_row
from shared.tools.validate import check

from test_llm import FakeClient

SAID = [Line(0, "3", "본혁 님, 자료 부탁드려요."), Line(4.2, "0", "네, 제가 보낼게요."), Line(3700, "1", "저는 이만 갈게요.")]


class FakeSTT:
    name, model, suffixes, max_bytes = "rtzr", "sommers", frozenset({".m4a"}), 100

    def __init__(self, answer=SAID):
        self.answer, self.submitted = answer, []

    def submit(self, path, names=()):
        self.submitted.append(list(names))
        return "job-1234"

    def fetch(self, job):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def speaker(label, name, *lines, others=()):
    return {"label": label, "evidence_lines": list(lines), "also_possible": list(others), "name": name}


def fake_names(meeting, utterances):
    answer = {"speakers": [speaker("화자 1", "서정우", 1), speaker("화자 2", "구본혁", 1, 2), speaker("화자 3", None)]}
    return LLMResult(extraction=answer, usage=[usage_row(naming.STEP, "gpt-6-luna", "ok", input_tokens=500, output_tokens=100, cost=0.0001)], model_version="gpt-6-luna")


def fake_extract(meeting, utterances, absent):
    item = {"task": "자료 보내기", "owner": utterances[1]["speaker"], "due": None, "due_phrase": None, "status": "확정", "evidence_lines": [2]}
    return LLMResult(extraction={"action_items": [item], "decisions": [], "open_items": []}, usage=[usage_row("extract", "gpt-6-luna", "ok", input_tokens=1000, output_tokens=200, cost=0.0002)])


@pytest.fixture
def go(tmp_path, monkeypatch):
    """P3 를 녹음부터 돌린다. P3 에는 대본이 없으므로, 돌아간다는 것이 곧 대본을 열지 않았다는 뜻이다."""
    audio = tmp_path / "회의.m4a"
    audio.write_bytes(b"sound")
    monkeypatch.setattr(eval_run, "audio_seconds", lambda path: 80.6)

    def run(service, **options):
        return eval_run.run("P3", 1, tmp_path / "out", fake_extract, audio=audio, service=service, **{"ask_names": fake_names, **options})

    return run


def test_recording_becomes_a_result_the_team_checker_accepts(go):
    service = FakeSTT()
    path = go(service)
    assert path.name == "P3_audio_r1.json" and check(path)
    #: 참석자 이름을 알려 주고 맡긴다. 누구인지 모르는 화자는 번호로 남는다.
    assert service.submitted == [["서정우", "홍나래", "구본혁", "안소희"]]
    assert path.with_name("P3_audio_r1.transcript.txt").read_text(encoding="utf-8").splitlines() == [
        "[00:00] 서정우: 본혁 님, 자료 부탁드려요.",
        "[00:04] 구본혁: 네, 제가 보낼게요.",
        "[1:01:40] 화자 3: 저는 이만 갈게요.",
    ]
    data = json.loads(path.read_text(encoding="utf-8"))
    run, metrics = data["run"], data["run"]["metrics"]
    assert data["input_mode"] == "audio" and data["action_items"][0]["owner"] == "구본혁"
    assert [m["step"] for m in run["models"]] == ["stt", "speaker_mapping", "extract"]
    assert metrics["llm_calls"] == 2 and metrics["input_tokens"] == 1500 and 0 <= metrics["stt_seconds"] <= metrics["total_seconds"]
    #: 81초 × 1,000원/시간 = 22.5원 → 1338.88 로 나눠 0.01680509 달러. 전사는 토큰이 없어 null 이다.
    stt = metrics["usage"][0]
    assert stt["kind"] == "stt" and stt["input_tokens"] is None and stt["cost_usd"] == 0.01680509
    assert "화자 1=서정우, 화자 2=구본혁, 화자 3=모름" in run["notes"] and "job-1234" not in run["notes"]


def test_a_job_number_picks_up_without_paying_again(go):
    service = FakeSTT()
    path = go(service, job="job-9999")
    assert service.submitted == [] and check(path)
    assert "실제보다 짧음" in json.loads(path.read_text(encoding="utf-8"))["run"]["notes"]


def test_run_goes_on_with_numbers_when_nobody_could_be_named(go):
    path = go(FakeSTT(), ask_names=lambda *a: LLMResult(usage=[usage_row(naming.STEP, "gpt-6-luna", "error")] * 3, errors=["1번째 호출: 응답 없음"]))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert check(path) and data["run"]["final_status"] == "PLANNED" and data["run"]["errors"] == ["이름 붙이기 1번째 호출: 응답 없음"]
    #: 할 일은 남고, 명단에 없는 담당자 "화자 2" 만 비워진다.
    assert data["action_items"][0]["task"] == "자료 보내기" and data["action_items"][0]["owner"] is None


@pytest.mark.parametrize("answer", [Refused("사용량을 다 썼습니다"), []])
def test_nothing_is_written_when_nothing_was_heard(go, tmp_path, answer):
    with pytest.raises(SystemExit, match="쓰지 않았습니다"):
        go(FakeSTT(answer))
    assert not (tmp_path / "out").exists()


def test_unknown_price_stops_before_the_recording_leaves(go):
    service = FakeSTT()
    service.model = "새 모델"
    with pytest.raises(SystemExit, match="전사 가격표"):
        go(service)
    assert service.submitted == []


def reply(*speakers):
    usage = SimpleNamespace(input_tokens=10, output_tokens=10, input_tokens_details=None)
    return SimpleNamespace(status="completed", output_text=json.dumps({"speakers": list(speakers)}, ensure_ascii=False), model="gpt-6-luna", usage=usage)


def test_names_need_the_list_and_a_line():
    meeting = {"meeting_id": "X1", "title": "시험", "date": "2027-02-03", "meeting_type": "시험", "attendees": [{"name": "가나", "role": "진행"}, {"name": "다라", "role": "기록"}]}
    heard = [{"no": n, "speaker": f"화자 {n}", "text": "네"} for n in (1, 2, 3)]
    #: 첫 답은 화자 하나를 빠뜨렸고 둘째 답은 없는 줄을 댔다. 둘 다 다시 묻는다.
    client = FakeClient(
        reply(speaker("화자 1", "가나", 1), speaker("화자 2", None)),
        reply(speaker("화자 1", "가나", 9), speaker("화자 2", None), speaker("화자 3", None)),
        reply(speaker("화자 1", "가나", 1), speaker("화자 2", "마바", 2), speaker("화자 3", "다라")),
    )
    result = naming.ask_names(meeting, heard, client=client, sleep=lambda s: None)
    assert [(u["step"], u["type"]) for u in result.usage] == [("speaker_mapping", "invalid")] * 2 + [("speaker_mapping", "retry")]
    #: 명단에 없는 이름(마바)과 근거 줄이 없는 이름(다라)은 버린다.
    assert naming.accepted(result.extraction, meeting) == {"화자 1": "가나"}


def test_a_name_that_could_be_someone_else_is_left_as_a_number():
    meeting = {"attendees": [{"name": "가나", "role": ""}, {"name": "다라", "role": ""}]}
    answer = {"speakers": [speaker("화자 1", "가나", 1, others=["다라"]), speaker("화자 2", "다라", 2)]}
    assert naming.accepted(answer, meeting) == {"화자 2": "다라"}


@pytest.mark.skipif(not shutil.which("afinfo"), reason="맥에만 있는 명령")
def test_length_is_measured_and_a_broken_file_stops(tmp_path):
    good, bad = tmp_path / "a.wav", tmp_path / "b.wav"
    with wave.open(str(good), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
        w.writeframes(b"\0\0" * 12000)
    bad.write_bytes(b"x")
    assert eval_run.audio_seconds(good) == 1.5
    with pytest.raises(SystemExit, match="길이를 잴 수 없습니다"):
        eval_run.audio_seconds(bad)
