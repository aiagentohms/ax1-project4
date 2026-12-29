"""설정된 검토자 한 명과의 Slack DM 외에는 쓰지 않는 어댑터."""
from collections.abc import Sequence
import re
from time import sleep
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackClientError
from slack_sdk.web.slack_response import SlackResponse

from ..config import SlackSettings
from .slack import SlackRequestError, SlackWebAPI

Clip = tuple[str, str, bytes]
Blocks = list[dict[str, object]]
MAX_DM_CLIPS = 12
_DM = re.compile(r"D[A-Z0-9]{1,31}", re.ASCII)
_FILE = re.compile(r"F[A-Z0-9]{1,31}", re.ASCII)
_TS = re.compile(r"[0-9]{1,16}\.[0-9]{6}", re.ASCII)


class DMShareError(SlackRequestError):
    def __init__(self, file_ids: tuple[str, ...]) -> None:
        super().__init__("slack_samples_readback_missing")
        self.file_ids = file_ids


class SlackReviewAPI(Protocol):
    def open_dm(self) -> str: ...
    def post_status(self, channel: str, text: str, blocks: Blocks) -> str: ...
    def update_status(self, channel: str, ts: str, text: str, blocks: Blocks) -> None: ...
    def open_modal(self, trigger: str, view: dict[str, object]) -> str: ...
    def send_samples(self, channel: str, ts: str, clips: Sequence[Clip]) -> tuple[str, ...]: ...


