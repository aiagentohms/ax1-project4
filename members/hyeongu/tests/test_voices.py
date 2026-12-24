"""목소리 기억. 전사 서버와 회의 서버는 진짜 코드이고, 목소리 특징만 가짜 숫자다."""

import json
from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import numpy as np
import pytest
import voices as features  # speech/voices.py
from fakes import FakeServices, Killed
from support import LLM_CALL, SlackUser, logs, message_ts, query, status_of
from test_speech import SPOKEN, FakeEngine, next_run, propose, transcript_of
from test_speech import engine, names, recording, replies, server  # noqa: F401

from hyeongu.core import meetings, voices
from hyeongu.core.config import settings
from hyeongu.core.db import open_pool
from hyeongu.core.meetings import NewMeeting, Person, create_project, end_project
from hyeongu.core.runs import create_run
from hyeongu.extraction import speakers
from hyeongu.models import ProposedChanges
from hyeongu.workflow import changes, intake, runner

BOSS = "U0BOSS"
STORED = "SELECT label, name FROM speaker_voices JOIN runs USING (meeting_id) WHERE run_id = %s"


def heard(*order: int) -> dict[str, Any]:
    """말한 순서대로, 각 화자의 목소리가 몇 번째 사람의 것인지. 가짜 전사 서버의 번호는 3부터 거꾸로다."""
    vectors = np.eye(6) + 0.02
    return {"model": "m@1", "speakers": {str(3 - i): list(vectors[n]) for i, n in enumerate(order)}}


