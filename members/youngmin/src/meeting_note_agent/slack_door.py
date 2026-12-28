"""Slack 문: 채널에 올라온 전사본을 접수하고, 버튼으로 승인을 받는다. 등록은 아직 가짜라 밖에 쓰지 않는다.

사용법 (저장소 루트에서. 먼저 docs/SLACK.md 대로 앱을 만들고 .env 를 채운다)
  uv run --project members/youngmin python -m meeting_note_agent.slack_door      (끄기: Ctrl+C)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.request
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

from . import config, slack_view as view
from .approval import ApprovalService
from .graph import draft_version
from .registration import dry_tools
from .store import AlreadyRunning
from .transcript import parse_transcript
from .usage import require_price

log = logging.getLogger(__name__)

ACCEPTED = {".txt", ".md"}
MAX_BYTES = 1_000_000
REMIND_AFTER_SECONDS = 24 * 60 * 60

_REFUSED = {
    "denied": "이 버튼을 누를 수 있는 사람이 아닙니다. 바뀐 것은 없습니다.",
    "already": "이미 처리된 요청입니다. 바뀐 것은 없습니다.",
    "stale": "초안이 바뀌었습니다. 새 승인 요청을 확인해 주세요.",
    "unknown": "이 요청의 기록이 없습니다. 파일을 다시 올려 주세요.",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def download(url: str, token: str) -> bytes:
    """Slack 에 있는 파일을 내려받는다. 실패는 모두 OSError 로 낸다."""
    parts = urlsplit(url)
    if (parts.scheme, parts.netloc) != ("https", "files.slack.com"):
        raise OSError("Slack 파일 주소가 아님")
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=30) as response:
        #: 권한이 모자라면 오류 대신 로그인 페이지(HTML)가 올 수 있다. 그것을 전사본으로 읽지 않는다.
        if response.headers.get_content_type() == "text/html":
            raise OSError("파일 대신 로그인 페이지가 옴")
        return response.read(MAX_BYTES + 1)


class SlackDoor:
    def __init__(self, service: ApprovalService, client, channel: str, approvers: set[str], fetch=download):
        self.service, self.store, self.client = service, service.store, client
        self.channel, self.approvers, self.fetch = channel, approvers, fetch

    def register(self, app: App) -> None:
        """Slack 이 보내는 것과 처리할 함수를 짝짓는다."""
        #: Bolt 는 함수의 인자 이름(ack, body, event …)을 보고 알맞은 값을 넣어 준다.
        app.event("file_shared")(self.on_file)
        app.action("open_accept")(self.on_open_accept)
        app.action("decline")(self.on_decline)
        app.action("open_edit")(self.on_open_edit)
        app.action("open_reject")(self.on_open_reject)
        app.action("approve")(self.on_approve)
        app.action("check")(self.on_check)
        app.view("accept")(self.on_accept)
        app.view("edit")(self.on_edit)
        app.view("reject")(self.on_reject)

    # ── 올리기와 접수 ──────────────────────────────────

    def on_file(self, event, body) -> None:
        """파일이 올라왔다. 받는 형식이면 접수 메시지를 보낸다."""
        #: 봇이 스스로 올린 파일은 여기까지 오지 않는다. Bolt 가 자기 봇이 낸 이벤트를 먼저 걸러 준다.
        if event["channel_id"] != self.channel:
            return
        #: Slack 은 응답을 못 받았다고 여기면 같은 이벤트를 다시 보낸다. event_id 가 같으면 같은 이벤트다.
        if not self.store.new_event(body["event_id"]):
            return
        #: 이벤트에는 파일 ID 만 들어 있다. 이름과 주소, 올린 메시지의 자리는 files.info 로 묻는다.
        file = self.client.files_info(file=event["file_id"])["file"]
        if Path(file["name"]).suffix.lower() not in ACCEPTED or file.get("is_external"):
            return
        thread = self._thread_of(file)
        try:
            content = self.fetch(file["url_private_download"], self.client.token)
            if len(content) > MAX_BYTES:
                return self._say(thread, "파일이 1MB 를 넘어 읽지 않았습니다. 전사본만 담아 다시 올려 주세요.")
            #: utf-8-sig: 윈도우 메모장이 파일 맨 앞에 붙이는 표시(BOM)가 있으면 떼고 읽는다.
            text = content.decode("utf-8-sig")
        except OSError:
            log.exception("파일 내려받기 실패 %s", event["file_id"])
            return self._say(thread, "파일을 내려받지 못했습니다. 다시 올려 주세요.")
        except UnicodeDecodeError:
            return self._say(thread, "UTF-8 글 파일이 아니어서 읽지 못했습니다. UTF-8 로 저장해 다시 올려 주세요.")
        if not parse_transcript(text)[0]:
            return self._say(thread, "읽을 수 있는 발화가 없습니다. 한 줄에 `이름: 발언` 모양으로 적어 다시 올려 주세요.")

        #: 회의 키 = 파일 내용의 해시. 이름을 바꿔 올려도, 다른 사람이 올려도 내용이 같으면 같은 회의다.
        key = "m_" + hashlib.sha256(content).hexdigest()[:12]
        intake = {"channel": self.channel, "thread_ts": thread, "file_name": file["name"], "content": text}
        try:
            run_id = self.store.create_run(key, intake=intake)
        except AlreadyRunning:
            return self._say(thread, self._already(key))
        self.announce(run_id)

    def on_open_accept(self, ack, body, action) -> None:
        #: 버튼은 3초 안에 ack 하지 않으면 누른 사람에게 오류가 보인다. 그래서 모든 처리의 첫 줄이 ack 다.
        ack()
        run_id = action["value"]
        if self._press(body, run_id, "open_accept", allowed=self._is_approver(body)):
            intake = self.store.get_intake(run_id)
            names = view.speakers(parse_transcript(intake["content"])[0])
            modal = view.intake_modal(run_id, Path(intake["file_name"]).stem, date.today().isoformat(), names, self.store.known_roles(), self.store.known_contacts())
            self.client.views_open(trigger_id=body["trigger_id"], view=modal)

    def on_decline(self, ack, body, action) -> None:
        ack()
        if self._press(body, action["value"], "decline", allowed=self._is_approver(body)):
            self.announce(action["value"])

    def on_accept(self, ack, body) -> None:
        """접수 창을 제출했다. 재료를 저장하고 초안을 만들기 시작한다."""
        run_id = body["view"]["private_metadata"]
        intake = self.store.get_intake(run_id)
        utterances, unread = parse_transcript(intake["content"])
        meeting, absent, contacts, errors = view.read_intake(body["view"]["state"]["values"], view.speakers(utterances))
        if not errors and self.store.same_meeting(meeting["title"], meeting["date"]):
            errors["title"] = "제목과 날짜가 같은 회의가 이미 진행 중이거나 등록됐습니다. 다른 회의라면 제목을 다르게 적어 주세요."
        if errors:
            #: 창을 닫지 않고 그 칸 아래에 오류를 띄운다. 적은 내용은 그대로 남아 있다.
            return ack(response_action="errors", errors=errors)
        ack()
        run = self.store.get_run(run_id)
        material = {
            "meeting": {"meeting_id": run["meeting_key"], **meeting}, "utterances": utterances,
            "absent_recipients": absent, "contacts": contacts, "unread_lines": unread,
        }
        #: 누른 사람이 이 회의의 승인자가 된다 (D-006).
        changes = {"approver": body["user"]["id"], "material": json.dumps(material, ensure_ascii=False)}
        if self._press(body, run_id, "accept", allowed=self._is_approver(body), **changes):
            #: 초안은 몇 초에서 몇 분이 걸린다. 접수 메시지를 먼저 "접수했습니다" 로 바꿔, 눌렀는데 아무 일도 없는 것처럼 보이지 않게 한다.
            self.announce(run_id)
            self._advance(run_id)

    # ── 검토 ──────────────────────────────────────────

    def on_approve(self, ack, body, action) -> None:
        ack()
        run_id, version = action["value"].split(":")
        draft = self.store.get_draft(run_id, version)
        checked, left = view.read_checks(body.get("state"), draft) if draft else (None, 0)
        if left:
            #: 확인이 필요한 일이 남아 있으면 등록하지 않는다. 자격과 판은 여기서도 저장소가 먼저 본다.
            if self._press(body, run_id, "unchecked", version):
                self._whisper(body, run_id, f"확인이 필요한 일 {left}건이 아직 체크되지 않아 승인하지 않았습니다. 체크한 뒤 다시 [승인] 을 눌러 주세요. 틀린 것은 [고쳐서 승인] 에서 고치거나 뺍니다.")
            return
        #: 체크한 일은 '확정' 으로 바뀐 새 판이 된다. AI 가 낸 처음 판은 그대로 남는다.
        new = (draft_version(checked), checked) if checked != draft else None
        if self._press(body, run_id, "approve", version, new_draft=new):
            self._advance(run_id)

    def on_check(self, ack) -> None:
        """체크박스를 켜고 껐다. 값은 [승인] 을 누를 때 함께 오므로 받았다고만 답한다."""
        ack()

    def on_open_edit(self, ack, body, action) -> None:
        ack()
        run_id, version = action["value"].split(":")
        if self._press(body, run_id, "open_edit", version):
            #: 메시지에서 이미 체크한 일은 창에서도 '확정' 이 켜진 채로 보인다.
            checked, _ = view.read_checks(body.get("state"), self.store.get_draft(run_id, version))
            modal = view.edit_modal(action["value"], checked, self.service.review(run_id))
            self.client.views_open(trigger_id=body["trigger_id"], view=modal)

    def on_edit(self, ack, body) -> None:
        """고친 내용으로 승인한다."""
        run_id, version = body["view"]["private_metadata"].split(":")
        meeting_date = self.service.review(run_id)["meeting"]["date"]
        draft, errors = view.read_edit(body["view"]["state"]["values"], self.store.get_draft(run_id, version), meeting_date)
        if errors:
            return ack(response_action="errors", errors=errors)
        ack()
        #: version 은 창을 열 때 본 판이고 new_draft 는 고친 판이다. 앞의 것으로 "아직 그 판인가" 를 확인하고 뒤의 것으로 바꾼다.
        if self._press(body, run_id, "approve", version, new_draft=(draft_version(draft), draft)):
            self._advance(run_id)

    def on_open_reject(self, ack, body, action) -> None:
        ack()
        run_id, version = action["value"].split(":")
        if self._press(body, run_id, "open_reject", version):
            self.client.views_open(trigger_id=body["trigger_id"], view=view.reject_modal(action["value"]))

    def on_reject(self, ack, body) -> None:
        ack()
        run_id, version = body["view"]["private_metadata"].split(":")
        reason = body["view"]["state"]["values"]["reason"]["v"]["value"]
        if self._press(body, run_id, "reject", version, reason=reason):
            self._advance(run_id)

    # ── 알리기 ────────────────────────────────────────

    def announce(self, run_id: str) -> None:
        """저장소의 지금 상태를 Slack 에 그린다. 이미 알린 상태면 아무것도 하지 않는다."""
        run, intake = self.store.get_run(run_id), self.store.get_intake(run_id)
        if intake is None or intake["announced"] == run["status"]:
            return
        utterances, unread = parse_transcript(intake["content"])
        blocks = view.intake_message(run, intake["file_name"], utterances, unread)
        self._draw(intake, "intake_ts", "전사본을 받았습니다. 접수할지 골라 주세요.", blocks)
        thread = intake["thread_ts"] or intake["intake_ts"]

        if run["draft_version"]:
            draft, review = self.store.get_draft(run_id, run["draft_version"]), self.service.review(run_id)
            text = "회의록 초안의 승인을 기다립니다."
            #: 처음 보낼 때는 이름을 코드 모양으로 두고, 곧바로 고치면서 @ 로 바꾼다.
            #: 앱이 보낸 메시지의 @ 는 채널에 있는 그 사람에게 알림을 보낸다. 승인 전의 초안으로 담당자를 부르지 않으려는 것이다.
            #: https://docs.slack.dev/messaging/formatting-message-text#mentioning-users
            #: 고칠 때는 알림이 가지 않는다는 말은 문서에서 찾지 못했다. 실제 Slack 에서 확인한다 (docs/SLACK.md 4절).
            if intake["approval_ts"] is None:
                self._draw(intake, "approval_ts", text, view.approval_message(run, draft, review), thread)
            if review.get("contacts") or run["status"] != "WAITING_APPROVAL":
                self._draw(intake, "approval_ts", text, view.approval_message(run, draft, review, self._members()), thread)
        if run["status"] == "WAITING_APPROVAL":
            self._schedule_reminder(run, thread)
        elif run["status"] in ("SUCCEEDED", "REJECTED", "FAILED", "MANUAL_REQUIRED"):
            self._cancel_reminder(intake)
            self._say(thread, view.closing(run))
        self.store.update_intake(run_id, announced=run["status"])

    def _draw(self, intake: dict, column: str, text: str, blocks: list[dict], thread: str | None = None) -> None:
        """메시지가 없으면 보내고, 있으면 고친다."""
        if intake[column] is None:
            sent = self.client.chat_postMessage(channel=intake["channel"], thread_ts=thread or intake["thread_ts"], text=text, blocks=blocks)
            intake[column] = sent["ts"]
            self.store.update_intake(intake["run_id"], **{column: sent["ts"]})
            return
        try:
            self.client.chat_update(channel=intake["channel"], ts=intake[column], text=text, blocks=blocks)
        except SlackApiError:
            log.exception("메시지 고치기 실패 %s", intake["run_id"])

    def _schedule_reminder(self, run: dict, thread: str) -> None:
        """24시간 뒤에 한 번 다시 알리도록 Slack 에 예약해 둔다 (D-008)."""
        try:
            sent = self.client.chat_scheduleMessage(
                channel=self.channel, thread_ts=thread, post_at=int(time.time()) + REMIND_AFTER_SECONDS,
                text=f"<@{run['approver']}> 님, 이 회의록 초안이 하루째 승인을 기다리고 있습니다.",
            )
            self.store.update_intake(run["run_id"], reminder_id=sent["scheduled_message_id"])
        except SlackApiError:
            log.exception("다시 알림 예약 실패 %s", run["run_id"])

    def _cancel_reminder(self, intake: dict) -> None:
        if intake["reminder_id"]:
            try:
                self.client.chat_deleteScheduledMessage(channel=intake["channel"], scheduled_message_id=intake["reminder_id"])
            except SlackApiError:
                #: 이미 나갔거나 1분 안에 나갈 예약은 지울 수 없다. 그대로 둔다.
                log.info("지울 예약 알림이 없음 %s", intake["run_id"])

    # ── 공통 ──────────────────────────────────────────

    def _is_approver(self, body: dict) -> bool:
        return body["user"]["id"] in self.approvers

    def _members(self) -> set[str]:
        """채널에 있는 사람의 멤버 ID. 알 수 없으면 비어 있고, 그때는 이름이 코드 모양으로 보인다."""
        #: https://docs.slack.dev/reference/methods/conversations.members — 권한 channels:read (비공개 채널은 groups:read)
        # ponytail: 앞의 200명만 본다. 더 큰 채널에서 쓰게 되면 cursor 로 이어 읽는다.
        try:
            return set(self.client.conversations_members(channel=self.channel, limit=200)["members"])
        except SlackApiError:
            log.exception("채널 사람 목록을 읽지 못함")
            return set()

    def _whisper(self, body: dict, run_id: str, text: str) -> None:
        """누른 사람에게만 보이는 말."""
        intake = self.store.get_intake(run_id)
        thread = intake and (intake["thread_ts"] or intake["intake_ts"])
        self.client.chat_postEphemeral(channel=self.channel, user=body["user"]["id"], thread_ts=thread, text=text)

    def _press(self, body: dict, run_id: str, action: str, version: str | None = None, **changes) -> bool:
        """누름을 저장소에 판정받는다. 받아들이지 않았으면 누른 사람에게만 까닭을 알리고 False."""
        user = body["user"]["id"]
        try:
            result = self.store.press(run_id, user, action, version, **changes)
        except KeyError:
            result = "unknown"
        if result == "applied":
            return True
        self._whisper(body, run_id, _REFUSED[result])
        return False

    def _advance(self, run_id: str) -> None:
        """그래프를 이어 돌리고 결과를 알린다."""
        try:
            self.service.proceed(run_id)
        except Exception:
            log.exception("실행 %s 이 멈춤", run_id)
            intake = self.store.get_intake(run_id)
            self._say(intake["thread_ts"] or intake["intake_ts"], "처리가 중간에 멈췄습니다. 봇을 다시 켜면 멈춘 곳부터 이어 갑니다.")
            return
        self.announce(run_id)

    def _say(self, thread: str | None, text: str) -> None:
        self.client.chat_postMessage(channel=self.channel, thread_ts=thread, text=text)

    def _already(self, key: str) -> str:
        """같은 파일이 이미 있을 때의 답. 그 회의의 접수 메시지로 가는 링크를 붙인다."""
        text = "같은 내용의 파일이 이미 접수됐거나 등록됐습니다. 새로 시작하지 않았습니다."
        run = self.store.open_run(key)
        intake = run and self.store.get_intake(run["run_id"])
        if not intake or not intake["intake_ts"]:
            return text
        link = self.client.chat_getPermalink(channel=intake["channel"], message_ts=intake["intake_ts"])["permalink"]
        return f"{text}\n<{link}|그 회의 보기>"

    def _thread_of(self, file: dict) -> str | None:
        """파일을 올린 메시지의 자리. 찾지 못하면 None 이고, 그때는 채널에 바로 답한다."""
        for by_channel in file.get("shares", {}).values():
            if shares := by_channel.get(self.channel):
                last = max(shares, key=lambda s: float(s["ts"]))
                return last.get("thread_ts") or last["ts"]
        return None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    missing = [n for n in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_CHANNEL_ID", "SLACK_APPROVERS") if not getattr(config, n)]
    if not os.getenv("OPENAI_API_KEY"):
        missing.append("OPENAI_API_KEY")
    if missing:
        raise SystemExit(f"members/youngmin/.env 에 채울 것: {', '.join(missing)} (만드는 법: members/youngmin/docs/SLACK.md)")
    require_price(config.OPENAI_MODEL)

    service = ApprovalService(dry_tools())
    app = App(token=config.SLACK_BOT_TOKEN)
    door = SlackDoor(service, app.client, config.SLACK_CHANNEL_ID, config.SLACK_APPROVERS)
    door.register(app)

    service.recover()
    for run_id in service.store.unannounced():
        door.announce(run_id)
    SocketModeHandler(app, config.SLACK_APP_TOKEN).start()


if __name__ == "__main__":
    main()
