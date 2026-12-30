"""합성 Slack 요청을 실제 로컬 HTTP와 SQLite로 검증한다."""

import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep, time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from slack_sdk.signature import SignatureVerifier

from jeonggi_workflow.config import LOOPBACK, Settings, SlackSettings
from jeonggi_workflow.integrations.slack import (
    ACTION_ID, DATE_BLOCK, DECISION_BLOCK, FILE_BLOCK, MODAL_ID, SHORTCUT_ID,
    SlackFile, SlackRequestError,
)
from jeonggi_workflow.server import create_server
from jeonggi_workflow.storage.slack_intake import IntakeRun, IntakeStore
from jeonggi_workflow.workflow.slack_intake import MAX_AUDIO_BYTES, SlackIntake

_SETTINGS = SlackSettings("xoxb-synthetic", "synthetic-signing-key", "TTEST", "ATEST", "UTEST")
_FILE = SlackFile("FTEST", _SETTINGS.approver_user_id, "audio/wav", 1200, True)


class FakeSlack:
    def __init__(self, store: IntakeStore) -> None:
        self.store = store
        self.opens: list[tuple[str, dict[str, object], str | None]] = []
        self.lookups: list[str] = []
        self.entered = Event()
        self.release = Event()
        self.release.set()
        self.file = _FILE
        self.open_error = False
        self.lookup_error = False

    def open_modal(self, trigger_id: str, view: dict[str, object]) -> str:
        run = self.store.get(str(view["private_metadata"]))
        self.opens.append((trigger_id, view, run.status if run else None))
        self.entered.set()
        if not self.release.wait(timeout=2) or self.open_error:
            raise SlackRequestError("합성 모달 실패")
        return f"VTEST{len(self.opens)}"

    def file_info(self, file_id: str) -> SlackFile:
        self.lookups.append(file_id)
        if self.lookup_error:
            raise SlackRequestError("합성 메타데이터 실패")
        return self.file


class SlackCallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="slack-intake-tests-")
        self.addCleanup(tmp.cleanup)
        settings = Settings(project_dir=Path(tmp.name), port=0)
        self.store = IntakeStore(settings.sqlite_path)
        self.api = FakeSlack(self.store)
        self.signer = SignatureVerifier(_SETTINGS.signing_secret)
        self.opener = build_opener(ProxyHandler({}))
        self.server = create_server(settings, SlackIntake(_SETTINGS, self.store, self.api))
        self.worker = Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
        )
        self.worker.start()
        self.addCleanup(self._stop_server)
        self.url = f"http://{LOOPBACK}:{self.server.server_port}/slack/interactions"

    def _stop_server(self) -> None:
        self.api.release.set()
        self.server.shutdown()
        self.worker.join(timeout=2)
        self.server.server_close()

    def send(
        self, payload: dict[str, object], *, timestamp: str | None = None, signature: str | None = None,
    ) -> tuple[int, bytes]:
        data = urlencode({"payload": json.dumps(payload)}).encode("utf-8")
        timestamp = timestamp if timestamp is not None else str(int(time()))
        signature = (signature if signature is not None else
                     self.signer.generate_signature(timestamp=timestamp, body=data))
        assert signature is not None
        request = Request(self.url, data, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": timestamp,
            "X-Slack-Signature": signature,
        })
        try:
            with self.opener.open(request, timeout=3) as response:
                return response.status, response.read()
        except HTTPError as error:
            with error:
                return error.code, error.read()

    def shortcut(self) -> dict[str, object]:
        return {"type": "shortcut", "callback_id": SHORTCUT_ID,
                "team": {"id": _SETTINGS.team_id}, "user": {"id": _SETTINGS.approver_user_id},
                "trigger_id": "1.2.synthetic"}

    def wait_for_run(self, *, opened: bool) -> IntakeRun:
        self.assertTrue(self.api.entered.wait(timeout=2))
        run_id = str(self.api.opens[0][1]["private_metadata"])
        until = monotonic() + 2
        while monotonic() < until:
            run = self.store.get(run_id)
            if run and (run.view_id is not None if opened else run.status == "FAILED"):
                return run
            sleep(0.01)
        self.fail("기한 안에 모달 결과를 SQLite에서 확인하지 못했습니다.")

    def open_run(self) -> IntakeRun:
        self.assertEqual(self.send(self.shortcut()), (200, b""))
        return self.wait_for_run(opened=True)

    def submission(
        self, run: IntakeRun, *, choice: str = "accept", files: list[dict[str, str]] | None = None,
        meeting_date: str | None = "2026-12-21", view_id: str | None = None,
    ) -> dict[str, object]:
        return {"type": "view_submission", "api_app_id": _SETTINGS.app_id,
                "team": {"id": run.team_id}, "user": {"id": run.user_id},
                "view": {"callback_id": MODAL_ID, "id": view_id or run.view_id,
                         "private_metadata": run.run_id, "state": {"values": {
                             DECISION_BLOCK: {ACTION_ID: {"type": "radio_buttons",
                                                          "selected_option": {"value": choice}}},
                             DATE_BLOCK: {ACTION_ID: {"type": "datepicker", "selected_date": meeting_date}},
                             FILE_BLOCK: {ACTION_ID: {"type": "file_input",
                                                      "files": [{"id": _FILE.file_id}] if files is None else files}},
                         }}}}

    def events(self, run_id: str) -> list[str]:
        with closing(sqlite3.connect(self.store.path)) as db:
            return [row[0] for row in db.execute(
                "SELECT kind FROM slack_intake_events WHERE run_id = ? ORDER BY sequence", (run_id,),
            )]

    def assert_block_error(self, result: tuple[int, bytes], block: str) -> None:
        status, body = result
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["response_action"], "errors")
        self.assertIn(block, data["errors"])

    def test_ack_arrives_while_modal_call_is_still_waiting(self) -> None:
        self.api.release.clear()
        self.assertEqual(self.send(self.shortcut()), (200, b""))
        self.assertTrue(self.api.entered.wait(timeout=2))
        _, view, status_at_open = self.api.opens[0]
        self.assertEqual(status_at_open, "WAITING_APPROVAL")
        run = self.store.get(str(view["private_metadata"]))
        assert run is not None
        self.assertIsNone(run.view_id)
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL"])
        self.api.release.set()
        self.assertEqual(self.wait_for_run(opened=True).run_id, run.run_id)

    def test_approve_and_replay_share_one_saved_run(self) -> None:
        run = self.open_run()
        self.assertEqual(self.send(self.shortcut()), (200, b""))
        request = self.submission(run)
        self.assertEqual(self.send(request), (200, b""))
        self.assertEqual(self.send(request), (200, b""))
        saved = IntakeStore(self.store.path).get(run.run_id)
        assert saved is not None
        self.assertEqual((saved.status, saved.file_id, saved.meeting_date),
                         ("APPROVED", _FILE.file_id, "2026-12-21"))
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPENED", "APPROVED"])
        self.assertEqual(len(self.api.opens), 1)
        self.assertEqual(self.api.lookups, [_FILE.file_id])

    def test_reject_is_explicit_and_does_not_read_file(self) -> None:
        run = self.open_run()
        request = self.submission(run, choice="reject", files=[], meeting_date=None)
        self.assertEqual(self.send({**request, "type": "view_closed"}), (200, b""))
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPENED"])
        self.assertEqual(self.send(request), (200, b""))
        self.assertEqual(self.send(request), (200, b""))
        self.assert_block_error(self.send(self.submission(run)), DECISION_BLOCK)
        saved = self.store.get(run.run_id)
        assert saved is not None
        self.assertEqual((saved.status, saved.file_id, saved.meeting_date), ("REJECTED", None, None))
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPENED", "REJECTED"])
        self.assertEqual(self.api.lookups, [])

    def test_wrong_signature_and_expired_timestamp_are_refused(self) -> None:
        self.assertEqual(self.send(self.shortcut(), signature="v0=invalid")[0], 401)
        self.assertEqual(self.send(self.shortcut(), timestamp=str(int(time()) - 301))[0], 401)
        self.assertEqual(self.send(self.shortcut(), timestamp="not-time")[0], 401)
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM slack_intake_runs").fetchone()[0], 0)
        self.assertEqual(self.api.opens, [])

    def test_wrong_workspace_user_app_or_modal_are_refused(self) -> None:
        self.assertEqual(self.send({**self.shortcut(), "team": {"id": "TOTHER"}})[0], 403)
        self.assertEqual(self.send({**self.shortcut(), "user": {"id": "UOTHER"}})[0], 403)
        run = self.open_run()
        self.assertEqual(self.send(self.submission(run, view_id="VOTHER"))[0], 403)
        self.assertEqual(self.send({**self.submission(run), "api_app_id": "AOTHER"})[0], 403)
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPENED"])
        self.assertEqual(self.api.lookups, [])

    def test_missing_multiple_and_invalid_date_are_recoverable(self) -> None:
        run = self.open_run()
        self.assert_block_error(self.send(self.submission(run, files=[])), FILE_BLOCK)
        self.assert_block_error(self.send(self.submission(run, files=[{"id": "FONE"}, {"id": "FTWO"}])), FILE_BLOCK)
        self.assert_block_error(self.send(self.submission(run, meeting_date="2026-02-31")), DATE_BLOCK)
        self.assertEqual(self.api.lookups, [])
        self.assertEqual(self.send(self.submission(run)), (200, b""))

    def test_file_metadata_must_match_and_respect_limit(self) -> None:
        run = self.open_run()
        for meta in (replace(_FILE, size=MAX_AUDIO_BYTES + 1), replace(_FILE, mime_type="text/plain"),
                     replace(_FILE, user_id="UOTHER"), replace(_FILE, hosted=False)):
            with self.subTest(meta=meta):
                self.api.file = meta
                self.assert_block_error(self.send(self.submission(run)), FILE_BLOCK)
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPENED"])
        self.api.file = replace(_FILE, size=MAX_AUDIO_BYTES)
        self.assertEqual(self.send(self.submission(run)), (200, b""))

    def test_file_lookup_failure_keeps_the_run_waiting(self) -> None:
        run = self.open_run()
        self.api.lookup_error = True
        self.assert_block_error(self.send(self.submission(run)), FILE_BLOCK)
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPENED"])

    def test_modal_failure_is_recorded_without_retrying_trigger(self) -> None:
        self.api.open_error = True
        with self.assertLogs("jeonggi_workflow.workflow.slack_intake", "WARNING"):
            self.assertEqual(self.send(self.shortcut()), (200, b""))
            run = self.wait_for_run(opened=False)
        self.assertEqual(self.send(self.shortcut()), (200, b""))
        self.assertEqual(len(self.api.opens), 1)
        self.assertEqual(self.events(run.run_id), ["WAITING_APPROVAL", "MODAL_OPEN_NOT_CONFIRMED"])


class SlackConfigurationTests(unittest.TestCase):
    def test_loads_only_explicit_local_fixture_without_showing_keys(self) -> None:
        with TemporaryDirectory(prefix="slack-config-tests-") as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "SLACK_BOT_TOKEN=xoxb-synthetic\nSLACK_SIGNING_SECRET=synthetic-signing-key\n"
                "SLACK_TEAM_ID=TTEST\nSLACK_APP_ID=ATEST\nSLACK_APPROVER_USER_ID=UTEST\n",
                encoding="utf-8",
            )
            settings = SlackSettings.from_dotenv(path)
            self.assertEqual(settings, _SETTINGS)
            self.assertNotIn(_SETTINGS.bot_token, repr(settings))
            self.assertNotIn(_SETTINGS.signing_secret, repr(settings))
        with self.assertRaisesRegex(ValueError, r"\.env"):
            SlackSettings.from_dotenv(path)
