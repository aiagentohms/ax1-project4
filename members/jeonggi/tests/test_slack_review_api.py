"""Slack SDK 대역으로 실제 어댑터의 DM·스레드 검증 계약을 시험한다."""
from copy import deepcopy
import unittest
from typing import Any
from unittest.mock import Mock, patch

from test_drive_intake import _SETTINGS
from jeonggi_workflow.integrations.slack import SlackRequestError, SlackWebAPI
from jeonggi_workflow.integrations.slack_review import DMShareError, SlackReviewWebAPI

_DM, _ROOT, _REPLY = "DPRIVATE", "1600000001.000001", "1600000002.000001"
_FILE, _BOT = "FATTACHMENT", "UBOT"


def _url(ts: str) -> str:
    return f"https://fixture.slack.com/archives/{_DM}/p{ts.replace('.', '')}"


class _Response(dict):
    headers = {"x-oauth-scopes": "im:write, chat:write, files:read, files:write, commands"}


class SlackReviewAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = SlackReviewWebAPI(_SETTINGS, SlackWebAPI("xoxb-test"))
        self.sdk = Mock()
        client = patch.object(self.api, "_client", self.sdk)
        client.start()
        self.addCleanup(client.stop)
        self.sdk.auth_test.return_value = _Response(team_id=_SETTINGS.team_id, user_id=_BOT, bot_id="BTEST")
        self.sdk.conversations_open.return_value = {"channel": {"id": _DM, "is_im": True, "user": _SETTINGS.approver_user_id}}
        self.sdk.chat_getPermalink.side_effect = lambda *, channel, message_ts: {
            "channel": channel, "permalink": _url(message_ts) + ("?thread_ts=" + _ROOT if message_ts == _REPLY else "")}
        self.sdk.chat_postMessage.return_value = {"channel": _DM, "ts": _ROOT, "message": {
            "text": "status", "user": _BOT, "app_id": _SETTINGS.app_id}}
        self.sdk.chat_update.return_value = {"channel": _DM, "ts": _ROOT, "message": {"text": "next", "user": _BOT}}
        self.sdk.files_upload_v2.return_value = {"files": [{"id": _FILE}]}
        self.file: dict[str, Any] = {"id": _FILE, "user": _BOT, "mode": "hosted", "is_external": False, "is_public": False,
                     "public_url_shared": False, "shares": {"private": {_DM: [{"ts": _REPLY}]}}}
        self.sdk.files_info.return_value = {"file": self.file}
        self.clips = [("speaker-01.wav", "화자 1", b"RIFF-test-WAVE")]

    def test_exact_dm_message_and_file_thread_are_read_back(self) -> None:
        self.api.check(samples=True)
        self.assertEqual(self.api.open_dm(), _DM)
        self.assertEqual(self.api.post_status(_DM, "status", []), _ROOT)
        self.api.update_status(_DM, _ROOT, "next", [])
        self.assertEqual(self.api.send_samples(_DM, _ROOT, self.clips), (_FILE,))
        self.sdk.conversations_open.assert_called_with(users=_SETTINGS.approver_user_id, return_im=True, prevent_creation=True)
        self.sdk.chat_update.assert_called_once_with(channel=_DM, ts=_ROOT, text="next", blocks=[], mrkdwn=False)
        self.sdk.files_upload_v2.assert_called_once_with(channel=_DM, thread_ts=_ROOT, request_file_info=False,
            file_uploads=[{"filename": "speaker-01.wav", "title": "화자 1", "file": b"RIFF-test-WAVE"}])
        self.sdk.files_info.assert_called_once_with(file=_FILE)
        self.sdk.chat_getPermalink.assert_any_call(channel=_DM, message_ts=_REPLY)

    def test_refuses_other_partner_or_slack_connect_before_any_sample_upload(self) -> None:
        self.api.check(samples=True)
        for room in (
            {"id": _DM, "user": "UOTHER", "is_im": True},
            {"id": "CGENERAL", "user": _SETTINGS.approver_user_id, "is_im": False},
            {"id": _DM, "user": _SETTINGS.approver_user_id, "is_im": True, "is_ext_shared": True},
            {"id": "DOTHER", "user": _SETTINGS.approver_user_id, "is_im": True},
        ):
            with self.subTest(room=room):
                self.sdk.conversations_open.return_value = {"channel": room}
                with self.assertRaises(SlackRequestError):
                    self.api.send_samples(_DM, _ROOT, self.clips)
        self.sdk.files_upload_v2.assert_not_called()

    def test_fails_closed_on_missing_scope_or_wrong_workspace(self) -> None:
        self.sdk.auth_test.return_value = _Response(team_id="TOTHER", user_id=_BOT, bot_id="BTEST")
        with self.assertRaisesRegex(SlackRequestError, "workspace_mismatch"):
            self.api.check(samples=False)
        partial = _Response(team_id=_SETTINGS.team_id, user_id=_BOT, bot_id="BTEST")
        partial.headers = {"X-OAuth-Scopes": "im:write,chat:write,files:read,commands"}
        self.sdk.auth_test.return_value = partial
        self.api.check(samples=False)
        with self.assertRaisesRegex(SlackRequestError, "missing_scope"):
            self.api.check(samples=True)
        self.sdk.chat_postMessage.assert_not_called()

    def test_requires_exact_thread_and_private_file_scope_on_readback(self) -> None:
        self.api.check(samples=True)
        for case in ("public", "wrong_room", "wrong_thread"):
            with self.subTest(case=case):
                file = deepcopy(self.file)
                reply_query = "?thread_ts=" + _ROOT
                if case == "public":
                    file["public_url_shared"] = True
                elif case == "wrong_room":
                    file["shares"]["private"]["DOTHER"] = [{"ts": _REPLY}]
                else:
                    reply_query = "?thread_ts=1.000001"
                self.sdk.files_info.return_value = {"file": file}
                self.sdk.chat_getPermalink.side_effect = lambda *, channel, message_ts: {
                    "channel": channel, "permalink": _url(message_ts) + (reply_query if message_ts == _REPLY else "")}
                self.sdk.files_upload_v2.reset_mock()
                with self.assertRaises(DMShareError) as error:
                    self.api.send_samples(_DM, _ROOT, self.clips)
                self.assertEqual(error.exception.file_ids, (_FILE,))
                self.sdk.files_upload_v2.assert_called_once()

    def test_does_not_send_second_write_during_delayed_readback(self) -> None:
        self.api.check(samples=True)
        self.sdk.files_info.side_effect = [{"file": {**self.file, "shares": {}}}, {"file": self.file}]
        with patch("jeonggi_workflow.integrations.slack_review.sleep"):
            self.assertEqual(self.api.send_samples(_DM, _ROOT, self.clips), (_FILE,))
        self.sdk.files_upload_v2.assert_called_once()
        self.assertEqual(self.sdk.files_info.call_count, 2)
