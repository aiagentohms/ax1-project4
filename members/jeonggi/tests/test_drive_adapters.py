"""공식 Slack·Drive 클라이언트의 요청 계약을 네트워크 없이 검증한다."""

import json
import unittest
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from httplib2 import Http, Response

from jeonggi_workflow.config import DRIVE_FILE_SCOPE
from jeonggi_workflow.drive_setup import _authorize
from jeonggi_workflow.integrations.drive import ChangePage, DriveOAuth, DriveRequestError, GoogleDriveAPI, GOOGLE_TOKEN_URI
from jeonggi_workflow.integrations.slack import MAX_AUDIO_BYTES, SlackFile, SlackRequestError, SlackWebAPI
from jeonggi_workflow.storage.drive_intake import DriveStore, Watch
from jeonggi_workflow.workflow.drive_intake import DriveFeed


class _Transport:
    def __init__(self, replies: list[tuple[int, object, dict[str, str]]]) -> None:
        self._replies = replies
        self.calls: list[tuple[str, str, bytes, dict[str, str]]] = []
        self.closed = False
        self.redirect_codes = {308}

    def request(
        self, uri: str, method: str = "GET", body: bytes | str | BinaryIO | None = None,
        headers: dict[str, str] | None = None, **kwargs: object,
    ) -> tuple[Response, bytes]:
        if isinstance(body, str):
            payload = body.encode()
        elif isinstance(body, bytes) or body is None:
            payload = body or b""
        else:
            payload = body.read()
        self.calls.append((method, uri, payload, {key.lower(): value for key, value in (headers or {}).items()}))
        status, result, response_headers = self._replies.pop(0)
        content = result if isinstance(result, bytes) else json.dumps(result).encode()
        return Response({"status": str(status), "content-type": "application/json", **response_headers}), content

    def close(self) -> None:
        self.closed = True


class GoogleDriveAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = _Transport([(200, {"access_token": "test-access", "expires_in": 3600,
                                       "token_type": "Bearer", "scope": DRIVE_FILE_SCOPE}, {})])
        self.api = GoogleDriveAPI(DriveOAuth("test-client", "test-secret", "test-refresh"))

    def test_folder_upload_and_exact_id_lookup_use_real_sdk(self) -> None:
        folder = {"id": "folder-id", "mimeType": "application/vnd.google-apps.folder", "ownedByMe": True,
                  "trashed": False, "shared": False, "capabilities": {"canAddChildren": True},
                  "appProperties": {"meetingIntakeSandbox": "v1"}}
        generate = _Transport([(200, {"ids": ["folder-id"]}, {})])
        create = _Transport([(200, {"id": "folder-id"}, {})])
        verify = _Transport([(200, folder, {})])
        upload = _Transport([(200, {}, {"location": "https://www.googleapis.com/upload/fixture"}),
                             (200, {"id": "planned-id"}, {})])
        missing = _Transport([(404, {"error": {"message": "test missing"}}, {})])
        transports = (self.token, generate, create, verify, upload, missing)
        with patch("jeonggi_workflow.integrations.drive.httplib2.Http", side_effect=transports):
            self.assertEqual(self.api.create_sandbox_folder(), "folder-id")
            self.api.upload_original("planned-id", "folder-id", "run-id", "audio/wav", b"fixture")
            self.assertIsNone(self.api.get_file("missing-id"))
        self.assertTrue(all(transport.closed for transport in transports))
        self.assertEqual(len(self.token.calls), 1)
        method, uri, body, _ = self.token.calls[0]
        self.assertEqual((method, uri), ("POST", GOOGLE_TOKEN_URI))
        self.assertEqual(parse_qs(body.decode())["scope"], [DRIVE_FILE_SCOPE])
        self.assertEqual(json.loads(create.calls[0][2])["id"], "folder-id")
        self.assertEqual(urlsplit(verify.calls[0][1]).path, "/drive/v3/files/folder-id")
        self.assertEqual(urlsplit(missing.calls[0][1]).path, "/drive/v3/files/missing-id")
        start, write = upload.calls
        self.assertEqual(start[0], "POST")
        self.assertEqual(json.loads(start[2]), {"id": "planned-id", "parents": ["folder-id"],
                                                "name": "recording-run-id.wav", "mimeType": "audio/wav",
                                                "appProperties": {"meetingIntakeRun": "run-id"}})
        self.assertEqual(start[3]["authorization"], "Bearer test-access")
        self.assertEqual((write[0], write[2]), ("PUT", b"fixture"))

    def test_max_size_resumable_upload_keeps_308_on_same_session(self) -> None:
        audio = bytes(MAX_AUDIO_BYTES)
        chunk_size = 8 * 1024 * 1024
        session_path = "/upload/fixture"
        reservations: list[str] = []
        received_digest = sha256()
        received = 0
        chunk_count = 0

        def exchange(
            _connection: object, uri: str, method: str, body: bytes | str | BinaryIO | None,
            headers: dict[str, str],
        ) -> tuple[Response, bytes]:
            nonlocal received, chunk_count
            path = urlsplit(uri).path
            if path == "/token":
                return self.token.request(uri, method, body, headers)
            if method == "POST":
                self.assertEqual(path, "/upload/drive/v3/files")
                assert isinstance(body, (str, bytes))
                reservations.append(json.loads(body)["id"])
                self.assertEqual(headers["x-upload-content-length"], str(len(audio)))
                return Response({"status": "200", "location": f"https://www.googleapis.com{session_path}"}), b""

            self.assertEqual((method, path), ("PUT", session_path))
            end = min(received + chunk_size, len(audio))
            self.assertEqual(headers["content-range"], f"bytes {received}-{end - 1}/{len(audio)}")
            assert body is not None and not isinstance(body, str)
            payload = body if isinstance(body, bytes) else body.read()
            self.assertEqual(len(payload), end - received)
            received_digest.update(payload)
            received = end
            chunk_count += 1
            if received < len(audio):
                return Response({"status": "308", "range": f"bytes=0-{received - 1}"}), b""
            return Response({"status": "200", "content-type": "application/json"}), b'{"id":"planned-id"}'

        # 네트워크만 대체하고 httplib2의 리다이렉트 처리는 실제로 거친다.
        with (patch.object(Http, "_conn_request", side_effect=exchange),
              patch("socket.socket.connect", side_effect=AssertionError("테스트에서 외부 연결 금지"))):
            self.api.upload_original("planned-id", "folder-id", "run-id", "audio/wav", audio)

        self.assertEqual(reservations, ["planned-id"])
        self.assertEqual(received, len(audio))
        self.assertEqual(chunk_count, (len(audio) + chunk_size - 1) // chunk_size)
        self.assertEqual(received_digest.digest(), sha256(audio).digest())

    def test_change_cursor_and_channel_contract_use_real_sdk(self) -> None:
        start = _Transport([(200, {"startPageToken": "start"}, {})])
        watch = _Transport([(200, {"id": "channel-id", "resourceId": "resource-id", "expiration": "9000"}, {})])
        page = _Transport([(200, {"nextPageToken": "continue", "changes": [
            {"fileId": "same-id"}, {"fileId": "same-id"}, {"fileId": "gone", "removed": True},
        ]}, {})])
        stop = _Transport([(204, {}, {})])
        url = "https://sandbox.example.invalid/drive/notifications"
        with patch("jeonggi_workflow.integrations.drive.httplib2.Http", side_effect=(self.token, start, watch, page, stop)):
            self.assertEqual(self.api.start_cursor(), "start")
            self.assertEqual(self.api.watch("start", "channel-id", "fixture-token", url, 9000), ("resource-id", 9000))
            self.assertEqual(self.api.changes("start"), ChangePage(("same-id",), "continue", True))
            self.api.stop_watch("channel-id", "resource-id")
        self.assertEqual(urlsplit(start.calls[0][1]).path, "/drive/v3/changes/startPageToken")
        self.assertEqual(urlsplit(watch.calls[0][1]).path, "/drive/v3/changes/watch")
        self.assertEqual(json.loads(watch.calls[0][2]), {"id": "channel-id", "type": "web_hook", "address": url,
                                                        "token": "fixture-token", "expiration": "9000"})
        self.assertEqual(parse_qs(urlsplit(page.calls[0][1]).query)["pageToken"], ["start"])
        self.assertEqual(json.loads(stop.calls[0][2]), {"id": "channel-id", "resourceId": "resource-id"})

    def test_stop_watch_accepts_only_drive_channel_not_found(self) -> None:
        def missing(message: str) -> dict:
            return {"error": {"code": 404, "message": message,
                              "errors": [{"domain": "global", "reason": "notFound", "message": message}]}}

        absent = _Transport([(404, missing("Channel not found"), {})])
        unrelated = _Transport([(404, missing("File not found: fixture"), {})])
        other_channel = _Transport([(404, missing("Channel 'different-id' not found for project '12345'"), {})])
        unstructured = _Transport([(404, b"Page not found", {})])
        forbidden = _Transport([(403, {"error": {"message": "fixture forbidden"}}, {})])
        with patch("jeonggi_workflow.integrations.drive.httplib2.Http",
                   side_effect=(self.token, absent, unrelated, other_channel, unstructured, forbidden)):
            self.api.stop_watch("previous-id", "previous-resource")
            for status in (404, 404, 404, 403):
                with self.assertRaises(DriveRequestError) as blocked:
                    self.api.stop_watch("previous-id", "previous-resource")
                self.assertEqual(blocked.exception.status, status)
                self.assertNotIn("fixture", str(blocked.exception))
        for transport in (absent, unrelated, other_channel, unstructured, forbidden):
            [(method, uri, body, _)] = transport.calls
            self.assertEqual((method, urlsplit(uri).path), ("POST", "/drive/v3/channels/stop"))
            self.assertEqual(json.loads(body), {"id": "previous-id", "resourceId": "previous-resource"})

    def test_restart_from_saved_cursor_after_google_reports_exact_channel_missing(self) -> None:
        with TemporaryDirectory(prefix="drive-watch-restart-") as temp:
            folder = "fixture-folder"
            store = DriveStore(Path(temp) / "state.sqlite3")
            expiry = time() + 600
            self.assertIsNotNone(store.reserve_watch(Watch(folder, "saved-cursor", "previous-id", "digest", None, expiry)))
            self.assertTrue(store.confirm_watch("previous-id", "previous-resource", expiry))
            message = "Channel 'previous-id' not found for project '12345'"
            absent = _Transport([(404, {"error": {"code": 404, "message": message,
                                     "errors": [{"domain": "global", "reason": "notFound", "message": message}]}}, {})])
            start = _Transport([(200, {"id": "new-channel", "resourceId": "new-resource",
                                      "expiration": str(int(expiry * 1000))}, {})])
            feed = DriveFeed(store, self.api, folder)
            with (patch("jeonggi_workflow.integrations.drive.httplib2.Http", side_effect=(self.token, absent, start)),
                  patch.object(self.api, "require_sandbox_folder") as folder_check,
                  patch("jeonggi_workflow.workflow.drive_intake.uuid4", return_value=SimpleNamespace(hex="new-channel"))):
                feed.stop_watch()
                stopped = store.watch_for(folder)
                assert stopped is not None
                self.assertIsNone(stopped.channel_id)
                self.assertEqual(stopped.cursor, "saved-cursor")
                feed.register_watch("https://sandbox.example.invalid/drive/notifications")
            folder_check.assert_called_once_with(folder)
            ready = store.watch_for(folder)
            assert ready is not None
            self.assertTrue(ready.active)
            self.assertEqual((ready.channel_id, ready.cursor), ("new-channel", "saved-cursor"))
            [(method, uri, body, _)] = absent.calls
            self.assertEqual((method, urlsplit(uri).path), ("POST", "/drive/v3/channels/stop"))
            self.assertEqual(json.loads(body), {"id": "previous-id", "resourceId": "previous-resource"})
            self.assertEqual(len(start.calls), 1)
            self.assertEqual(parse_qs(urlsplit(start.calls[0][1]).query)["pageToken"], ["saved-cursor"])

    def test_download_reads_only_exact_original_and_rejects_excess_bytes(self) -> None:
        media = _Transport([(200, b"audio", {"content-length": "5"})])
        excess = _Transport([(200, b"too big", {"content-length": "7"})])
        with patch("jeonggi_workflow.integrations.drive.httplib2.Http", side_effect=(self.token, media, excess)):
            output = BytesIO()
            self.api.download_original("exact-id", output, size=5)
            self.assertEqual(output.getvalue(), b"audio")
            rejected = BytesIO()
            with self.assertRaises(DriveRequestError):
                self.api.download_original("exact-id", rejected, size=5)
            self.assertEqual(rejected.getvalue(), b"")
        method, uri, _, headers = media.calls[0]
        self.assertEqual((method, urlsplit(uri).path), ("GET", "/drive/v3/files/exact-id"))
        self.assertEqual(parse_qs(urlsplit(uri).query)["alt"], ["media"])
        self.assertEqual(headers["authorization"], "Bearer test-access")
        self.assertTrue(media.closed and excess.closed)


class SlackDownloadTests(unittest.TestCase):
    def test_token_goes_to_slack_only_and_redirects_are_not_followed(self) -> None:
        slack = SlackWebAPI("test-token")
        file = SlackFile("FTEST", "UTEST", "audio/wav", 3, True, "https://files.slack.com/files-pri/fixture")
        with patch("jeonggi_workflow.integrations.slack.HTTPSConnection") as connect:
            with self.assertRaises(SlackRequestError):
                slack.download_audio(replace(file, download_url="https://elsewhere.example.invalid/files-pri/fixture"))
            connect.assert_not_called()
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            with self.assertRaises(SlackRequestError):
                slack.download_audio(file)
            connect.assert_called_once_with("files.slack.com", timeout=10)
            connect.return_value.request.assert_called_once_with(
                "GET", "/files-pri/fixture", headers={"Authorization": "Bearer test-token"},
            )
            response.status = 200
            response.read.return_value = b"wav"
            self.assertEqual(slack.download_audio(file), b"wav")
            response.read.assert_called_once_with(4)
            response.read.return_value = b"long"
            with self.assertRaises(SlackRequestError):
                slack.download_audio(file)


class GoogleDriveSetupTests(unittest.TestCase):
    def test_authorize_checks_narrow_scope_and_never_overwrites(self) -> None:
        with TemporaryDirectory(prefix="drive-setup-tests-") as temp:
            parent = Path(temp)
            client = parent / "client.json"
            config = {"installed": {"client_id": "test-client", "client_secret": "test-secret",
                                    "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": GOOGLE_TOKEN_URI}}
            client.write_text(json.dumps(config), encoding="utf-8")
            destination = parent / ".env"
            with (patch("jeonggi_workflow.drive_setup.InstalledAppFlow") as flow,
                  patch("jeonggi_workflow.drive_setup.GoogleDriveAPI") as api):
                authorize = flow.from_client_config.return_value.run_local_server
                authorize.return_value = SimpleNamespace(refresh_token="test-refresh", granted_scopes=[DRIVE_FILE_SCOPE])
                _authorize(client, destination)
                flow.from_client_config.assert_called_once_with(config, [DRIVE_FILE_SCOPE], autogenerate_code_verifier=True)
                self.assertEqual(authorize.call_args.kwargs["host"], "127.0.0.1")
                api.return_value.start_cursor.assert_called_once_with()
                self.assertEqual(DriveOAuth.from_dotenv(destination), DriveOAuth("test-client", "test-secret", "test-refresh"))
                with self.assertRaisesRegex(ValueError, "덮어쓰지"):
                    _authorize(client, destination)
                self.assertEqual(authorize.call_count, 1)

    def test_authorize_rejects_worktree_and_non_google_token_endpoint(self) -> None:
        with TemporaryDirectory(prefix="drive-setup-tests-") as temp:
            parent = Path(temp)
            client = parent / "client.json"
            client.write_text(json.dumps({"installed": {"client_id": "test-client", "client_secret": "test-secret",
                                                        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                                                        "token_uri": "https://elsewhere.example.invalid/token"}}), encoding="utf-8")
            destination = parent / ".env"
            with patch("jeonggi_workflow.drive_setup.InstalledAppFlow") as flow:
                with self.assertRaisesRegex(ValueError, "Desktop OAuth"):
                    _authorize(client, destination)
                (parent / ".git").mkdir()
                with self.assertRaisesRegex(ValueError, "Git 작업 트리 밖"):
                    _authorize(client, destination)
                flow.from_client_config.assert_not_called()
                self.assertFalse(destination.exists())
