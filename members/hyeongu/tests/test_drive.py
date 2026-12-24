"""등록을 끝낸 회의의 대본과 녹음을 Google Drive에 저장하기."""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fakes import FakeServices, Killed, google_error
from support import REGISTERED, SCRIPT, SlackUser, at_once, logs, message_ts, status_of
from test_speech import engine, names, recording, server, transcript_of  # noqa: F401  # fixture

from hyeongu.core.config import settings
from hyeongu.core.db import open_pool
from hyeongu.core.meetings import Person, create_project
from hyeongu.integrations import drive, drive_login
from hyeongu.workflow import archive, runner

FOLDER = "Dispatch/2027-02-23 [시험] 봄 워크숍"
SCRIPT_FILE, AUDIO_FILE = f"{FOLDER}/대본.txt", f"{FOLDER}/녹음.m4a"
TIMEOUT = httpx.ReadTimeout("[주입] 응답 없음")


@pytest.fixture(autouse=True)
def connected(services: FakeServices, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_drive_token_file", "none.json")
    monkeypatch.setattr(drive, "access_token", lambda: "fake-drive")
    with open_pool() as pool, pool.connection() as conn:  # 가짜 Drive는 시험마다 비어 있다
        conn.execute("DELETE FROM external_items WHERE service = 'drive'")


def approve(boss: SlackUser) -> UUID:
    run_id = boss.submit_meeting()
    boss.press(run_id, "approve")
    assert status_of(run_id) == "SUCCEEDED"

    return run_id


def message(services: FakeServices, run_id: UUID) -> str:
    return json.dumps(services.messages[message_ts(run_id, "approval")], ensure_ascii=False)


def test_t1_transcript_is_saved(boss: SlackUser, services: FakeServices) -> None:
    run_id = approve(boss)

    assert services.drive_paths() == {
        "Dispatch": None,
        FOLDER: None,
        SCRIPT_FILE: SCRIPT.encode(),
    }
    assert services.live() == REGISTERED
    text = message(services, run_id)
    assert "등록 완료" in text and "Google Drive에서 회의 파일 보기" in text


def test_t1_recording_is_saved(boss: SlackUser, recording: FakeServices) -> None:  # noqa: F811
    run_id = approve(boss)
    saved = recording.drive_paths()

    assert saved[AUDIO_FILE] == b"audio"
    assert saved[SCRIPT_FILE] == transcript_of(run_id).encode()


def test_t2_nothing_before_approval_or_after_reject(
    boss: SlackUser, services: FakeServices
) -> None:
    run_id = boss.submit_meeting()
    assert services.drive == {}

    boss.press(run_id, "reject")
    assert services.drive == {}


def test_t7_nothing_when_undone(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    services.fail("calendar.create", httpx.Response(400, json={"error": {"message": "[주입]"}}))
    boss.press(run_id, "approve")

    assert status_of(run_id) == "COMPENSATED"
    assert services.drive == {}


def test_not_connected(
    boss: SlackUser, services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "google_drive_token_file", None)
    run_id = approve(boss)

    assert services.drive == {}
    assert "Drive" not in message(services, run_id)


def test_project_folder_is_shared(boss: SlackUser, services: FakeServices) -> None:
    """같은 프로젝트의 회의는 같은 폴더에 모인다."""
    with open_pool() as pool:
        project_id = create_project(pool, "[시험] 독서 모임", [Person("서정우")], "U0BOSS")
        runs = [boss.submit_meeting(), boss.submit_meeting()]
        with pool.connection() as conn:
            for number, run_id in enumerate(runs):
                conn.execute(
                    """
                    UPDATE meetings SET project_id = %s, title = %s
                    WHERE meeting_id = (SELECT meeting_id FROM runs WHERE run_id = %s)
                    """,
                    (project_id, f"{number}차", run_id),
                )
        assert all(archive.archive(pool, run_id) for run_id in runs)

    base = "Dispatch/[시험] 독서 모임"
    files = {path for path, content in services.drive_paths().items() if content is not None}
    assert files == {f"{base}/2027-02-23 {number}차/대본.txt" for number in (0, 1)}


@pytest.mark.parametrize("kind", ["drive.folder", "drive.upload"])
@pytest.mark.parametrize("processed", [True, False])
def test_t6_answer_lost(
    boss: SlackUser, services: FakeServices, kind: str, processed: bool
) -> None:
    """응답을 잃으면 조회한다. 없으면 실패로 남기고, 다시 저장해도 하나만 생긴다."""
    services.fail(kind, TIMEOUT, processed=processed)
    run_id = approve(boss)

    assert services.live() == REGISTERED
    if not processed:
        assert SCRIPT_FILE not in services.drive_paths()
        assert "저장하지 못했습니다" in message(services, run_id)
        assert runner.archive_again(run_id)

    assert services.drive_paths()[SCRIPT_FILE] == SCRIPT.encode()
    assert "회의 파일 보기" in message(services, run_id)


def test_t4_saved_only_once(boss: SlackUser, recording: FakeServices) -> None:  # noqa: F811
    run_id = approve(boss)
    before = recording.count("drive.upload"), recording.count("slack.download")
    at_once(3, lambda: runner.archive_again(run_id))

    assert before == (recording.count("drive.upload"), recording.count("slack.download"))
    assert len(recording.drive_paths()) == 4


@pytest.mark.parametrize("kind", ["drive.folder", "drive.upload"])
def test_t4_killed_right_after_write(boss: SlackUser, services: FakeServices, kind: str) -> None:
    run_id = boss.submit_meeting()
    services.fail(kind, Killed(), processed=True)
    with pytest.raises(Killed):
        runner.resume(run_id, "approve", "U0BOSS")

    assert status_of(run_id) == "SUCCEEDED"  # 등록은 이미 끝났다
    assert runner.archive_again(run_id)
    assert services.drive_paths()[SCRIPT_FILE] == SCRIPT.encode()


def test_t4_folder_made_by_another_meeting(boss: SlackUser, services: FakeServices) -> None:
    """두 회의가 같은 폴더를 동시에 만들어, 조회한 뒤에 다른 쪽이 먼저 만들었다."""
    services.fail("drive.folder", google_error(409, "[주입]"), processed=True)
    approve(boss)

    assert services.drive_paths()[SCRIPT_FILE] == SCRIPT.encode()


def test_deleted_recording_and_folder(boss: SlackUser, recording: FakeServices) -> None:  # noqa: F811
    """Slack에서 녹음을 지웠으면 대본만 남고, 지운 폴더는 다시 만든다."""
    run_id = boss.submit_meeting()
    recording.fail("slack.download", httpx.Response(404, json={}))
    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert SCRIPT_FILE in recording.drive_paths() and AUDIO_FILE not in recording.drive_paths()
    assert logs(run_id, "archive_failed")

    for file in recording.drive.values():
        file["trashed"] = True
    second = approve(boss)
    assert "회의 파일 보기" in message(recording, second)
    assert {"Dispatch", FOLDER, SCRIPT_FILE, AUDIO_FILE} == recording.drive_paths().keys()


def test_damaged_upload_is_reported(
    boss: SlackUser, services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = services.save_drive
    monkeypatch.setattr(services, "save_drive", lambda body, data: save(body, data and data[:-1]))
    run_id = approve(boss)

    assert "원본과 다릅니다" in logs(run_id, "archive_failed")[0]["error"]


def test_login_keeps_token_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """토큰은 저장소 밖의 파일에만 쓰고 화면에 보여 주지 않는다."""
    credentials = SimpleNamespace(refresh_token="secret", to_json=lambda: '{"a": "secret"}')
    flow = SimpleNamespace(run_local_server=lambda **_: credentials)
    monkeypatch.setattr(
        drive_login,
        "InstalledAppFlow",
        SimpleNamespace(from_client_secrets_file=lambda *_: flow),
    )
    monkeypatch.setattr(settings, "google_drive_token_file", str(tmp_path / "a" / "token.json"))
    saved = drive_login.login(tmp_path / "client.json")

    assert "secret" in saved.read_text(encoding="utf-8")
    assert "secret" not in capsys.readouterr().out

    inside = drive_login.ROOT / "members/hyeongu/token.json"
    monkeypatch.setattr(settings, "google_drive_token_file", str(inside))
    with pytest.raises(SystemExit, match="저장소 밖"):
        drive_login.login(tmp_path / "client.json")
