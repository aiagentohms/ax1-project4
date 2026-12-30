"""음성 확장의 사람 승인·중복 방지·실패 중단을 실제 서비스 없이 검증한다."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from members.myeongseok.src.archive_store import ArchiveStore
from members.myeongseok.src.audio_store import AudioStore
from members.myeongseok.src.audio_ui import mapping_modal
from members.myeongseok.src.audio_worker import audio_step, render_transcript
from members.myeongseok.src.control import Store
from members.myeongseok.src.drive_worker import archive_one
from members.myeongseok.src.extraction_store import ExtractionStore
from members.myeongseok.src.slack_config import SlackSettings
from members.myeongseok.src.slack_intake import IntakeStore
from members.myeongseok.src.speech_api import SpeechAPI, validate_utterances

ROWS = [{"start": 0.0, "end": 2.1, "speaker": 0, "text": "가상 녹음입니다."}]


@pytest.fixture
def setup(tmp_path):
    settings = SlackSettings(
        bot_token="test", signing_secret="test", team="T1", channel="C1", admin="U1"
    )
    intakes = IntakeStore(Store(tmp_path / "control.sqlite3"), settings)
    intakes.bootstrap()
    intakes.add_member("U2", "가상 참석자", "팀원")
    intake = intakes.enqueue(
        "E1", {"type": "file_shared", "channel_id": "C1", "file_id": "F1", "user_id": "U1"}
    )
    archives = ArchiveStore(intakes)
    jobs = AudioStore(archives)
    details = {"title": "주간 회의", "attendees": ["U1"], "approver": "U1"}
    with intakes.store.connect() as db:
        db.execute(
            "UPDATE slack_intakes SET filename='test.m4a',details=? WHERE id=?",
            (json.dumps(details), intake),
        )
    return jobs, archives, intake


def archive_audio(archives, intake):
    with archives.store.connect() as db:
        db.execute(
            "UPDATE slack_intakes SET status='APPROVED_FOR_PROCESSING' WHERE id=?", (intake,)
        )
    archives.claim()
    archives.prepare(intake, "raw1", "folder1", "digest1")
    archives.complete(intake)


def mapping_ready(jobs, archives, intake):
    archive_audio(archives, intake)
    jobs.claim()
    jobs.update(intake, status="MAPPING", result=json.dumps(ROWS), lease=0)


def test_no_audio_before_human_approval(setup):
    jobs, archives, intake = setup
    assert archives.claim() is None
    assert jobs.claim() is None
    assert ExtractionStore(archives).claim() is None


def test_slack_audio_archives_only_after_approval_and_never_decodes_as_text(
    setup, monkeypatch, tmp_path
):
    jobs, archives, intake = setup
    calls = []

    async def slack_call(method, **kwargs):
        return {
            "file": {"name": "virtual.m4a", "size": 100, "mode": "hosted", "url_private": "unused"}
        }

    monkeypatch.setattr("members.myeongseok.src.audio_config.enabled", lambda: True)
    monkeypatch.setattr("members.myeongseok.src.drive_worker.MEMBER", tmp_path)
    monkeypatch.setattr(
        "members.myeongseok.src.drive_worker.slack_download",
        lambda *args: calls.append("download") or "audio-digest",
    )
    monkeypatch.setattr(
        "members.myeongseok.src.drive_worker.upload_audio", lambda *args: calls.append("upload")
    )
    drive = SimpleNamespace(
        settings=SimpleNamespace(folder_id="folder1"),
        check_folder=lambda folder: None,
        create_folder=lambda identity, **kwargs: calls.append("folder"),
        generate_id=lambda: "raw1",
    )
    slack = SimpleNamespace(call=slack_call)
    assert not asyncio.run(archive_one(archives, slack, drive))
    assert calls == []
    with archives.store.connect() as db:
        db.execute(
            "UPDATE slack_intakes SET status='APPROVED_FOR_PROCESSING' WHERE id=?", (intake,)
        )
    assert asyncio.run(archive_one(archives, slack, drive))
    assert calls == ["folder", "download", "upload"]
    assert archives.intakes.get(intake)["status"] == "WAITING_TRANSCRIPTION"
    assert ExtractionStore(archives).claim() is None


def test_audio_archive_cannot_be_extracted(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)
    assert archives.intakes.get(intake)["status"] == "WAITING_TRANSCRIPTION"
    assert ExtractionStore(archives).claim() is None
    job = jobs.claim()
    assert job["raw_id"] == "raw1"
    assert jobs.claim() is None  # 선점 중인 음성을 중복 처리하지 않는다.


@pytest.mark.parametrize("actor,view", [("U2", "V1"), ("U1", "V2")])
def test_mapping_binds_actor_and_real_view(setup, actor, view):
    jobs, archives, intake = setup
    mapping_ready(jobs, archives, intake)
    nonce = jobs.open_form(intake, "U1")
    jobs.bind(nonce, "V1")
    with pytest.raises(PermissionError):
        jobs.save_mapping(nonce, view, actor, {"0": "U1"})
    assert jobs.get(intake)["status"] == "MAPPING"


def test_mapping_forbids_absent_and_unknown_people(setup):
    jobs, archives, intake = setup
    mapping_ready(jobs, archives, intake)
    nonce = jobs.open_form(intake, "U1")
    jobs.bind(nonce, "V1")
    with pytest.raises(ValueError):
        jobs.save_mapping(nonce, "V1", "U1", {"0": "U2"})
    jobs.save_mapping(nonce, "V1", "U1", {"0": "unknown"})
    jobs.save_mapping(nonce, "V1", "U1", {"0": "U1"})  # 소비된 제출은 변경하지 않는다.
    assert json.loads(jobs.get(intake)["mapping"]) == {"0": "unknown"}


def test_mapping_form_defaults_to_unknown(setup):
    jobs, archives, intake = setup
    mapping_ready(jobs, archives, intake)
    view = mapping_modal(jobs, intake, "U1")
    field = [block for block in view["blocks"] if block["type"] == "input"][0]
    assert field["element"]["initial_option"]["value"] == "unknown"
    assert {option["value"] for option in field["element"]["options"]} == {"unknown", "U1"}
    with pytest.raises(PermissionError):
        mapping_modal(jobs, intake, "U2")


def test_publish_replaces_canonical_transcript_but_preserves_raw(setup, monkeypatch, tmp_path):
    jobs, archives, intake = setup
    mapping_ready(jobs, archives, intake)
    nonce = jobs.open_form(intake, "U1")
    jobs.bind(nonce, "V1")
    jobs.save_mapping(nonce, "V1", "U1", {"0": "U1"})
    calls = []
    drive = SimpleNamespace(
        generate_id=lambda: "transcript1", upload=lambda *args: calls.append(args)
    )
    monkeypatch.setattr("members.myeongseok.src.audio_worker.MEMBER", tmp_path)
    assert audio_step(jobs, None, drive, None)
    assert len(calls) == 1
    assert calls[0][2] == f"주간 회의_전사본_{intake}.txt"
    assert archives.get(intake)["drive_id"] == "transcript1"
    assert jobs.get(intake)["raw_id"] == "raw1"
    assert jobs.get(intake)["status"] == "DONE"
    assert ExtractionStore(archives).claim()["intake"] == intake
    assert not audio_step(jobs, None, drive, None)


def test_server_result_saved_before_mapping_and_no_extract(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)
    calls = []

    def request(method, identity):
        calls.append(method)
        return {"status": "done", "utterances": ROWS}

    assert audio_step(jobs, SimpleNamespace(request=request), None, None)
    assert calls == ["GET", "DELETE"]
    assert jobs.get(intake)["status"] == "MAPPING"
    assert ExtractionStore(archives).claim() is None


def test_cache_cleanup_failure_preserves_published_success_and_does_not_upload_again(
    setup, monkeypatch, tmp_path
):
    from pathlib import Path

    jobs, archives, intake = setup
    mapping_ready(jobs, archives, intake)
    nonce = jobs.open_form(intake, "U1")
    jobs.bind(nonce, "V1")
    jobs.save_mapping(nonce, "V1", "U1", {"0": "U1"})
    monkeypatch.setattr("members.myeongseok.src.audio_worker.MEMBER", tmp_path)
    path = tmp_path / "data/audio" / (intake + ".audio")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"virtual audio")
    original = Path.unlink

    def locked(target, *args, **kwargs):
        if target == path:
            raise PermissionError("private file lock details")
        return original(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    calls = []
    drive = SimpleNamespace(
        generate_id=lambda: "transcript1", upload=lambda *args: calls.append(args)
    )
    assert audio_step(jobs, None, drive, None)
    job = jobs.get(intake)
    assert job["status"] == "DONE"
    assert job["last_error"] == "LocalAudioCleanupFailed"
    assert archives.intakes.get(intake)["status"] == "ARCHIVED"
    assert path.exists()
    assert not audio_step(jobs, None, drive, None)
    assert len(calls) == 1
    jobs.fail({**job, "status": "PUBLISH"}, OSError("late error from old worker"))
    assert jobs.get(intake)["status"] == "DONE"
    assert jobs.get(intake)["last_error"] == "LocalAudioCleanupFailed"


def test_connection_failures_stop_after_four(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)

    def request(*args):
        raise OSError("secret must not be recorded")

    for _ in range(4):
        assert audio_step(jobs, SimpleNamespace(request=request), None, None)
        with jobs.store.connect() as db:
            db.execute("UPDATE audio_jobs SET due=0")
    assert jobs.get(intake)["status"] == "FAILED"
    assert jobs.get(intake)["last_error"] == "OSError"
    assert not audio_step(jobs, None, None, None)


def test_invalid_result_stops_before_delete_or_extraction(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)
    calls = []

    def request(method, identity):
        calls.append(method)
        return {"status": "done", "utterances": [{**ROWS[0], "start": float("nan")}]}

    assert audio_step(jobs, SimpleNamespace(request=request), None, None)
    assert calls == ["GET"]
    assert jobs.get(intake)["status"] == "FAILED"
    assert ExtractionStore(archives).claim() is None


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:8100",
        "https://127.0.0.1:8100",
        "http://127.0.0.1:8100@evil.com",
        "http://127.0.0.1:8100/path",
    ],
)
def test_speech_token_never_sent_to_arbitrary_url(url):
    with pytest.raises(ValueError):
        SpeechAPI(url, "dummy")


def test_unknown_speaker_is_not_guessed():
    data = render_transcript(ROWS, {"0": "unknown"}, [])
    assert "이름 미확인" in data.decode()
    with pytest.raises(ValueError):
        validate_utterances([{**ROWS[0], "end": -1}])


def test_large_audio_is_uploaded_in_bounded_chunks(tmp_path, monkeypatch):
    from members.myeongseok.src.audio_transfer import digest_file, upload_audio

    path = tmp_path / "demo.m4a"
    path.write_bytes(b"x" * (9 * 1024 * 1024))
    digest = digest_file(path)
    ranges = []
    remote = {
        "parents": ["folder"],
        "md5Checksum": digest,
        "appProperties": {"dispatch_intake": "intake"},
    }
    queried = []

    def metadata(identity):
        queried.append(identity)
        return None if len(queried) == 1 else remote

    def handler(request):
        if request.method == "POST":
            return httpx.Response(
                200,
                headers={
                    "Location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=dummy"
                },
            )
        ranges.append((request.headers["content-range"], len(request.content)))
        return httpx.Response(308 if len(ranges) == 1 else 200)

    original = httpx.Client
    monkeypatch.setattr(
        "members.myeongseok.src.audio_transfer.httpx.Client",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )
    drive = SimpleNamespace(
        metadata=metadata, credentials=SimpleNamespace(valid=True, token="dummy")
    )
    upload_audio(drive, "identity", "folder", "demo.m4a", path, "intake", digest)
    assert [size for _, size in ranges] == [8 * 1024 * 1024, 1024 * 1024]
    assert ranges[-1][0].endswith("/9437184")


def test_upload_recovery_reuses_verified_identity_without_another_upload(tmp_path, monkeypatch):
    from members.myeongseok.src.audio_transfer import digest_file, upload_audio

    path = tmp_path / "demo.m4a"
    path.write_bytes(b"dummy")
    digest = digest_file(path)
    remote = {
        "parents": ["folder"],
        "md5Checksum": digest,
        "appProperties": {"dispatch_intake": "intake"},
    }
    monkeypatch.setattr(
        "members.myeongseok.src.audio_transfer.httpx.Client",
        lambda **kwargs: pytest.fail("no upload"),
    )
    upload_audio(
        SimpleNamespace(metadata=lambda identity: remote),
        "identity",
        "folder",
        "demo.m4a",
        path,
        "intake",
        digest,
    )


def test_changed_original_prevents_transcription_submission(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)
    calls = []

    def request(method, identity):
        calls.append(method)
        return {"status": "missing"}

    drive = SimpleNamespace(
        metadata=lambda identity: {"md5Checksum": "changed", "parents": ["folder1"]}
    )
    audio_step(jobs, SimpleNamespace(request=request), None, drive)
    assert calls == ["GET"]
    assert jobs.get(intake)["status"] == "FAILED"


def test_server_loss_has_two_upload_limit(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)
    jobs.claim()
    jobs.update(intake, uploads=2, lease=0)
    calls = []

    def request(method, identity):
        calls.append(method)
        return {"status": "missing"}

    audio_step(jobs, SimpleNamespace(request=request), None, None)
    assert calls == ["GET"]
    assert jobs.get(intake)["status"] == "FAILED"


def test_unending_transcription_reaches_deadline_without_another_call(setup):
    jobs, archives, intake = setup
    archive_audio(archives, intake)
    jobs.claim()
    with jobs.store.connect() as db:
        db.execute("UPDATE audio_jobs SET polls=720,lease=0")
    assert not audio_step(jobs, None, None, None)
    assert jobs.get(intake)["status"] == "FAILED"
