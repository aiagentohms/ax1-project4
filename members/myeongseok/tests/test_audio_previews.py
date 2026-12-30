"""음성 샘플의 승인 경계·중복 방지·실패 격리를 확인한다."""

import asyncio
from types import SimpleNamespace

import pytest

from members.myeongseok.src import audio_previews as previews
from members.myeongseok.src.audio_ui import mapping_modal
from members.myeongseok.src.audio_worker import notify_audio
from members.myeongseok.tests.test_audio import mapping_ready, setup  # noqa: F401


def ready(setup, tmp_path, monkeypatch):
    jobs, archives, intake = setup
    mapping_ready(jobs, archives, intake)
    monkeypatch.setattr(previews, "MEMBER", tmp_path)
    original = tmp_path / "data/audio" / (intake + ".audio")
    original.parent.mkdir(parents=True)
    original.write_bytes(b"original audio")
    digest = previews.digest_file(original)
    with jobs.store.connect() as db:
        db.execute("UPDATE audio_jobs SET raw_digest=? WHERE intake=?", (digest, intake))
    calls = []
    drive = SimpleNamespace(
        metadata=lambda _: {"parents": ["folder1"], "md5Checksum": digest},
        generate_id=lambda: calls.append("new-id") or "sample1",
    )
    monkeypatch.setattr(
        previews,
        "cut",
        lambda source, dest, start, end: (
            dest.parent.mkdir(parents=True, exist_ok=True),
            dest.write_bytes(b"sample mp3"),
        ),
    )
    monkeypatch.setattr(previews, "upload_audio", lambda *args: calls.append(args))
    return jobs, intake, drive, calls


def test_segments_choose_longer_utterance_but_cap_at_ten_seconds():
    rows = [
        {"start": 0, "end": 0.3, "speaker": 0, "text": "네"},
        {"start": 2, "end": 27, "speaker": 0, "text": "충분히 긴 발언"},
        {"start": 28, "end": 32, "speaker": 1, "text": "다른 화자의 발언"},
    ]
    parts = previews.segments(rows)
    assert [(p["speaker"], p["start"], p["end"]) for p in parts] == [(0, 2, 12), (1, 28, 32)]


def test_unapproved_audio_never_generates_samples(setup):
    jobs, _, _ = setup
    drive = SimpleNamespace(generate_id=lambda: pytest.fail("승인 전 외부 생성"))
    assert not previews.prepare_one(jobs, drive, drive)


def test_preview_upload_is_persistent_and_not_repeated(setup, tmp_path, monkeypatch):
    jobs, intake, drive, calls = ready(setup, tmp_path, monkeypatch)
    assert previews.prepare_one(jobs, drive, drive)
    sample = previews.listing(jobs, intake)[0]
    assert sample["status"] == "DONE"
    assert sample["file_id"] == "sample1"
    assert sample["attempts"] == 1
    assert not previews.prepare_one(jobs, drive, drive)
    assert len(calls) == 2
    assert jobs.get(intake)["status"] == "MAPPING"
    assert not list((tmp_path / "data/audio_previews").glob("*.mp3"))
    view = mapping_modal(jobs, intake, "U1")
    buttons = [b["accessory"] for b in view["blocks"] if "accessory" in b]
    assert buttons[0]["url"] == "https://drive.google.com/file/d/sample1/view"
    assert buttons[0]["action_id"] == "audio_preview_0"
    assert len([b for b in view["blocks"] if b["type"] == "input"]) == 1


def test_changed_raw_file_disables_only_preview(setup, tmp_path, monkeypatch):
    jobs, intake, drive, calls = ready(setup, tmp_path, monkeypatch)
    drive.metadata = lambda _: {"parents": ["folder1"], "md5Checksum": "changed"}
    assert previews.prepare_one(jobs, drive, drive)
    assert previews.listing(jobs, intake)[0]["status"] == "FAILED"
    assert jobs.get(intake)["status"] == "MAPPING"
    assert calls == []
    assert mapping_modal(jobs, intake, "U1")["callback_id"] == "audio_mapping"


def test_upload_response_loss_reuses_file_id_and_stops_after_two_attempts(
    setup, tmp_path, monkeypatch
):
    jobs, intake, drive, calls = ready(setup, tmp_path, monkeypatch)
    identities = []

    def lose_response(*args):
        identities.append(args[1])
        raise OSError("가상 오류 본문은 기록하지 않음")

    monkeypatch.setattr(previews, "upload_audio", lose_response)
    assert previews.prepare_one(jobs, drive, drive)
    with jobs.store.connect() as db:
        db.execute("UPDATE audio_previews SET due=0")
    assert previews.prepare_one(jobs, drive, drive)
    assert not previews.prepare_one(jobs, drive, drive)
    assert identities == ["sample1", "sample1"]
    assert calls == ["new-id"]
    record = previews.listing(jobs, intake)[0]
    assert record["status"] == "FAILED" and record["last_error"] == "OSError"
    assert jobs.get(intake)["status"] == "MAPPING"


def test_expired_final_attempt_falls_back_to_text(setup, tmp_path, monkeypatch):
    jobs, intake, drive, _ = ready(setup, tmp_path, monkeypatch)
    previews.prepare_one(jobs, drive, drive)
    with jobs.store.connect() as db:
        db.execute("UPDATE audio_previews SET status='RUNNING',attempts=2,lease=0")
    assert not previews.prepare_one(jobs, drive, drive)
    assert previews.listing(jobs, intake)[0]["status"] == "FAILED"


def test_notification_waits_until_pending_samples_are_done(setup, tmp_path, monkeypatch):
    jobs, intake, drive, _ = ready(setup, tmp_path, monkeypatch)
    previews.prepare_one(jobs, drive, drive)
    with jobs.store.connect() as db:
        db.execute("UPDATE audio_previews SET status='PENDING'")
    slack = SimpleNamespace(call=lambda *args, **kwargs: pytest.fail("샘플 준비 전 알림"))
    assert not asyncio.run(notify_audio(jobs, slack))
    assert jobs.get(intake)["notice_attempts"] == 0


def test_cutter_bounds_protocol_timeout_and_output(tmp_path, monkeypatch):
    calls = []
    output = tmp_path / "sample.mp3"

    def run(command, **kwargs):
        calls.append((command, kwargs))
        output.write_bytes(b"small sample")

    monkeypatch.setattr(previews.subprocess, "run", run)
    previews.cut(tmp_path / "original.wav", output, 5, 15)
    command, options = calls[0]
    assert command[command.index("-protocol_whitelist") + 1] == "file"
    assert command[command.index("-t") + 1] == "10"
    assert options["timeout"] == 45 and options["capture_output"]
    with pytest.raises(ValueError):
        previews.cut(tmp_path / "original.wav", output, 0, 11)
