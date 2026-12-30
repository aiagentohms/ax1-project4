"""실제 Google·Slack 없이 보관 승인 경계와 장애 복구를 검사합니다."""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace

import httpx
import pytest

from members.myeongseok.src.archive_store import ArchiveStore
from members.myeongseok.src.control import Store
from members.myeongseok.src.drive_api import MAX_BYTES, DriveAPI, DriveFailure, DriveSettings
from members.myeongseok.src.drive_worker import archive_one, notify_one
from members.myeongseok.src.slack_api import SlackAPI, SlackFailure
from members.myeongseok.src.slack_config import SlackSettings
from members.myeongseok.src.slack_intake import IntakeStore


class Slack:
    def __init__(self):
        self.data = "가상 회의 전사본".encode()
        self.downloads = 0
        self.notice_fails = False
        self.mode = "hosted"

    async def call(self, method, **kwargs):
        if method == "files.info":
            return {
                "file": {
                    "name": "meeting.txt",
                    "size": len(self.data),
                    "mode": self.mode,
                    "url_private": "https://files.slack.com/test",
                }
            }
        if self.notice_fails:
            raise SlackFailure(True)
        return {"ok": True, "ts": "1"}

    async def download(self, url, maximum):
        self.downloads += 1
        return self.data


class Drive:
    settings = SimpleNamespace(folder_id="folder1")

    def __init__(self):
        self.files = {}
        self.uploads = 0
        self.failure = None
        self.lose_response = False

    def check_folder(self, folder):
        assert folder == "folder1"

    def generate_id(self):
        return "generated1"

    def metadata(self, identity):
        return self.files.get(identity)

    def upload(self, identity, folder, name, data, intake, digest):
        self.uploads += 1
        if self.failure:
            raise self.failure
        self.files[identity] = {
            "parents": [folder],
            "md5Checksum": digest,
            "appProperties": {"dispatch_intake": intake},
        }
        if self.lose_response:
            raise DriveFailure(True)


@pytest.fixture
def archive(tmp_path):
    settings = SlackSettings(
        bot_token="test", signing_secret="test", team="T1", channel="C1", admin="U1"
    )
    intakes = IntakeStore(Store(tmp_path / "control.sqlite3"), settings)
    intakes.bootstrap()
    intake = intakes.enqueue(
        "E1", {"type": "file_shared", "channel_id": "C1", "file_id": "F1", "user_id": "U1"}
    )
    return ArchiveStore(intakes), intake, Slack(), Drive()


def approve(archives, intake):
    # 모달의 승인 검증은 test_slack_intake에서 별도로 검사합니다.
    with archives.store.connect() as db:
        db.execute(
            "UPDATE slack_intakes SET status='APPROVED_FOR_PROCESSING',message_ts='1' WHERE id=?",
            (intake,),
        )


def due(archives):
    with archives.store.connect() as db:
        db.execute("UPDATE drive_archives SET due=0,notice_due=0")


def test_unapproved_file_is_never_downloaded_or_uploaded(archive):
    archives, _, slack, drive = archive
    assert not asyncio.run(archive_one(archives, slack, drive))
    assert slack.downloads == drive.uploads == 0


@pytest.mark.parametrize("mode", ["hosted", "snippet"])
def test_archive_once_and_notify_separately(archive, mode):
    archives, intake, slack, drive = archive
    slack.mode = mode
    approve(archives, intake)
    assert asyncio.run(archive_one(archives, slack, drive))
    assert archives.intakes.get(intake)["status"] == "ARCHIVED"
    assert not asyncio.run(archive_one(archives, slack, drive))
    slack.notice_fails = True
    assert asyncio.run(notify_one(archives, slack))
    assert archives.get(intake)["status"] == "STORED"
    due(archives)
    slack.notice_fails = False
    assert asyncio.run(notify_one(archives, slack))
    assert archives.get(intake)["notified"] == 1
    assert drive.uploads == 1


def test_response_loss_recovers_remote_file_after_restart(archive):
    archives, intake, slack, drive = archive
    approve(archives, intake)
    drive.lose_response = True
    asyncio.run(archive_one(archives, slack, drive))
    assert archives.get(intake)["status"] == "RETRY"
    assert archives.get(intake)["drive_id"] == "generated1"
    due(archives)
    reopened = ArchiveStore(archives.intakes)
    asyncio.run(archive_one(reopened, slack, drive))
    assert reopened.get(intake)["status"] == "STORED"
    assert slack.downloads == drive.uploads == 1