class SlackReviewWebAPI:
    def __init__(self, settings: SlackSettings, intake: SlackWebAPI) -> None:
        self._settings = settings
        self._intake = intake
        self._client = WebClient(token=settings.bot_token, timeout=6, retry_handlers=[])
        self.assignment_enabled = False
        self._bot_user_id: str | None = None

    def check(self, *, samples: bool) -> None:
        # https://docs.slack.dev/reference/methods/auth.test/
        self._bot_user_id = None
        try:
            auth = self._client.auth_test()
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("slack_review_auth_failed") from None
        user = auth.get("user_id")
        if (auth.get("team_id") != self._settings.team_id or not auth.get("bot_id")
                or not isinstance(user, str) or user == self._settings.approver_user_id):
            raise SlackRequestError("slack_review_workspace_mismatch")
        required = {"im:write", "chat:write", "files:read", "commands"}
        if samples:
            required.add("files:write")
        headers = {key.lower(): value for key, value in auth.headers.items()}
        scopes = headers.get("x-oauth-scopes")
        if isinstance(scopes, str) and not required.issubset(scope.strip() for scope in scopes.split(",")):
            raise SlackRequestError("slack_review_missing_scope")
        self.assignment_enabled = isinstance(scopes, str) and "users:read" in scopes.replace(" ", "").split(",")
        self._bot_user_id = user

    def _dm(self, *, expected: str | None = None, member: str | None = None) -> str:
        target = member or self._settings.approver_user_id
        # https://docs.slack.dev/reference/methods/conversations.open/
        if self._bot_user_id is None or (expected is not None and not _DM.fullmatch(expected)):
            raise SlackRequestError("slack_review_dm_not_verified")
        try:
            result = self._client.conversations_open(users=target, return_im=True,
                                                     prevent_creation=expected is not None)
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("slack_review_dm_not_verified") from None
        room = result.get("channel")
        if not isinstance(room, dict):
            raise SlackRequestError("slack_review_dm_not_verified")
        channel = room.get("id")
        if (not isinstance(channel, str) or not _DM.fullmatch(channel) or room.get("is_im") is not True
                or any(room.get(key) for key in ("is_mpim", "is_ext_shared", "is_org_shared", "is_pending_ext_shared"))
                or room.get("user") != target or (expected and channel != expected)):
            raise SlackRequestError("slack_review_dm_not_verified")
        return channel

    def open_dm(self) -> str:
        return self._dm()

    def _read_permalink(self, channel: str, ts: str, *, thread: str | None = None) -> None:
        # https://docs.slack.dev/reference/methods/chat.getPermalink/
        result = self._client.chat_getPermalink(channel=channel, message_ts=ts)
        url = result.get("permalink")
        if not isinstance(url, str) or result.get("channel") != channel:
            raise SlackRequestError("slack_review_message_not_verified")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not (parsed.hostname or "").endswith(".slack.com")
                or parsed.path != f"/archives/{channel}/p{ts.replace('.', '')}"
                or (thread is not None and parse_qs(parsed.query).get("thread_ts") != [thread])):
            raise SlackRequestError("slack_review_message_not_verified")

    def _read_message(self, response: SlackResponse, channel: str, text: str, expected: str | None = None) -> str:
        ts, msg = response.get("ts"), response.get("message")
        if (response.get("channel") != channel or not isinstance(ts, str) or not _TS.fullmatch(ts)
                or (expected is not None and ts != expected) or not isinstance(msg, dict)
                or msg.get("text") != text or msg.get("user") != self._bot_user_id):
            raise SlackRequestError("slack_review_message_not_verified")
        # https://docs.slack.dev/apis/web-api/using-web-api-with-postman/
        if expected is None and msg.get("app_id") != self._settings.app_id:
            raise SlackRequestError("slack_review_app_mismatch")
        self._read_permalink(channel, ts)
        return ts

    def post_status(self, channel: str, text: str, blocks: Blocks) -> str:
        self._dm(expected=channel)
        return self._post(channel, text, blocks)

    def member_dm(self, member: str) -> str:
        # https://docs.slack.dev/reference/methods/users.info/
        if not self.assignment_enabled or not member or member in (self._bot_user_id, "USLACKBOT"):
            raise SlackRequestError("assignment_member_invalid")
        user = self._client.users_info(user=member).get("user")
        if (not isinstance(user, dict) or user.get("id") != member or user.get("team_id") != self._settings.team_id
                or user.get("deleted") is not False or user.get("is_bot") is not False
                or any(user.get(k) for k in ("is_app_user", "is_stranger", "is_restricted", "is_ultra_restricted"))):
            raise SlackRequestError("assignment_member_invalid")
        return self._dm(member=member)

    def send_assignment(self, member: str, channel: str, text: str, blocks: Blocks) -> str:
        self._dm(expected=channel, member=member)
        return self._post(channel, text, blocks)

    def _post(self, channel: str, text: str, blocks: Blocks) -> str:
        # https://docs.slack.dev/reference/methods/chat.postMessage/
        try:
            result = self._client.chat_postMessage(channel=channel, text=text, blocks=blocks, mrkdwn=False,
                                                  unfurl_links=False, unfurl_media=False)
            return self._read_message(result, channel, text)
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("slack_review_message_not_verified") from None

    def update_status(self, channel: str, ts: str, text: str, blocks: Blocks) -> None:
        if not _DM.fullmatch(channel) or not _TS.fullmatch(ts):
            raise SlackRequestError("slack_review_message_not_verified")
        # https://docs.slack.dev/reference/methods/chat.update/
        try:
            result = self._client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks, mrkdwn=False)
            self._read_message(result, channel, text, ts)
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("slack_review_update_not_verified") from None

    def open_modal(self, trigger: str, view: dict[str, object]) -> str:
        return self._intake.open_modal(trigger, view)

    def send_samples(self, channel: str, ts: str, clips: Sequence[Clip]) -> tuple[str, ...]:
        # https://docs.slack.dev/tools/python-slack-sdk/tutorial/uploading-files/
        # https://docs.slack.dev/reference/methods/files.completeUploadExternal/
        if not _TS.fullmatch(ts) or not 0 < len(clips) <= MAX_DM_CLIPS:
            raise SlackRequestError("slack_review_sample_scope_invalid")
        self._dm(expected=channel)
        try:
            self._read_permalink(channel, ts)
            result = self._client.files_upload_v2(
                channel=channel, thread_ts=ts, request_file_info=False,
                file_uploads=[{"filename": name, "title": title, "file": wav} for name, title, wav in clips],
            )
        except (SlackClientError, OSError, ValueError):
            raise SlackRequestError("slack_review_sample_upload_not_verified") from None
        files = result.get("files")
        ids = tuple(item["id"] for item in files if isinstance(item, dict) and isinstance(item.get("id"), str)
                    and _FILE.fullmatch(item["id"])) if isinstance(files, list) else ()
        if len(ids) != len(clips) or len(set(ids)) != len(ids):
            raise DMShareError(ids)
        if not all(self._verify_file(fid, channel, ts) for fid in ids):
            raise DMShareError(ids)
        return ids

    def _verify_file(self, fid: str, channel: str, thread: str) -> bool:
        # https://docs.slack.dev/reference/methods/files.info/
        # 파일 생성 직후 공유 정보가 늦을 수 있어 쓰기는 재전송하지 않고 제한적으로 읽는다.
        for delay in (0.0, 0.4, 0.8):
            if delay:
                sleep(delay)
            try:
                file = self._client.files_info(file=fid).get("file")
            except SlackApiError as error:
                if error.response.get("error") == "file_not_found":
                    continue
                return False
            except (SlackClientError, OSError, ValueError):
                return False
            if (not isinstance(file, dict) or file.get("id") != fid or file.get("user") != self._bot_user_id
                    or file.get("mode") != "hosted" or file.get("is_external") is not False
                    or file.get("is_public") is not False or file.get("public_url_shared") is not False
                    or file.get("skipped_shares")):
                return False
            shares = file.get("shares")
            if isinstance(shares, dict) and isinstance(shares.get("private"), dict):
                private = shares["private"]
                if private or shares.get("public"):
                    if set(private) != {channel} or shares.get("public"):
                        return False
                    entries = private[channel]
                    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
                        return False
                    ts = entries[0].get("ts")
                    if not isinstance(ts, str) or not _TS.fullmatch(ts):
                        return False
                    try:
                        self._read_permalink(channel, ts, thread=thread)
                    except (SlackRequestError, SlackClientError, OSError, ValueError):
                        return False
                    return True
        return False
