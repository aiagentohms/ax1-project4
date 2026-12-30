"""합성 Slack 접수와 Drive 변경 목록을 임시 SQLite 및 로컬 HTTP로 검증한다."""

import json
import sqlite3
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from time import time
from typing import BinaryIO
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch

from slack_sdk.signature import SignatureVerifier

from jeonggi_workflow.config import Settings, SlackSettings
from jeonggi_workflow.integrations.drive import ChangePage, DriveRequestError
from jeonggi_workflow.integrations.slack import (
    ACTION_ID, DATE_BLOCK, DECISION_BLOCK, FILE_BLOCK, MODAL_ID, SHORTCUT_ID, SlackFile,
)
from jeonggi_workflow.server import create_server
from jeonggi_workflow.storage.drive_intake import DriveStore
from jeonggi_workflow.workflow.drive_intake import DriveFeed, DriveIntake
from jeonggi_workflow.workflow.drive_transcription import DriveTranscriber
from jeonggi_workflow.workflow.slack_intake import CallbackResult, SlackIntake
from jeonggi_workflow.workflow.speech import SpeechError, SpeechResult, StageTrace, TranscriptSegment

_SETTINGS = SlackSettings("xoxb-test", "signing-test", "TTEST", "ATEST", "UTEST")
_FOLDER = "private-sandbox"
_AUDIO = b"synthetic audio fixture"
_FILE = SlackFile("FTEST", _SETTINGS.approver_user_id, "audio/wav", len(_AUDIO), True)
_URL = "https://sandbox.example.invalid/drive/notifications"


class FakeSlack:
    def __init__(self) -> None:
        self.views: list[dict[str, object]] = []
        self.downloads: list[str] = []
        self.file = _FILE

    def open_modal(self, trigger_id: str, view: dict[str, object]) -> str:
        self.views.append(view)
        return f"VTEST{len(self.views)}"

    def file_info(self, file_id: str) -> SlackFile:
        return self.file

    def download_audio(self, file: SlackFile) -> bytes:
        self.downloads.append(file.file_id)
        return _AUDIO


class FakeDrive:
    def __init__(self) -> None:
        self.uploads: list[str] = []
        self.downloads: list[str] = []
        self.media: dict[str, bytes] = {}
        self.items: dict[str, dict[str, object]] = {}
        self.list_calls: list[str] = []
        self.pages: dict[str, ChangePage] = {}
        self.channel_id = self.token = ""
        self.resource_id = "google-resource"
        self.lose_upload_response = False
        self.fail_upload_before_write = False
        self.invalid_folder = False
        self.fail_list = False
        self.on_upload: Callable[[str], None] | None = None
        self.on_download: Callable[[str], None] | None = None
        self.on_watch: Callable[[], None] | None = None
        self.generated = 0
        self.watch_cursors: list[str] = []

    def require_sandbox_folder(self, folder_id: str) -> None:
        if self.invalid_folder or folder_id != _FOLDER:
            raise DriveRequestError("합성 비공개 폴더 조건 불충족")

    def generate_file_id(self) -> str:
        self.generated += 1
        return f"drive-file-{self.generated}"

    def get_file(self, file_id: str) -> dict[str, object] | None:
        return self.items.get(file_id)

    def upload_original(self, file_id: str, folder_id: str, run_id: str, mime: str, audio: bytes) -> None:
        self.uploads.append(file_id)
        if self.fail_upload_before_write:
            raise DriveRequestError("합성 업로드 실패")
        self.items[file_id] = {
            "id": file_id, "parents": [folder_id], "mimeType": mime, "size": str(len(audio)),
            "trashed": False, "shared": False, "ownedByMe": True,
            "appProperties": {"meetingIntakeRun": run_id},
            "version": "1", "capabilities": {"canDownload": True},
        }
        self.media[file_id] = audio
        if self.on_upload:
            self.on_upload(file_id)
        if self.lose_upload_response:
            raise DriveRequestError("합성 응답 유실")

    def download_original(self, file_id: str, output: BinaryIO, *, size: int) -> None:
        self.downloads.append(file_id)
        data = self.media[file_id]
        if len(data) != size:
            raise DriveRequestError("합성 다운로드 길이 불일치")
        output.write(data)
        if self.on_download:
            self.on_download(file_id)

    def start_cursor(self) -> str:
        return "start"

    def watch(self, cursor: str, channel_id: str, token: str, address: str, expiration_ms: int) -> tuple[str, int]:
        self.watch_cursors.append(cursor)
        self.channel_id, self.token = channel_id, token
        if self.on_watch:
            self.on_watch()
        return self.resource_id, expiration_ms

    def stop_watch(self, channel_id: str, resource_id: str) -> None:
        pass

    def changes(self, cursor: str) -> ChangePage:
        self.list_calls.append(cursor)
        if self.fail_list:
            raise DriveRequestError("합성 목록 조회 실패")
        return self.pages.get(cursor, ChangePage((), cursor, False))


class DriveIntakeCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="drive-intake-tests-")
        self.addCleanup(tmp.cleanup)
        self.settings = Settings(Path(tmp.name), port=0)
        self.store = DriveStore(self.settings.sqlite_path)
        self.slack = FakeSlack()
        self.drive = FakeDrive()
        self.feed = DriveFeed(self.store, self.drive, _FOLDER)
        self.intake = SlackIntake(_SETTINGS, self.store, self.slack,
                                  drive=DriveIntake(self.store, self.slack, self.drive, _FOLDER))
        self.signer = SignatureVerifier(_SETTINGS.signing_secret)
        self.trigger = 0

    def send(self, payload: dict[str, object], *, local: bool = False) -> CallbackResult:
        body = urlencode({"payload": json.dumps(payload)}).encode()
        timestamp = str(int(time()))
        signature = self.signer.generate_signature(timestamp=timestamp, body=body)
        assert signature is not None
        handler = SlackIntake(_SETTINGS, self.store, self.slack) if local else self.intake
        return handler.handle(body, {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": signature})

    def open(self, *, local: bool = False) -> str:
        self.trigger += 1
        callback = self.send({
            "type": "shortcut", "callback_id": SHORTCUT_ID, "trigger_id": f"synthetic-{self.trigger}",
            "team": {"id": _SETTINGS.team_id}, "user": {"id": _SETTINGS.approver_user_id},
        }, local=local)
        self.assertEqual(callback.status, 200)
        assert callback.after_ack is not None
        callback.after_ack()
        return str(self.slack.views[-1]["private_metadata"])

    def submission(self, run_id: str, choice: str = "accept") -> dict[str, object]:
        run = self.store.get(run_id)
        assert run is not None
        return {
            "type": "view_submission", "api_app_id": _SETTINGS.app_id,
            "team": {"id": run.team_id}, "user": {"id": run.user_id},
            "view": {"callback_id": MODAL_ID, "id": run.view_id, "private_metadata": run_id,
                     "state": {"values": {
                         DECISION_BLOCK: {ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": choice}}},
                         DATE_BLOCK: {ACTION_ID: {"type": "datepicker", "selected_date": "2026-12-21"}},
                         FILE_BLOCK: {ACTION_ID: {"type": "file_input", "files": [{"id": _FILE.file_id}]}},
                     }}},
        }

    def approve_and_copy(self, run_id: str) -> None:
        result = self.send(self.submission(run_id))
        self.assertEqual(result.status, 200)
        self.assertIsNone(result.payload)
        assert result.after_ack is not None
        result.after_ack()

    def events(self, run_id: str) -> list[str]:
        with closing(sqlite3.connect(self.store.path)) as db:
            return [row[0] for row in db.execute(
                "SELECT kind FROM slack_intake_events WHERE run_id = ? ORDER BY sequence", (run_id,),
            )]

    def headers(self, state: str = "change") -> dict[str, str]:
        return {"X-Goog-Channel-Id": self.drive.channel_id, "X-Goog-Channel-Token": self.drive.token,
                "X-Goog-Resource-Id": self.drive.resource_id, "X-Goog-Resource-State": state}


class DriveIntakeTests(DriveIntakeCase):
    def test_pending_rejected_and_previous_local_approval_do_not_write(self) -> None:
        self.feed.register_watch(_URL)
        old = self.open(local=True)
        self.assertEqual(self.send(self.submission(old), local=True), CallbackResult())
        self.assertEqual(self.send(self.submission(old)).status, 403)
        run = self.open()
        self.assertIn(_FOLDER, json.dumps(self.slack.views[-1]))
        self.assertEqual(self.events(run), ["WAITING_APPROVAL", "MODAL_OPENED"])
        self.assertEqual(self.drive.uploads, [])
        self.assertEqual(self.send(self.submission(run, "reject")), CallbackResult())
        self.assertEqual(self.events(run), ["WAITING_APPROVAL", "MODAL_OPENED", "REJECTED"])
        self.assertEqual(self.slack.downloads, [])
        self.assertEqual(self.drive.uploads, [])

    def test_without_a_registered_watch_approval_stays_pending(self) -> None:
        run = self.open()
        result = self.send(self.submission(run))
        self.assertIsNotNone(result.payload)
        self.assertIsNone(result.after_ack)
        self.assertEqual(self.events(run), ["WAITING_APPROVAL", "MODAL_OPENED"])
        self.assertEqual(self.drive.uploads, [])

    def test_approved_copy_runs_after_ack_and_replay_does_not_duplicate(self) -> None:
        self.feed.register_watch(_URL)
        run = self.open()
        request = self.submission(run)
        first = self.send(request)
        replay = self.send(request)
        self.assertEqual(first.status, HTTPStatus.OK)
        self.assertEqual(replay.status, HTTPStatus.OK)
        self.assertIsNone(first.payload)
        self.assertEqual(self.drive.uploads, [])
        for response in (first, replay, first):
            if response.after_ack:
                response.after_ack()
        self.assertEqual(self.drive.uploads, ["drive-file-1"])
        self.assertEqual(self.drive.generated, 1)
        self.assertEqual(self.slack.downloads, [_FILE.file_id])
        self.assertEqual(self.events(run), ["WAITING_APPROVAL", "MODAL_OPENED", "APPROVED",
                                           "DRIVE_COPY_QUEUED", "DRIVE_COPY_STARTED", "DRIVE_STORED"])

    def test_same_slack_file_in_another_run_does_not_reserve_a_second_copy(self) -> None:
        self.feed.register_watch(_URL)
        original = self.open()
        self.approve_and_copy(original)
        repeated = self.open()
        for _ in range(2):
            response = self.send(self.submission(repeated))
            self.assertIsNone(response.after_ack)
            self.assertIsNotNone(response.payload)
        self.assertEqual(self.events(repeated), ["WAITING_APPROVAL", "MODAL_OPENED", "DRIVE_DUPLICATE_SOURCE"])
        self.assert_duplicate_link(repeated, original)
        self.assertEqual(self.drive.uploads, ["drive-file-1"])

    def assert_duplicate_link(self, repeated: str, original: str) -> None:
        run = self.store.get(repeated)
        assert run is not None
        self.assertEqual((run.status, run.file_id), ("WAITING_APPROVAL", None))
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute(
                "SELECT run_id, original_run_id FROM drive_duplicate_submissions WHERE run_id = ?", (repeated,),
            ).fetchall(), [(repeated, original)])
            self.assertIsNone(db.execute(
                "SELECT run_id FROM drive_copy_jobs WHERE run_id = ?", (repeated,),
            ).fetchone())

    def test_concurrent_approvals_of_same_source_link_to_one_reserved_run(self) -> None:
        self.feed.register_watch(_URL)
        runs = (self.open(), self.open())
        arrival = Barrier(2, timeout=2)

        def file_info(_file_id: str) -> SlackFile:
            arrival.wait()
            return _FILE

        with patch.object(self.slack, "file_info", side_effect=file_info), ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(self.send, (self.submission(run) for run in runs)))
        owners = [(run, result.after_ack) for run, result in zip(runs, results) if result.after_ack is not None]
        self.assertEqual(len(owners), 1)
        original, after_ack = owners[0]
        repeated = next(run for run in runs if run != original)
        self.assertEqual(self.events(repeated), ["WAITING_APPROVAL", "MODAL_OPENED", "DRIVE_DUPLICATE_SOURCE"])
        self.assert_duplicate_link(repeated, original)
        assert after_ack is not None
        after_ack()
        self.assertEqual(self.drive.uploads, ["drive-file-1"])

    def test_folder_is_rechecked_before_downloading_or_writing(self) -> None:
        self.feed.register_watch(_URL)
        run = self.open()
        self.drive.invalid_folder = True
        self.approve_and_copy(run)
        self.assertEqual(self.events(run)[-1], "DRIVE_COPY_MANUAL_REQUIRED")
        self.assertEqual((self.slack.downloads, self.drive.uploads), ([], []))

    def test_sync_before_watch_reply_and_new_watch_keep_the_cursor(self) -> None:
        def sync_before_reply() -> None:
            self.assertEqual(self.feed.notify(self.headers("sync")), 204)
            self.assertEqual(self.feed.notify(self.headers()), 503)

        self.drive.on_watch = sync_before_reply
        self.feed.register_watch(_URL)
        self.assertEqual(self.drive.list_calls, [])
        old_headers = self.headers()
        self.drive.pages["start"] = ChangePage((), "stored-cursor", False)
        self.assertEqual(self.feed.notify(old_headers), 204)
        self.feed.stop_watch()
        self.feed.register_watch(_URL)
        self.assertEqual(self.feed.notify(old_headers), 401)
        self.assertEqual(self.drive.watch_cursors, ["start", "stored-cursor"])

    def test_uncertain_stop_keeps_the_existing_watch_and_cursor(self) -> None:
        self.feed.register_watch(_URL)
        self.drive.pages["start"] = ChangePage((), "last-confirmed", False)
        self.assertEqual(self.feed.notify(self.headers()), 204)
        previous = self.store.watch_for(_FOLDER)
        self.assertIsNotNone(previous)
        with patch.object(self.drive, "stop_watch", side_effect=DriveRequestError("합성 권한 오류", status=403)):
            with self.assertRaises(DriveRequestError):
                self.feed.stop_watch()
        self.assertEqual(self.store.watch_for(_FOLDER), previous)
        with self.assertRaises(DriveRequestError):
            self.feed.register_watch(_URL)
        self.assertEqual(self.drive.watch_cursors, ["start"])
        self.assertEqual(self.drive.uploads, [])

    def test_sync_unauthorized_and_wrong_target_do_not_confirm_the_original(self) -> None:
        self.feed.register_watch(_URL)
        run = self.open()
        self.approve_and_copy(run)
        file_id = self.drive.uploads[0]
        self.assertEqual(self.feed.notify(self.headers("sync")), 204)
        self.assertEqual(self.feed.notify({**self.headers(), "X-Goog-Channel-Token": "wrong"}), 401)
        self.assertEqual(self.feed.notify({**self.headers(), "X-Goog-Resource-Id": "other"}), 401)
        self.assertEqual(self.drive.list_calls, [])
        self.drive.items[file_id]["parents"] = ["other-folder"]
        self.drive.pages["start"] = ChangePage(("unrelated-file", file_id), "next", True)
        self.drive.pages["next"] = ChangePage((), "end", False)
        self.assertEqual(self.feed.notify(self.headers()), 204)
        self.assertEqual(self.drive.list_calls, ["start", "next"])
        self.assertNotIn("DRIVE_CHANGE_CONFIRMED", self.events(run))
        self.drive.items[file_id]["parents"] = [_FOLDER]
        self.drive.pages["end"] = ChangePage((file_id,), "end2", False)
        for state in ("changed", "change"):
            self.assertEqual(self.feed.notify(self.headers(state)), 204)
        self.assertEqual(self.events(run).count("DRIVE_CHANGE_CONFIRMED"), 1)
        self.assertEqual(self.events(run)[-1], "DRIVE_CHANGE_CONFIRMED")

    def test_notification_can_verify_planned_id_before_upload_returns(self) -> None:
        self.feed.register_watch(_URL)
        run = self.open()

        def notify(file_id: str) -> None:
            self.drive.pages["start"] = ChangePage((file_id,), "next", False)
            self.assertEqual(self.feed.notify(self.headers()), 204)

        self.drive.on_upload = notify
        self.approve_and_copy(run)
        self.assertEqual(self.events(run)[-2:], ["DRIVE_STORED", "DRIVE_CHANGE_CONFIRMED"])
        self.assertEqual(self.events(run).count("DRIVE_STORED"), 1)

    def test_lost_upload_response_is_reconciled_without_another_create(self) -> None:
        self.feed.register_watch(_URL)
        self.drive.lose_upload_response = True
        run = self.open()
        self.approve_and_copy(run)
        self.approve_and_copy(run)
        self.assertEqual(self.drive.uploads, ["drive-file-1"])
        self.assertEqual(self.events(run)[-1], "DRIVE_STORED")
        self.assertIn("DRIVE_COPY_RECHECK", self.events(run))

    def test_unconfirmed_write_is_flagged_without_automatic_retry(self) -> None:
        self.feed.register_watch(_URL)
        self.drive.fail_upload_before_write = True
        run = self.open()
        self.approve_and_copy(run)
        self.approve_and_copy(run)
        self.assertEqual(len(self.drive.uploads), 1)
        self.assertEqual(self.events(run)[-1], "DRIVE_COPY_MANUAL_REQUIRED")
        self.assertEqual(self.drive.items, {})

    def test_notification_route_and_cursor_preserved_on_read_error(self) -> None:
        self.feed.register_watch(_URL)
        self.drive.fail_list = True
        self.assertEqual(self.feed.notify(self.headers()), 503)
        self.drive.fail_list = False
        with create_server(self.settings, drive_feed=self.feed) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/drive/notifications"
                client = build_opener(ProxyHandler({}))
                with self.assertRaises(HTTPError) as denied:
                    client.open(Request(url, b""), timeout=2)
                with denied.exception:
                    self.assertEqual(denied.exception.code, 401)
                with client.open(Request(url, b"", self.headers()), timeout=2) as response:
                    self.assertEqual(response.status, 204)
            finally:
                server.shutdown()
                worker.join(timeout=2)
        self.assertEqual(self.drive.list_calls, ["start", "start"])

    def test_signed_slack_submission_and_drive_notice_share_a_loopback_server(self) -> None:
        self.feed.register_watch(_URL)
        run = self.open()
        copied = Event()

        def queue_change(file_id: str) -> None:
            self.drive.pages["start"] = ChangePage((file_id,), "end", False)
            copied.set()

        self.drive.on_upload = queue_change
        body = urlencode({"payload": json.dumps(self.submission(run))}).encode()
        timestamp = str(int(time()))
        signature = self.signer.generate_signature(timestamp=timestamp, body=body)
        assert signature is not None
        with create_server(self.settings, self.intake, drive_feed=self.feed) as server:
            server.daemon_threads = False
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                client = build_opener(ProxyHandler({}))
                submission = Request(base + "/slack/interactions", body, {
                    "Content-Type": "application/x-www-form-urlencoded", "X-Slack-Request-Timestamp": timestamp,
                    "X-Slack-Signature": signature,
                })
                with client.open(submission, timeout=2) as response:
                    self.assertEqual((response.status, response.read()), (200, b""))
                self.assertTrue(copied.wait(timeout=2))
                with client.open(Request(base + "/drive/notifications", b"", self.headers()), timeout=2) as response:
                    self.assertEqual(response.status, 204)
            finally:
                server.shutdown()
                worker.join(timeout=2)
        self.assertEqual(self.events(run)[-2:], ["DRIVE_STORED", "DRIVE_CHANGE_CONFIRMED"])
        self.assertEqual(self.drive.uploads, ["drive-file-1"])


class FakeSpeech:
    def __init__(self) -> None:
        self.inputs: list[bytes] = []
        self.before_result: Callable[[], None] | None = None

    def produce(self, source: Path, workspace: Path, trace: StageTrace) -> SpeechResult:
        self.inputs.append(source.read_bytes())
        if self.before_result:
            self.before_result()
        return SpeechResult(1000, (TranscriptSegment(10, 200, "Speaker 1", "합성 테스트", "word"),))


class DriveTranscriptionTests(DriveIntakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.feed.register_watch(_URL)
        self.speech = FakeSpeech()
        self.worker = self._new_worker(self.store)

    def _new_worker(self, store: DriveStore) -> DriveTranscriber:
        return DriveTranscriber(store, self.drive, _FOLDER, self.speech, runtime_dir=self.settings.runtime_dir)

    def _enable(self) -> None:
        self.intake = SlackIntake(_SETTINGS, self.store, self.slack, drive=DriveIntake(
            self.store, self.slack, self.drive, _FOLDER, transcribe=True,
        ))

    def _change(self, *ids: str) -> None:
        watch = self.store.watch_for(_FOLDER)
        assert watch is not None
        self.drive.pages[watch.cursor] = ChangePage(ids, watch.cursor + "-next", False)
        self.assertEqual(self.feed.notify(self.headers()), 204)

    def _accept_new(self) -> tuple[str, str]:
        self._enable()
        run = self.open()
        self.approve_and_copy(run)
        return run, self.drive.uploads[-1]

    def _job(self, run_id: str) -> tuple[str, str | None, str | None] | None:
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute("SELECT status, drive_version, error_code FROM drive_transcription_jobs WHERE run_id = ?",
                              (run_id,)).fetchone()

    def test_pending_rejected_or_storage_only_runs_never_start_transcription(self) -> None:
        approved_storage_only = self.open()
        self.approve_and_copy(approved_storage_only)
        old_modal = self.open()
        self._enable()
        self.assertEqual(self.send(self.submission(old_modal)).status, 403)
        rejected, pending = self.open(), self.open()
        self.assertIn("로컬 전사", json.dumps(self.slack.views[-1], ensure_ascii=False))
        self.assertEqual(self.send(self.submission(rejected, "reject")), CallbackResult())
        self._change(self.drive.uploads[0], "unmapped-other-file")
        self.assertIn("DRIVE_CHANGE_CONFIRMED", self.events(approved_storage_only))
        self.assertFalse(self.worker.run_one())
        self.assertEqual(self.drive.downloads, [])
        self.assertTrue(all(self._job(run) is None for run in (approved_storage_only, old_modal, rejected, pending)))

    def test_exact_confirmed_original_enqueues_once_and_can_be_claimed_after_reopen(self) -> None:
        run, file_id = self._accept_new()
        self.assertFalse(self.worker.run_one())
        self.assertEqual(self.feed.notify(self.headers("sync")), 204)
        self._change("unmapped-other-file")
        self.assertEqual(self.drive.downloads, [])
        self._change(file_id, file_id)
        self._change(file_id)
        self.assertEqual(self._job(run), ("QUEUED", "1", None))
        another = self._new_worker(DriveStore(self.store.path))
        with ThreadPoolExecutor(2) as workers:
            claims = tuple(workers.map(lambda worker: worker.run_one(), (self.worker, another)))
        self.assertEqual(sorted(claims), [False, True])
        self.assertEqual(self._job(run), ("SUCCEEDED", "1", None))
        self.assertEqual(self.drive.downloads, [file_id])
        self.assertEqual(self.speech.inputs, [_AUDIO])
        self.assertEqual(self.events(run)[-4:], ["DRIVE_CHANGE_CONFIRMED", "DRIVE_TRANSCRIPTION_QUEUED",
                                                 "DRIVE_TRANSCRIPTION_STARTED", "DRIVE_TRANSCRIPTION_SUCCEEDED"])
        out = self.settings.runtime_dir / "transcripts" / run
        self.assertEqual(json.loads((out / "transcript.json").read_text(encoding="utf-8"))["run_id"], run)
        self.assertTrue((out / "transcript.txt").is_file())
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT DISTINCT run_id,input_sha256 FROM speech_audit_events").fetchall(),
                             [(run, sha256(_AUDIO).hexdigest())])

    def test_file_moved_before_processing_is_not_downloaded(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)
        self.drive.items[file_id]["parents"] = ["other-folder"]
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self._job(run), ("FAILED", "1", "drive_original_changed"))
        self.assertEqual((self.drive.downloads, self.speech.inputs), ([], []))

    def test_same_length_replaced_bytes_are_not_transcribed(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)
        self.drive.media[file_id] = b"0" * len(_AUDIO)
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self._job(run), ("FAILED", "1", "drive_audio_mismatch"))
        self.assertEqual((self.drive.downloads, self.speech.inputs), ([file_id], []))
        self.assertFalse((self.settings.runtime_dir / "transcripts" / run).exists())

    def test_original_rechecked_after_download(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)
        self.drive.on_download = lambda target: self.drive.items[target].update(version="2")
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self._job(run), ("FAILED", "1", "drive_original_changed"))
        self.assertEqual(self.speech.inputs, [])

    def test_forward_metadata_versions_with_approved_checksum_keep_same_original(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)
        self.drive.items[file_id].update(version="2", sha256Checksum=sha256(_AUDIO).hexdigest())
        self.drive.on_download = lambda target: self.drive.items[target].update(version="3")
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self._job(run), ("SUCCEEDED", "1", None))
        self.assertEqual((self.drive.uploads, self.drive.downloads, self.speech.inputs), ([file_id], [file_id], [_AUDIO]))

    def test_version_regression_during_download_is_not_accepted_even_with_checksum(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)
        self.drive.items[file_id].update(version="3", sha256Checksum=sha256(_AUDIO).hexdigest())
        self.drive.on_download = lambda target: self.drive.items[target].update(version="2")
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self.drive.downloads, [file_id])
        self.assertEqual(self._job(run), ("FAILED", "1", "drive_original_changed"))
        self.assertEqual(self.speech.inputs, [])

    def test_version_advance_with_matching_claim_but_changed_download_is_not_transcribed(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)
        self.drive.items[file_id].update(version="2", sha256Checksum=sha256(_AUDIO).hexdigest())
        self.drive.media[file_id] = b"0" * len(_AUDIO)
        self.assertTrue(self.worker.run_one())
        self.assertEqual(self._job(run), ("FAILED", "1", "drive_audio_mismatch"))
        self.assertEqual(self.speech.inputs, [])

    def test_model_failure_preserves_original_and_does_not_retry(self) -> None:
        run, file_id = self._accept_new()
        self._change(file_id)

        def fail() -> None:
            raise SpeechError("asr_timeout")

        self.speech.before_result = fail
        self.assertTrue(self.worker.run_one())
        self._change(file_id)
        self.assertFalse(self.worker.run_one())
        self.assertEqual(self._job(run), ("FAILED", "1", "asr_timeout"))
        self.assertEqual((self.drive.uploads, self.drive.downloads), ([file_id], [file_id]))
        self.assertEqual(self.drive.media[file_id], _AUDIO)
        self.assertFalse((self.settings.runtime_dir / "transcripts" / run).exists())

    def test_queue_failure_rolls_back_the_cursor_and_confirmation(self) -> None:
        run, file_id = self._accept_new()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("""CREATE TRIGGER fail_queue BEFORE UPDATE OF status ON drive_transcription_jobs
                          WHEN NEW.status = 'QUEUED' BEGIN SELECT RAISE(ABORT, 'trial'); END""")
        self.drive.pages["start"] = ChangePage((file_id,), "end", False)
        self.assertEqual(self.feed.notify(self.headers()), 503)
        watch = self.store.watch_for(_FOLDER)
        assert watch is not None
        self.assertEqual(watch.cursor, "start")
        self.assertEqual(self._job(run), ("AWAITING_CONFIRMATION", None, None))
        self.assertNotIn("DRIVE_CHANGE_CONFIRMED", self.events(run))
        self.assertFalse(self.worker.run_one())
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("DROP TRIGGER fail_queue")
        self.assertEqual(self.feed.notify(self.headers()), 204)
        self.assertEqual(self._job(run), ("QUEUED", "1", None))

    def test_http_callbacks_return_while_the_separate_worker_is_transcribing(self) -> None:
        run, file_id = self._accept_new()
        entered, release = Event(), Event()

        def wait_for_release() -> None:
            entered.set()
            if not release.wait(timeout=5):
                raise SpeechError("fixture_wait_timeout")

        self.speech.before_result = wait_for_release
        self.drive.pages["start"] = ChangePage((file_id,), "again", False)
        self.drive.pages["again"] = ChangePage((file_id,), "end", False)
        with self.worker.running(), create_server(self.settings, self.intake, drive_feed=self.feed) as server:
            http_thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            http_thread.start()
            try:
                client = build_opener(ProxyHandler({}))
                url = f"http://127.0.0.1:{server.server_port}/drive/notifications"
                for _ in range(2):
                    with client.open(Request(url, b"", self.headers()), timeout=2) as response:
                        self.assertEqual(response.status, 204)
                    self.assertTrue(entered.wait(timeout=2))
                    self.assertEqual(self._job(run), ("RUNNING", "1", None))
            finally:
                release.set()
                server.shutdown()
                http_thread.join(timeout=2)
        self.assertEqual(self._job(run), ("SUCCEEDED", "1", None))
        self.assertEqual(self.drive.downloads, [file_id])
