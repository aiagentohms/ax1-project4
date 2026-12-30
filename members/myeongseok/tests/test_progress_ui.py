"""진행 안내의 상태 구분·스팸 방지·알림 실패 격리를 검사한다."""

import asyncio
from types import SimpleNamespace

import pytest

from members.myeongseok.src.extraction_store import ExtractionStore
from members.myeongseok.src.progress_ui import Progress, phase
from members.myeongseok.src.review_store import Reviews
from members.myeongseok.tests.test_audio import setup  # noqa: F401


def record(**values):
    return {
        "status": "APPROVED_FOR_PROCESSING",
        "audio": None,
        "archive": None,
        "extract": None,
        "review": None,
        "registration": None,
        "samples_pending": 0,
        **values,
    }


@pytest.mark.parametrize(
    "values,key,active",
    [
        ({}, "archiving", True),
        ({"audio": "WAITING"}, "transcribing", True),
        ({"audio": "MAPPING", "samples_pending": 1}, "samples", True),
        ({"audio": "MAPPING"}, "speakers", False),
        ({"extract": "LLM_STARTED"}, "extracting", True),
        ({"status": "WAITING_REVIEW"}, "reviewing", False),
        ({"review": "APPROVAL_QUEUED"}, "approving", True),
        ({"review": "APPROVED", "registration": "READY"}, "registering", True),
        ({"registration": "SUCCEEDED"}, "registered", False),
        ({"registration": "COMPENSATING"}, "compensating", True),
        ({"registration": "MANUAL_REQUIRED"}, "manual", False),
        ({"review": "REJECTED"}, "rejected", False),
        ({"extract": "FAILED"}, "extract-failed", False),
    ],
)
def test_phase_reflects_real_state_without_fake_percentage(values, key, active):
    result = phase(record(**values))
    assert result[0] == key and result[2] is active
    assert "%" not in result[1]


def initialize(setup, status="APPROVED_FOR_PROCESSING"):
    jobs, archives, intake = setup
    Reviews(ExtractionStore(archives))
    with jobs.store.connect() as db:
        db.execute("UPDATE slack_intakes SET status=?,message_ts='1' WHERE id=?", (status, intake))
    return Progress(jobs.store), jobs, intake


def test_one_progress_message_updates_to_human_wait_without_repeat(setup):
    progress, jobs, intake = initialize(setup)
    calls = []

    async def call(method, **kwargs):
        calls.append((method, kwargs))
        return {"ts": "progress1"}

    slack = SimpleNamespace(call=call)
    assert asyncio.run(progress.tick(slack))
    assert not asyncio.run(progress.tick(slack))
    with jobs.store.connect() as db:
        db.execute("UPDATE slack_intakes SET status='WAITING_REVIEW' WHERE id=?", (intake,))
    progress.next_poll = 0
    assert asyncio.run(progress.tick(slack))
    assert [c[0] for c in calls] == ["chat.postMessage", "chat.update"]
    assert calls[0][1]["thread_ts"] == "1"
    assert calls[1][1]["ts"] == "progress1"
    assert "✋" in calls[1][1]["text"]
    progress.next_poll = 0
    assert not asyncio.run(progress.tick(slack))


@pytest.mark.parametrize("status", ["SUCCEEDED", "REJECTED", "WAITING_REVIEW", "WAITING_INFO"])
def test_old_complete_and_waiting_work_is_not_backfilled(setup, status):
    progress, _, _ = initialize(setup, status)
    slack = SimpleNamespace(call=lambda *a, **kw: pytest.fail("과거 일괄 알림"))
    assert not asyncio.run(progress.tick(slack))


def test_uncertain_first_post_is_not_sent_again_or_changes_work(setup):
    progress, jobs, intake = initialize(setup)
    calls = []

    async def call(method, **kwargs):
        calls.append(method)
        raise OSError("로그에 저장하면 안 되는 임의 내용")

    slack = SimpleNamespace(call=call)
    assert asyncio.run(progress.tick(slack))
    progress.next_poll = 0
    assert not asyncio.run(progress.tick(slack))
    assert calls == ["chat.postMessage"]
    assert jobs.intakes.get(intake)["status"] == "APPROVED_FOR_PROCESSING"
    with jobs.store.connect() as db:
        row = db.execute("SELECT * FROM progress_messages").fetchone()
    assert row["last_error"] == "OSError" and row["disabled"] == 1


def test_terminal_update_retries_are_bounded_and_survive_restart(setup):
    progress, jobs, intake = initialize(setup)

    async def good(method, **kwargs):
        return {"ts": "progress1"}

    asyncio.run(progress.tick(SimpleNamespace(call=good)))
    with jobs.store.connect() as db:
        db.execute("UPDATE slack_intakes SET status='REJECTED' WHERE id=?", (intake,))
    calls = []

    async def bad(method, **kwargs):
        calls.append(method)
        raise OSError("가상 오류")

    for _ in range(5):
        progress = Progress(jobs.store)
        with jobs.store.connect() as db:
            db.execute("UPDATE progress_messages SET due=0")
        asyncio.run(progress.tick(SimpleNamespace(call=bad)))
    assert calls == ["chat.update"] * 4
    assert jobs.intakes.get(intake)["status"] == "REJECTED"


def test_running_heartbeat_is_no_more_than_once_a_minute(setup, monkeypatch):
    progress, _, _ = initialize(setup)
    clock = [1000.0]
    monkeypatch.setattr("members.myeongseok.src.progress_ui.time.time", lambda: clock[0])
    calls = []

    async def call(method, **kwargs):
        calls.append(kwargs["text"])
        return {"ts": "progress1"}

    slack = SimpleNamespace(call=call)
    asyncio.run(progress.tick(slack))
    clock[0] = 1059
    assert not asyncio.run(progress.tick(slack))
    clock[0] = 1061
    assert asyncio.run(progress.tick(slack))
    assert len(calls) == 2 and "1분 경과" in calls[1]