@pytest.fixture
def project(
    recording: FakeServices,  # noqa: F811
    engine: FakeEngine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> UUID:
    monkeypatch.setattr(settings, "voice_memory", True)
    nothing = (ProposedChanges(changes=[], repeats=[]), LLM_CALL)
    monkeypatch.setattr(changes, "find_changes_with_llm", lambda *_: nothing)
    engine.voices = heard(0, 1, 2, 3)

    with open_pool() as pool:
        project_id = create_project(pool, f"[시험] {uuid4()}", [Person(n) for n in SPOKEN], BOSS)
    assert project_id

    return project_id


def receive(project_id: UUID | None, came: Sequence[str] = SPOKEN) -> tuple[UUID, NewMeeting]:
    people = [Person(name) for name in came]
    meeting = NewMeeting(
        f"slack-{uuid4()}", project_id, "회의", date(2027, 2, 23), people, None, BOSS, "F1", BOSS
    )
    with open_pool() as pool:
        meetings.save_meeting(pool, meeting)
        run_id, _ = create_run(pool, meeting.meeting_id, meeting.meeting_id, BOSS)

    return run_id, meeting


def hold(project_id: UUID | None, came: Sequence[str] = SPOKEN) -> UUID:
    run_id, meeting = receive(project_id, came)
    intake.process_meeting(run_id, meeting)
    assert status_of(run_id) == "WAITING_APPROVAL"

    return run_id


def stored(run_id: UUID) -> dict[str, str | None]:
    return {row["label"]: row["name"] for row in query(STORED, run_id)}


def shown(services: FakeServices, run_id: UUID) -> str:
    return json.dumps(services.messages[message_ts(run_id, "approval")], ensure_ascii=False)


RIGHT = {f"화자{letter}": name for letter, name in zip("ABCD", SPOKEN)}


def test_t1_next_meeting_knows_the_voices(
    boss: SlackUser, recording: FakeServices, names: list, project: UUID  # noqa: F811
) -> None:
    """AI가 이름을 틀리게 붙여도, 기억한 목소리로 바로잡는다."""
    first = hold(project)
    assert "승인하면 이 이름으로 목소리를 기억합니다" in shown(recording, first)
    assert "대화로 짐작" in shown(recording, first)
    assert set(stored(first).values()) == {None}  # 승인 전에는 비교에 쓰지 않는다
    boss.press(first, "approve")
    assert status_of(first) == "SUCCEEDED" and stored(first) == RIGHT

    names[:] = [propose(*reversed(SPOKEN))]
    second = hold(project)
    assert transcript_of(second) == transcript_of(first)
    assert "목소리로 확인" in shown(recording, second)
    assert "대화로 짐작" not in shown(recording, second)
    assert not logs(second, "speaker_mapping")  # 모두 알아보면 LLM에 묻지 않는다


def test_only_corrected_names_are_remembered(
    boss: SlackUser, names: list, project: UUID, replies: list  # noqa: F811
) -> None:
    one, two, *rest = SPOKEN
    names[:] = [propose(two, one, *rest)]
    wrong = hold(project)
    boss.press(wrong, "rename", names=dict(enumerate(SPOKEN, start=1)))
    new = next_run(wrong)
    assert set(stored(new).values()) == {None}  # 이름을 고쳐 다시 분석해도 목소리는 남는다

    boss.press(new, "approve")
    assert stored(new) == RIGHT


def test_unsure_voices_go_to_the_llm(
    boss: SlackUser,
    engine: FakeEngine,  # noqa: F811
    recording: FakeServices,  # noqa: F811
    names: list,  # noqa: F811
    project: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """모르는 목소리만 LLM이 짐작하고, 목소리로 확인한 이름은 LLM이 바꾸지 못한다."""
    boss.press(hold(project), "approve")
    engine.voices = heard(0, 1, 5, 3)  # 화자C는 처음 듣는 목소리다
    asked = []
    ask = speakers.ask_llm
    monkeypatch.setattr(speakers, "ask_llm", lambda text, n: (asked.append(text), ask(text, n))[1])

    second = hold(project)
    assert f"\n{SPOKEN[0]}: " in asked[0] and "\n화자C: " in asked[0] and "화자A" not in asked[0]
    assert logs(second, "voices_recognized")[0]["detail"]["names"] == {
        label: name for label, name in RIGHT.items() if label != "화자C"
    }
    assert shown(recording, second).count("목소리로 확인") == 3

    names[:] = [propose(None, None, SPOKEN[0], None)]  # 이미 확인한 사람의 이름을 또 붙이려 한다
    third = hold(project)
    assert "화자C: " in transcript_of(third) and f"] {SPOKEN[0]}: " in transcript_of(third)


def test_absent_member_is_not_named(boss: SlackUser, project: UUID) -> None:
    """목소리가 비슷해도 참석자로 적지 않은 사람의 이름은 붙이지 않는다."""
    boss.press(hold(project), "approve")
    second = hold(project, SPOKEN[1:])

    assert f"] {SPOKEN[0]}: " not in transcript_of(second)
    assert "화자A" not in logs(second, "voices_recognized")[0]["detail"]["names"]


def test_rejected_and_failed_voices_are_deleted(
    boss: SlackUser, project: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejected = hold(project)
    boss.press(rejected, "reject")
    assert status_of(rejected) == "REJECTED" and stored(rejected) == {}

    def broken(*args: object) -> None:
        assert len(stored(run_id)) == 4  # 업무를 뽑기 전에 이미 넣어 두었다
        raise RuntimeError("[주입]")

    monkeypatch.setattr(intake, "run_analysis", broken)
    run_id, meeting = receive(project)
    intake.process_meeting(run_id, meeting)
    assert status_of(run_id) == "FAILED" and stored(run_id) == {}


def test_nothing_is_made_without_consent(
    boss: SlackUser, engine: FakeEngine, project: UUID, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """설정을 켜지 않았거나 프로젝트가 없으면 특징을 만들라고 하지도 않는다."""
    monkeypatch.setattr(settings, "voice_memory", False)
    off = hold(project)
    monkeypatch.setattr(settings, "voice_memory", True)
    single = hold(None)

    assert engine.asked == [False, False]
    assert stored(off) == stored(single) == {}


def test_turn_off_one_person(boss: SlackUser, engine: FakeEngine, project: UUID) -> None:  # noqa: F811
    first = hold(project)
    boss.press(first, "approve")
    waiting = hold(project)

    with open_pool() as pool:
        title = meetings.get_project(pool, project).name
        assert not voices.set_voice(pool, title, "외부인", False)
        assert voices.set_voice(pool, title, SPOKEN[0], False)
        assert (title, SPOKEN[0], 0, True) in voices.list_voices(pool)

    assert SPOKEN[0] not in stored(first).values() and len(stored(first)) == 3
    assert stored(waiting) == {}
    third = hold(project)
    boss.press(third, "approve")
    assert SPOKEN[0] not in stored(third).values() and len(stored(third)) == 3

    with open_pool() as pool:
        assert end_project(pool, project, BOSS) is None
    assert stored(first) == stored(third) == {}


@pytest.mark.parametrize(
    "broken",
    [{}, {"model": "m@1"}, {"model": "m@1", "speakers": {"3": [0, 0]}}, {"model": "m", "speakers": 1}],
)
def test_broken_voices_do_not_stop(engine: FakeEngine, project: UUID, broken: dict) -> None:  # noqa: F811
    """전사 서버가 예전 코드이거나 특징을 만들지 못했으면, 전처럼 대화로만 짐작한다."""
    engine.voices = broken

    assert stored(hold(project)) == {}


def test_t4_killed_before_transcript(
    boss: SlackUser, engine: FakeEngine, project: UUID, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    run_id, meeting = receive(project)

    def killed(*args: object) -> None:
        raise Killed()

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(intake, "save_transcript", killed)
        intake.process_meeting(run_id, meeting)

    runner.continue_run(run_id, BOSS)
    boss.press(run_id, "approve")
    assert engine.calls == 1 and stored(run_id) == RIGHT


def test_failure_does_not_undo_registration(
    boss: SlackUser, project: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(voices, "remember", lambda *_: 1 / 0)
    run_id = hold(project)
    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"


def test_closest_needs_a_clear_winner() -> None:
    memory = {"가": [1.0, 0.0], "나": [0.0, 1.0]}

    assert voices.closest([0.9, 0.1], memory) == "가"
    assert voices.closest([0.72, 0.69], memory) is None  # 둘 다 비슷하다
    assert voices.closest([0.6, 0.0], memory) is None  # 기준보다 낮다
    assert voices.closest([1.0, 0.0], {}) is None


def test_features_use_only_solo_speech() -> None:
    """겹쳐 말한 부분은 빼고, 말이 10초가 안 되는 화자는 특징을 만들지 않는다."""
    turns = [
        {"start": 0.0, "end": 14.0, "speaker": 0},
        {"start": 6.0, "end": 8.0, "speaker": 1},
        {"start": 20.0, "end": 28.0, "speaker": 1},
    ]
    assert features.alone_parts(turns, 0) == [(0.0, 6.0), (8.0, 14.0)]

    made = features.describe_voices(
        np.ones(30 * features.RATE, np.float32), turns, lambda clip: np.array([3.0, 4.0])
    )
    assert made["speakers"] == {"0": [0.6, 0.8]}
