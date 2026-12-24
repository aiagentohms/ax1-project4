"""녹음에서 대본 만들기. 전사 서버는 진짜 코드에 가짜 전사 결과를 넣어 쓴다. GPU는 쓰지 않는다."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fakes import FakeServices, Killed
from fastapi.testclient import TestClient
from slack_limits import problem
from support import EXTRACTION, LLM_CALL, NOTHING, REGISTERED, FakeLLM, SlackUser, at_once
from support import find_run, logs
from support import message_ts, new_view_id, query, status_of, statuses, submit_directly

from hyeongu.core.db import open_pool
from hyeongu.core.meetings import Person, create_project, read_meeting
from hyeongu.core.tasks import list_open_tasks
from hyeongu.evaluation import audio, loader
from hyeongu.evaluation.result import build_result
from hyeongu.extraction import speakers
from hyeongu.integrations import slack, speech
from hyeongu.integrations.slack_views import approval_blocks
from hyeongu.extraction.grounding import is_quoted, locate
from hyeongu.models import Extraction, Meeting, Utterance
from hyeongu.models import ProposedChange, ProposedChanges, ProposedRepeat
from hyeongu.models import ProposedSpeaker, ProposedSpeakers, Segment, Speaker
from shared.schemas.result import Note
from hyeongu.transcript import TranscriptError, check_file, parse_transcript
from hyeongu.workflow import changes, renaming, runner

PEOPLE = {"서정우": "팀장", "홍나래": "대리", "구본혁": "", "안소희": "강사"}


class FakeEngine:
    """GPU 대신 평가셋 P2 대본을 전사 결과로 돌려준다."""

    info = {
        "models": [
            {"step": "stt", "provider": "local", "model": "fake", "version": "1", "params": "1B"}
        ],
        "device": "가짜 GPU",
        "load_seconds": 1.0,
    }

    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None
        self.voices: dict[str, Any] = {}  # 목소리 특징을 달라고 하면 돌려줄 것
        self.asked: list[bool] = []

    def transcribe(self, path: Path, voices: bool) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        self.asked.append(voices)
        assert path.read_bytes()
        self.calls += 1
        if self.error:
            raise self.error

        numbers: dict[str, int] = {}
        spoken = []
        for i, u in enumerate(loader.load_meeting("P2").utterances):
            number = numbers.setdefault(u.speaker, 3 - len(numbers))  # 번호는 말한 순서와 다르다
            spoken.append({"start": i * 5.0, "end": i * 5.0 + 4, "speaker": number, "text": u.text})

        return spoken, self.voices if voices else {}


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def server(engine: FakeEngine):
    from server import create_app  # speech/server.py

    with TestClient(create_app(lambda: engine, "fake-speech-token")) as web:
        yield web


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> list[ProposedSpeakers]:
    """LLM이 낼 답. 여러 개면 부를 때마다 다음 것을, 마지막은 계속 낸다."""
    order = dict.fromkeys(u.speaker for u in loader.load_meeting("P2").utterances)
    answers = [propose(*order)]

    def ask(text: str, attempt: int):
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return answer, LLM_CALL.model_copy(update={"step": speakers.STEP})

    monkeypatch.setattr(speakers, "ask_llm", ask)
    monkeypatch.setattr(speakers, "time", SimpleNamespace(sleep=lambda _: None))

    return answers


@pytest.fixture
def recording(
    services: FakeServices, server: TestClient, names: list, monkeypatch: pytest.MonkeyPatch
) -> FakeServices:
    """입력창에 녹음을 올린 상태."""
    services.speech, services.file, services.file_name = server, b"audio", "회의.M4A"
    monkeypatch.setattr(speech, "POLL_SECONDS", 0.01)

    return services


def propose(*people: str | None) -> ProposedSpeakers:
    labels = [ProposedSpeaker(label=speech.label_of(i), name=p) for i, p in enumerate(people)]

    return ProposedSpeakers(speakers=labels)


def transcript_of(run_id) -> str:
    sql = "SELECT transcript FROM meetings JOIN runs USING (meeting_id) WHERE run_id = %s"

    return query(sql, run_id)[0]["transcript"]


# --- 근거 찾기 ---


def split_talk(*texts: str) -> Meeting:
    said = [Utterance("서정우" if n % 2 == 0 else "홍나래", t) for n, t in enumerate(texts)]

    return Meeting("S-1", "회의", date(2027, 2, 3), PEOPLE, said, recorded=True)


def test_t3_evidence_is_found_across_lines() -> None:
    meeting = split_talk("그건 제가 금요일까지", "네", "정리해서 올릴게요. 다음은 예산입니다.", "네네 좋아요")
    found = locate("그건 제가 금요일까지 정리해서 올릴게요", meeting.utterances)

    assert found == "그건 제가 금요일까지 … 정리해서 올릴게요"  # 끼어든 말은 뺀다
    assert is_quoted(found, meeting)
    assert not is_quoted(found, replace(meeting, recorded=False))  # 대본은 전처럼 한 줄만 본다

    # 한 줄 안의 작은 차이는 대본의 원문으로 돌린다
    spaced = locate("정리 해서, 올릴게요 다음은 예산입니다", meeting.utterances)
    assert spaced == "정리해서 올릴게요. 다음은 예산입니다"


@pytest.mark.parametrize("made_up", ["그건 제가 화요일부터 준비해서 보낼게요", "월요일", "…", ""])
def test_t3_made_up_evidence_is_not_found(made_up: str) -> None:
    meeting = split_talk("그건 제가 금요일까지", "네", "정리해서 올릴게요.")

    assert locate(made_up, meeting.utterances) == made_up


def test_t3_unfound_items_are_dropped_last(
    boss: SlackUser, recording: FakeServices, llm: FakeLLM
) -> None:
    """세 번째에도 근거가 없는 항목만 빼고, 승인자에게 이름을 보여 준다."""
    fake = Note(text="지어낸 <!channel> 결정", evidence="아무도 하지 않은 말입니다")
    llm.extraction = EXTRACTION.model_copy(update={"decisions": [*EXTRACTION.decisions, fake]})
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert llm.calls == 3
    message = json.dumps(recording.messages[message_ts(run_id, "approval")], ensure_ascii=False)
    assert "근거를 찾지 못해 뺀 항목 1개" in message and "지어낸 &lt;!channel&gt; 결정" in message
    dropped = [log["detail"]["dropped"] for log in logs(run_id, "node") if "dropped" in log["detail"]]
    assert dropped == [["결정: 지어낸 <!channel> 결정"]]


def test_t3_nothing_left_still_fails(
    boss: SlackUser, recording: FakeServices, llm: FakeLLM
) -> None:
    fake = Note(text="지어낸 결정", evidence="아무도 하지 않은 말입니다")
    llm.extraction = Extraction(action_items=[], decisions=[fake], open_items=[])

    assert status_of(boss.submit_meeting()) == "FAILED"


# --- 접수부터 승인까지 ---


def test_t1_recording_to_approval(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine
) -> None:
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "WAITING_APPROVAL"
    spoken = parse_transcript(transcript_of(run_id), PEOPLE)
    assert spoken == loader.load_meeting("P2").utterances  # 이름과 말이 원래 대본과 같다
    message = json.dumps(recording.messages[message_ts(run_id, "approval")], ensure_ascii=False)
    assert "녹음에서 나눈 화자 4명" in message and "이름 고쳐서 다시 분석" in message

    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert recording.live() == REGISTERED
    assert engine.calls == 1
    assert recording.count("speech.DELETE") == 1  # 전사 서버에 내용을 남기지 않는다


def test_progress_is_shown(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """단계가 바뀔 때마다 접수 DM 하나만 고친다."""
    shown: list[str] = []
    update = slack.update_message

    def spy(pool, run_id, channel, ts, text, blocks):
        shown.append(json.dumps(blocks, ensure_ascii=False))
        return update(pool, run_id, channel, ts, text, blocks)

    monkeypatch.setattr(slack, "update_message", spy)
    boss.submit_meeting()
    now = [text.split("⏳ ")[-1].split("\\n")[0].split('"')[0] for text in shown]
    assert now == ["녹음 보내기", "글로 옮기기", "화자 이름 붙이기", "업무 뽑기"]
    assert recording.count("slack.chat.postMessage") == 2  # 접수 DM과 승인 메시지
    assert len(recording.messages) == 1  # 올린 사람이 승인자라 접수 DM은 지운다

    engine.error = RuntimeError()
    boss.submit_meeting()
    assert "*글로 옮기기* 단계에서 멈췄습니다" in shown[-1]


def test_progress_failure_does_not_stop(boss: SlackUser, recording: FakeServices) -> None:
    recording.fail("slack.chat.update", httpx.Response(400), nth=None)

    assert status_of(boss.submit_meeting()) == "WAITING_APPROVAL"


def test_t3_wrong_file_is_not_downloaded(boss: SlackUser, services: FakeServices) -> None:
    services.file_name = "회의.pdf"
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "FAILED"
    assert services.count("slack.download") == 0
    receipt = json.dumps(services.messages[message_ts(run_id, "receipt")], ensure_ascii=False)
    assert "읽을 수 없는 파일" in receipt


def test_t3_recording_without_server(
    boss: SlackUser, services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    services.file_name = "회의.m4a"
    monkeypatch.setattr(speech.settings, "speech_url", None)
    run_id = boss.submit_meeting()

    receipt = json.dumps(services.messages[message_ts(run_id, "receipt")], ensure_ascii=False)
    assert status_of(run_id) == "FAILED" and "전사 서버가 설정되지" in receipt
    assert services.count("slack.download") == 0


@pytest.mark.parametrize("processed", [True, False])
def test_t4_killed_while_uploading(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine, processed: bool
) -> None:
    """맡기다가 꺼져도 이어서 하고, 전사는 한 번만 한다."""
    recording.fail("speech.PUT", Killed(), processed=processed)
    view_id = new_view_id()

    with pytest.raises(Killed):
        submit_directly(view_id, boss.user_id)

    run_id = find_run(view_id)
    assert status_of(run_id) == "RECEIVED"
    runner.continue_run(run_id, "U0BOSS")

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert engine.calls == 1


def test_t6_upload_answer_lost(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine
) -> None:
    recording.fail("speech.PUT", httpx.ReadTimeout("[주입]"), processed=True)
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert engine.calls == 1


def test_t6_server_is_still_receiving(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine
) -> None:
    """큰 녹음을 보내다 응답이 끊기고, 다시 보내면 서버가 아직 받는 중(409)이다."""
    recording.fail("speech.PUT", httpx.ReadTimeout("[주입]"))
    for nth in range(2, 7):  # 다시 맡기는 횟수(3번)보다 오래 걸려도 기다린다
        recording.fail("speech.PUT", httpx.Response(409), nth=nth)
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert engine.calls == 1


def test_server_down_and_failed_job(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine
) -> None:
    recording.fail("speech.GET", httpx.ConnectError("[주입]"), nth=None)
    assert status_of(down := boss.submit_meeting()) == "FAILED"
    assert "연결하지 못했습니다" in logs(down, "error")[0]["error"]

    recording.faults.clear()
    engine.error = RuntimeError("비밀 내용")
    failed = boss.submit_meeting()
    error = logs(failed, "error")[0]["error"]
    assert status_of(failed) == "FAILED" and "오류가 났습니다" in error and "비밀" not in error


# --- 승인 메시지에서 이름 고치기 ---


@pytest.fixture
def replies(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """버튼을 누른 사람에게만 보이는 안내."""
    sent: list[str] = []
    monkeypatch.setattr(slack, "reply_privately", lambda url, text: sent.append(text))

    return sent


@pytest.fixture
def swapped(boss: SlackUser, recording: FakeServices, names: list, replies: list) -> UUID:
    """AI가 첫 두 사람의 이름을 서로 바꿔 붙인 회의."""
    first, second, *rest = SPOKEN
    names[:] = [propose(second, first, *rest)]

    return boss.submit_meeting()


SPOKEN = list(dict.fromkeys(u.speaker for u in loader.load_meeting("P2").utterances))
RIGHT = dict(enumerate(SPOKEN, start=1))


def next_run(run_id: UUID) -> UUID:
    (run,) = query("SELECT run_id FROM runs WHERE event_id = %s", f"rename-{run_id}")

    return run["run_id"]


def test_t1_rename_and_approve(
    boss: SlackUser, recording: FakeServices, engine: FakeEngine, swapped: UUID, replies: list
) -> None:
    assert parse_transcript(transcript_of(swapped), PEOPLE) != loader.load_meeting("P2").utterances
    boss.press(swapped, "rename", names=RIGHT)

    new = next_run(swapped)
    assert (status_of(swapped), status_of(new)) == ("REJECTED", "WAITING_APPROVAL")
    assert parse_transcript(transcript_of(new), PEOPLE) == loader.load_meeting("P2").utterances
    assert engine.calls == 1 and recording.count("slack.download") == 1  # 전사는 다시 하지 않는다
    old = json.dumps(recording.messages[message_ts(swapped, "approval")], ensure_ascii=False)
    assert "이름을 고쳐 다시 분석" in old and "이름 고쳐서 다시 분석" not in old

    boss.press(swapped, "approve", names=RIGHT)  # 끝난 메시지는 승인할 수 없다
    assert "이미 처리한" in replies[-1]
    boss.press(new, "approve", names=RIGHT)
    assert status_of(new) == "SUCCEEDED" and recording.live() == REGISTERED


def test_same_recording_is_warned(
    boss: SlackUser, recording: FakeServices, names: list
) -> None:
    """AI가 화자 이름을 다르게 붙여도 같은 녹음이면 경고한다. 승인은 막지 않는다."""
    first = boss.submit_meeting()
    shown = lambda run: json.dumps(  # noqa: E731
        recording.messages[message_ts(run, "approval")], ensure_ascii=False
    )
    boss.press(first, "approve")

    one, two, *rest = SPOKEN
    names[:] = [propose(two, one, *rest)]
    second = boss.submit_meeting()
    assert transcript_of(first) != transcript_of(second)
    assert "같은 녹음을 이미 승인했습니다" in shown(second)

    boss.press(second, "approve")
    assert status_of(second) == "SUCCEEDED"


def test_same_recording_changes_nothing(
    boss: SlackUser, recording: FakeServices, names: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """이름을 잘못 붙여 담당자가 달라 보여도, 같은 녹음이면 변경이 아니라 이미 등록된 업무다."""
    first = boss.submit_meeting()
    one, two, *rest = SPOKEN
    names[:] = [propose(two, one, *rest)]
    other = boss.submit_meeting()
    boss.press(first, "approve")

    with open_pool() as pool:
        project = create_project(pool, f"[시험] {first}", [Person(one)], "U0BOSS")
        with pool.connection() as conn:
            conn.execute(
                """
                UPDATE meetings SET project_id = %s WHERE meeting_id IN
                (SELECT meeting_id FROM runs WHERE run_id = ANY(%s))
                """,
                (project, [first, other]),
            )
        tasks = list_open_tasks(pool, other)
        meeting = read_meeting(pool, query("SELECT * FROM runs WHERE run_id = %s", other)[0]["meeting_id"])
        assert len(tasks) >= 2
        wrong = [next(name for name in SPOKEN if name != task.owner) for task in tasks]
        said = meeting.utterances[0].text
        change = ProposedChange(
            task_number=1, cancel=False, new_owner=wrong[0], new_due=None, same_as=1, evidence=said
        )
        repeat = ProposedRepeat(item_number=2, task_number=2)
        answer = ProposedChanges(changes=[change], repeats=[repeat])
        monkeypatch.setattr(changes, "find_changes_with_llm", lambda *_: (answer, LLM_CALL))
        items = [EXTRACTION.action_items[0].model_copy(update={"owner": name}) for name in wrong]
        extraction = EXTRACTION.model_copy(update={"action_items": items})

        found, repeats, _ = changes.find_changes(pool, other, meeting, extraction)
        assert found == [] and set(repeats) == {"1", "2"}

        # 다른 회의라면 같은 제안을 변경으로 받아들인다
        with pool.connection() as conn:
            sql = "UPDATE meetings SET transcript = transcript || '!' WHERE meeting_id = %s"
            conn.execute(sql, (meeting.meeting_id,))
        found, repeats, _ = changes.find_changes(pool, other, meeting, extraction)
        assert [change.new_owner for change in found] == [wrong[0]] and repeats == {}


def test_changed_names_are_not_approved(
    boss: SlackUser, recording: FakeServices, swapped: UUID, replies: list
) -> None:
    """이름만 바꾸고 승인을 누르면, 고친 이름이 빠진 채 등록되지 않게 막는다."""
    boss.press(swapped, "approve", names=RIGHT)

    assert status_of(swapped) == "WAITING_APPROVAL" and recording.live() == NOTHING
    assert "이름 고쳐서 다시 분석" in replies[-1] and logs(swapped, "approval_refused")


@pytest.mark.parametrize(
    ("user", "chosen", "reason"),
    [
        ("U0OTHER", RIGHT, "승인자가 아닙니다"),
        (None, {1: "외부인"}, "참석자가 아닌"),
        (None, {9: SPOKEN[0]}, "없는 화자"),
        (None, {}, "바꾼 이름이 없습니다"),
    ],
)
def test_t3_t8_rename_refused(
    boss: SlackUser, swapped: UUID, replies: list, user: str | None, chosen: dict, reason: str
) -> None:
    before = transcript_of(swapped)
    boss.press(swapped, "rename", user, names=chosen)

    assert reason in replies[-1] and logs(swapped, "rename_refused")
    assert status_of(swapped) == "WAITING_APPROVAL" and transcript_of(swapped) == before
    assert not query("SELECT 1 FROM runs WHERE event_id = %s", f"rename-{swapped}")


def test_t5_rename_pressed_at_once(boss: SlackUser, engine: FakeEngine, swapped: UUID) -> None:
    chosen = {str(number): name for number, name in RIGHT.items()}
    at_once(3, lambda: renaming.reanalyze(swapped, boss.user_id, chosen))

    assert status_of(next_run(swapped)) == "WAITING_APPROVAL"
    assert statuses(swapped).count("REJECTED") == 1 and engine.calls == 1


def test_t4_killed_while_renaming(
    boss: SlackUser,
    recording: FakeServices,
    swapped: UUID,
    replies: list,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """이름을 고친 직후 꺼지면, 승인은 막히고 다시 누르면 이어진다."""
    chosen = {str(number): name for number, name in RIGHT.items()}

    def killed(*args: object, **kwargs: object) -> None:
        raise Killed()

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(renaming, "resume", killed)
        renaming.reanalyze(swapped, boss.user_id, chosen)

    boss.press(swapped, "approve", names=RIGHT)
    assert status_of(swapped) == "WAITING_APPROVAL" and recording.live() == NOTHING

    boss.press(swapped, "rename", names=RIGHT)
    assert status_of(swapped) == "REJECTED"
    assert status_of(next_run(swapped)) == "WAITING_APPROVAL"


def test_unknown_speaker_is_named(boss: SlackUser, recording: FakeServices, names: list) -> None:
    names[:] = [propose(None, *SPOKEN[1:])]
    run_id = boss.submit_meeting()
    assert "화자A: " in transcript_of(run_id)

    boss.press(run_id, "rename", names=RIGHT)
    assert parse_transcript(transcript_of(run_id), PEOPLE) == loader.load_meeting("P2").utterances


@pytest.mark.parametrize("count", [1, 10, 14])
def test_message_limits_with_speakers(swapped: UUID, count: int) -> None:
    """화자와 업무가 많고 글이 길어도 Slack이 받는 크기다."""
    item = EXTRACTION.action_items[0]
    items = [
        item.model_copy(update={"task": "가" * 300, "status": status})
        for status in ("확정", "확인 필요")
        for _ in range(30)
    ]
    crowd = EXTRACTION.model_copy(update={"action_items": items})
    said = "\n".join(["00:00 “<!channel>" + "말" * 110 + "”"] * 2)
    people = [Speaker(f"화자{n}", None, said, [n]) for n in range(count)]
    meeting = loader.load_meeting("P2")

    for extraction in (EXTRACTION, crowd):
        blocks = approval_blocks(
            swapped, "WAITING_APPROVAL", "U0BOSS", meeting, extraction, [], None, speakers=people
        )
        assert problem(blocks) is None


# --- 이름 붙이기 ---


def segments(*labels: str) -> list[Segment]:
    return [Segment(i, label, f"{label}의 말") for i, label in enumerate(labels)]


def test_unknown_names_are_kept_as_labels(names: list) -> None:
    names[:] = [propose("서정우", "외부인", None)]
    spoken = segments("화자A", "화자B", "화자C", "화자A")
    found, attempts = speakers.find_speakers(PEOPLE, spoken)

    assert [s.name for s in found] == ["서정우", None, None]
    assert "외부인" in attempts[0].dropped[0]
    text = speakers.write_transcript(spoken, found)
    assert text.splitlines()[1] == "[00:01] 화자B: 화자B의 말"
    assert len(parse_transcript(text, PEOPLE)) == 4  # 모르는 화자가 있어도 대본으로 읽는다


def test_same_name_twice_is_asked_again(names: list) -> None:
    spoken = segments("화자A", "화자B")
    names[:] = [propose("서정우", "서정우"), propose("서정우", "홍나래")]
    found, attempts = speakers.find_speakers(PEOPLE, spoken)
    assert [s.name for s in found] == ["서정우", "홍나래"]
    assert [a.call.type for a in attempts] == ["invalid", LLM_CALL.type]

    names[:] = [propose("서정우", "서정우")]
    found, attempts = speakers.find_speakers(PEOPLE, spoken)
    assert [s.name for s in found] == [None, None] and len(attempts) == 3

    found, attempts = speakers.find_speakers({"서정우": ""}, spoken)  # 화자가 참석자보다 많다
    assert [s.name for s in found] == ["서정우", "서정우"] and len(attempts) == 1


def test_quotes_are_whole_sentences() -> None:
    first = "첫 번째 문장은 처음부터 끝까지 이 사람이 말한 온전한 문장입니다."
    last = "두 번째 문장도 회의가 끝날 때쯤에 이 사람이 끝까지 말한 문장입니다."
    spoken = [
        Segment(0, "화자A", f"{first} 그런데 여기서 다른 사람이 끼어들어서 말이 끊겼고 그래서"),
        Segment(60, "화자B", "네"),
        Segment(62, "화자A", f"앞에서 끊긴 말이 여기에서 이어지기 때문에 보여 주면 안 되는 문장입니다. {last}"),
        Segment(100, "화자B", "말" * 300),
    ]
    one, two = speakers.quote("화자A", spoken).split("\n")
    assert one == f"00:00 “{first}”"
    assert two.endswith(f"“{last}”") and "01:02" < two[:5] < "01:40"

    cut = speakers.quote("화자B", spoken)  # 온전한 문장이 없으면 잘라서라도 보여 준다
    assert cut.startswith("01:40 “말") and cut.endswith("…”") and len(cut) < 140


def test_clock_and_file_checks() -> None:
    assert [speakers.clock(s) for s in (0.4, 75, 3725)] == ["00:00", "01:15", "1:02:05"]
    check_file("a.wav", 400_000_000)
    for name, size in (("a.m4a", 600_000_000), ("a.txt", 2_000_000), ("a", 1)):
        with pytest.raises(TranscriptError):
            check_file(name, size)


# --- 전사 서버 ---


def test_server_token_and_unknown_job(server: TestClient, engine: FakeEngine) -> None:
    url, good = f"/jobs/{uuid4()}", {"Authorization": "Bearer fake-speech-token"}

    assert server.put(url, content=b"x").status_code == 401
    assert server.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert server.get(url, headers=good).status_code == 404
    assert server.put(url, headers=good, content=b"").status_code == 400
    assert engine.calls == 0
    assert not list(server.app.state.folder.iterdir())  # 받다가 만 파일도 남기지 않는다


def test_server_shows_receiving(engine: FakeEngine) -> None:
    """실제 HTTP로 천천히 보내는 동안 조회하면 `receiving`이고, 처리는 한 번만 한다."""
    import uvicorn
    from server import create_app

    config = uvicorn.Config(create_app(lambda: engine, "t"), port=0, log_level="error")
    web = uvicorn.Server(config)
    thread = threading.Thread(target=web.run)
    thread.start()
    go_on = threading.Event()

    def slowly():
        yield b"first"
        assert go_on.wait(10)
        yield b"last"

    try:
        while not web.started:
            time.sleep(0.01)
        port = web.servers[0].sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/jobs/{uuid4()}"
        good = {"Authorization": "Bearer t"}
        with ThreadPoolExecutor(1) as executor:
            first = executor.submit(httpx.put, url, headers=good, content=slowly())
            until = time.monotonic() + 5
            while httpx.get(url, headers=good).status_code == 404 and time.monotonic() < until:
                time.sleep(0.01)
            seen = httpx.get(url, headers=good).json()["status"]
            again = httpx.put(url, headers=good, content=b"x").status_code
            go_on.set()
            assert (seen, again, first.result().status_code) == ("receiving", 409, 200)
        while httpx.get(url, headers=good).json()["status"] != "done":
            time.sleep(0.01)
        assert engine.calls == 1
    finally:
        go_on.set()
        web.should_exit = True
        thread.join(10)


def test_server_deletes_audio(server: TestClient) -> None:
    url, good = f"/jobs/{uuid4()}", {"Authorization": "Bearer fake-speech-token"}
    server.put(url, headers=good, content=b"x")

    while server.get(url, headers=good).json()["status"] != "done":
        time.sleep(0.01)
    time.sleep(0.05)

    assert not list(server.app.state.folder.iterdir())  # pyright: ignore
    assert server.delete(url, headers=good).status_code == 200
    assert server.get(url, headers=good).status_code == 404


# --- 평가 ---


def test_evaluation_result(recording: FakeServices, tmp_path: Path) -> None:
    from datetime import datetime

    (tmp_path / "P2.m4a").write_bytes(b"audio")
    heard = audio.hear("P2", audio.find_recording(tmp_path, "P2"))
    now = datetime.now().astimezone()
    state = {"meeting_id": "P2", "extraction": EXTRACTION, "calls": [LLM_CALL], "error": None}
    result = build_result(state, 1, now, now, heard)

    assert result.input_mode == "audio" and result.run.audio_split
    assert [m.step for m in result.run.models] == ["stt", "speaker_mapping", "extract"]
    assert result.run.metrics.llm_calls == 2 and result.run.metrics.stt_seconds is not None
    assert loader.load_meeting("P2", heard.transcript) == replace(loader.load_meeting("P2"), recorded=True)