def test_archive_retry_limit_is_four(archive):
    archives, intake, slack, drive = archive
    approve(archives, intake)
    drive.failure = DriveFailure(True)
    for _ in range(4):
        asyncio.run(archive_one(archives, slack, drive))
        due(archives)
    assert not asyncio.run(archive_one(archives, slack, drive))
    assert archives.get(intake)["status"] == "FAILED"
    assert drive.uploads == 4


@pytest.mark.parametrize("data", [b"\xff", b"   ", b"a\x00b", b"x" * (MAX_BYTES + 1)])
def test_invalid_transcript_does_not_create_drive_file(archive, data):
    archives, intake, slack, drive = archive
    approve(archives, intake)
    slack.data = data
    asyncio.run(archive_one(archives, slack, drive))
    assert archives.get(intake)["status"] == "FAILED"
    assert drive.uploads == 0


def test_remote_mismatch_is_not_overwritten(archive):
    archives, intake, slack, drive = archive
    approve(archives, intake)
    job = archives.claim()
    archives.prepare(intake, "generated1", "folder1", "expected")
    archives.fail(job, "Transient", True)
    drive.files["generated1"] = {"parents": ["wrong"], "md5Checksum": "wrong"}
    due(archives)
    asyncio.run(archive_one(archives, slack, drive))
    assert archives.get(intake)["status"] == "FAILED"
    assert drive.uploads == slack.downloads == 0


def test_expired_final_lease_stops_without_more_api_calls(archive):
    archives, intake, slack, drive = archive
    approve(archives, intake)
    archives.claim()
    with archives.store.connect() as db:
        db.execute("UPDATE drive_archives SET attempts=4,lease=0")
    assert not asyncio.run(archive_one(archives, slack, drive))
    assert archives.get(intake)["status"] == "FAILED"
    assert slack.downloads == drive.uploads == 0


def test_notice_retry_limit_does_not_upload_again(archive):
    archives, intake, slack, drive = archive
    approve(archives, intake)
    asyncio.run(archive_one(archives, slack, drive))
    slack.notice_fails = True
    for _ in range(4):
        asyncio.run(notify_one(archives, slack))
        due(archives)
    assert not asyncio.run(notify_one(archives, slack))
    assert archives.get(intake)["notice_attempts"] == 4
    assert drive.uploads == 1


def test_google_settings_only_read_dotenv(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("GOOGLE_CLIENT_ID=id\nGOOGLE_CLIENT_SECRET=secret\n", encoding="utf-8")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "do-not-read")
    with pytest.raises(ValueError, match="GOOGLE_REFRESH_TOKEN"):
        DriveSettings.load(path)
    assert not DriveSettings.load(path, require_ready=False).refresh_token.get_secret_value()


def test_drive_upload_uses_multipart_and_same_preallocated_id(monkeypatch):
    data = b"test transcript"
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    requests = []
    original = httpx.Client

    def handler(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-token"
        if len(requests) == 1:
            return httpx.Response(404)
        if request.method == "POST":
            assert request.url.params["uploadType"] == "multipart"
            assert b'"id": "fixed-id"' in request.content
            assert data in request.content
            assert request.headers["content-type"].startswith("multipart/related;")
            return httpx.Response(200, json={"id": "fixed-id"})
        return httpx.Response(
            200,
            json={
                "parents": ["folder1"],
                "md5Checksum": digest,
                "appProperties": {"dispatch_intake": "intake1"},
            },
        )

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        return original(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "Client", client)
    api = DriveAPI(
        DriveSettings(
            client_id="id", client_secret="secret", refresh_token="refresh", folder_id="folder1"
        )
    )
    api.credentials = SimpleNamespace(valid=True, token="test-token")
    api.upload("fixed-id", "folder1", "meeting.txt", data, "intake1", digest)
    assert len(requests) == 3


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.invalid/file",
        "http://files.slack.com/file",
        "https://files.slack.com.evil.invalid/file",
    ],
)
def test_slack_download_rejects_other_hosts(url):
    with pytest.raises(ValueError):
        asyncio.run(SlackAPI("secret").download(url, 100))


def test_slack_download_enforces_stream_size_and_never_follows_redirects(monkeypatch):
    original = httpx.AsyncClient
    status = [200]

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        return original(
            **kwargs,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    status[0], content=b"too large", headers={"Location": "https://evil.invalid"}
                )
            ),
        )

    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(ValueError):
        asyncio.run(SlackAPI("secret").download("https://files.slack.com/file", 2))
    status[0] = 302
    with pytest.raises(SlackFailure):
        asyncio.run(SlackAPI("secret").download("https://files.slack.com/file", 100))
