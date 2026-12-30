"""Slack 문: 채널에 올라온 전사본을 접수하고, 버튼으로 승인을 받고, 승인된 것을 등록한 결과를 알린다.

사용법 (저장소 루트에서. 먼저 docs/SLACK.md 와 docs/ACCOUNTS.md 대로 .env 를 채운다. 끄기: Ctrl+C)
  uv run --project members/youngmin python -m meeting_note_agent.slack_door          (승인하면 실제로 등록한다)
  uv run --project members/youngmin python -m meeting_note_agent.slack_door --dry    (연습. 승인해도 밖에 쓰지 않는다)
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import date
from itertools import batched
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import ConnectionErrorRetryHandler, RateLimitErrorRetryHandler, ServerErrorRetryHandler

from . import config, registration, slack_view as view, voices
from .approval import ApprovalService
from .board import Board
from .followup import FollowUp
from .graph import draft_version
from .gcal import CalendarTool, GoogleAuth
from .gdrive import DriveArchive
from .notion import NotionTool
from .papers import read_name
from .people import Roster
from .recorder import Recorder
from .registration import Refused, Tool, Unclear, dry_tools
from .slack_notice import SlackNotice, notice_client
from .store import AlreadyRunning, Store
from .stt import open_transcriber, problem
from .transcript import parse_transcript
from .usage import require_price

log = logging.getLogger(__name__)

ACCEPTED = {".txt", ".md"}
_RECORDINGS = {".m4a", ".mp3", ".wav", ".aac", ".amr", ".ogg", ".flac", ".mp4", ".mov", ".webm"}
MAX_BYTES = 1_000_000
REMIND_AFTER_SECONDS = 24 * 60 * 60
_EVERY_SECONDS = 600

#: 봇이 일하는 동안 화면을 다시 그리는 간격(초). 처음 1분은 3초마다, 그 뒤로는 10초마다다. 받아쓰기는 30분이 넘게 걸릴 수도 있다.
#: 메시지를 고치는 요청은 1분에 50번 남짓까지 받아 준다 (docs.slack.dev/reference/methods/chat.update · docs.slack.dev/apis/web-api/rate-limits).
# ponytail: 회의 하나가 1분에 20번까지 고친다. 셋 이상을 한꺼번에 처리하는 일이 잦아지면 회의 수에 맞춰 간격을 늘린다.
_BEAT, _SLOW_BEAT, _QUICK_BEATS = 3, 10, 20

#: 봇이 더 할 일이 없는 상태.
_ENDED = ("SUCCEEDED", "REJECTED", "FAILED", "COMPENSATED", "MANUAL_REQUIRED")

_REFUSED = {
    "denied": "이 버튼을 누를 수 있는 사람이 아닙니다. 바뀐 것은 없습니다.",
    "already": "이미 처리된 요청입니다. 바뀐 것은 없습니다.",
    "stale": "초안이 바뀌었습니다. 새 승인 요청을 확인해 주세요.",
    "unknown": "이 요청의 기록이 없습니다. 파일을 다시 올려 주세요.",
    "unlisted": "승인자 목록에 없어 처리하지 않았습니다. 목록에 있는 다른 분이 [승인 넘겨받기] 를 눌러 주세요.",
    "mine": "이미 이 회의의 승인자입니다.",
}

#: 할 일의 체크를 받아들이지 않은 까닭.
_NOT_CHECKED = {
    "gone": "이 할 일의 기록이 없어 체크를 저장하지 않았습니다. 등록이 취소됐거나, 현황에서 뺀 회의이거나, 다른 봇이 보낸 메시지입니다.",
    "denied": "이 할 일을 체크할 수 있는 사람이 아닙니다. 담당자가 바뀌었을 수 있습니다. 바뀐 것은 없습니다.",
    "cancelled": "취소된 할 일이라 체크를 저장하지 않았습니다. 하지 않으셔도 됩니다.",
    "error": "체크를 저장하지 못했습니다. 잠시 뒤에 체크를 원래대로 돌렸다가 다시 눌러 주세요.",
}


#: [다시 알리기] 가 가지 않은 까닭. 갔으면 말하지 않는다. 누른 DM 에 보낸 시각이 나타난다.
_NOT_NUDGED = {
    "gone": "이 할 일의 기록이 없어 알리지 않았습니다. 등록이 취소됐거나, 현황에서 뺀 회의이거나, 다른 봇이 보낸 메시지입니다.",
    "denied": "이 회의의 승인자만 다시 알릴 수 있습니다. 보낸 것은 없습니다.",
    "finished": "이미 모두 끝낸 일이라 알리지 않았습니다.",
    "today": "이 사람에게는 오늘 이미 다시 알렸습니다. 내일 다시 보낼 수 있습니다.",
    "failed": "Slack 이 받지 않아 알리지 못했습니다. 직접 전해 주세요.",
    "unsure": "알림이 갔는지 확인하지 못했습니다. 두 번 가지 않게 다시 보내지 않습니다. 직접 확인해 주세요.",
    "error": "다시 알리지 못했습니다. 잠시 뒤에 다시 눌러 주세요.",
}


def _urged(results: dict[str, str]) -> str:
    """홈 탭에서 알린 결과. 가지 않은 사람은 까닭마다 모아 적는다."""
    sent = sum(r == "sent" for r in results.values())
    lines = [f"✅ {sent}명에게 알렸습니다."] if sent else []
    for why, text in _NOT_NUDGED.items():
        if who := [f"<@{user}>" for user, r in results.items() if r == why]:
            lines.append(f"⚠️ {' '.join(who)} · {text}")
    return "\n".join(lines) or "새로 알릴 일이 없습니다. 그사이 끝났거나 오늘 이미 알린 일입니다."


#: [고치기] 를 하지 못한 까닭. 했으면 말하지 않는다. 누른 DM 이 고친 대로 바뀐다.
_NOT_CHANGED = {
    "gone": "이 회의의 등록 기록이 없어 고칠 수 없습니다. 등록이 취소됐거나, 현황에서 뺀 회의이거나, 다른 봇이 보낸 메시지입니다.",
    "denied": "이 회의의 승인자만 고칠 수 있습니다. 바뀐 것은 없습니다.",
    "finished": "이미 끝난 일이라 고치지 않았습니다. 고치려면 먼저 완료 체크를 끕니다.",
    "stale": "창을 열어 둔 사이에 이 할 일이 바뀌어 저장하지 않았습니다. [고치기] 를 다시 눌러 지금 내용을 확인해 주세요.",
    "untold": "고친 내용은 저장했지만 바뀐 사람에게 알림이 갔는지 확인하지 못했습니다. 직접 전해 주세요.",
    "error": "고치기를 끝내지 못했습니다. [고치기] 를 다시 눌러 지금 내용을 확인해 주세요.",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _open(url: str, token: str):
    """Slack 에 있는 파일을 연다. 실패는 모두 OSError 로 낸다."""
    parts = urlsplit(url)
    if (parts.scheme, parts.netloc) != ("https", "files.slack.com"):
        raise OSError("Slack 파일 주소가 아님")
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    response = urllib.request.build_opener(_NoRedirect).open(request, timeout=30)
    #: 권한이 모자라면 오류 대신 로그인 페이지(HTML)가 올 수 있다. 그것을 파일로 읽지 않는다.
    if response.headers.get_content_type() == "text/html":
        response.close()
        raise OSError("파일 대신 로그인 페이지가 옴")
    return response


def download(url: str, token: str) -> bytes:
    """전사본을 내려받는다. 1MB 를 넘는지 알 수 있게 한 글자 더 읽는다."""
    with _open(url, token) as response:
        return response.read(MAX_BYTES + 1)


def download_to(url: str, token: str, path: Path, size: int) -> str:
    """녹음을 파일로 내려받고 내용의 해시를 돌려준다. 큰 파일이라 1MB 씩 읽어 쓴다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with _open(url, token) as response, path.open("wb") as f:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            f.write(chunk)
        #: 도중에 끊기면 오류 없이 짧게 끝날 수 있다. 앞부분만 받아쓰지 않게 크기를 견준다.
        if f.tell() != size:
            raise OSError(f"파일이 다 오지 않음 ({f.tell()}/{size})")
    return digest.hexdigest()


class SlackDoor:
    def __init__(self, service: ApprovalService, client, channel: str, approvers: set[str], fetch=download, link=None, board: Board | None = None, recorder: Recorder | None = None, fetch_to=download_to, cut=voices.cut):
        self.service, self.store, self.client = service, service.store, client
        self.channel, self.approvers, self.fetch = channel, approvers, fetch
        #: link 는 회의록 ID 를 주소로 바꾸는 함수다 (NotionTool.page_url). 연습이면 None.
        self.link = link
        self.followup, self.board = FollowUp(service), board
        self.roster = Roster(client, channel)
        if board:
            self.followup.show = board.draw
        #: recorder 가 없으면 녹음을 받지 않는다.
        self.recorder, self.fetch_to, self.cut = recorder, fetch_to, cut
        if recorder:
            recorder.names, recorder.changed, recorder.voices = self._names, self._heard, self._voices
            recorder.during = lambda run_id: self._alive(self._show_work, run_id)
        #: 상태를 읽고 그리는 것을 한 번에 하나씩 한다. 그러지 않으면 늦게 나간 "받아쓰는 중" 이 방금 누른 [접수 안 함] 의 화면을 덮을 수 있다.
        # ponytail: 회의가 여럿이어도 자물쇠는 하나다. Slack 호출 하나(1초 안쪽)만큼 서로 기다린다.
        self._drawing = threading.Lock()

    def register(self, app: App) -> None:
        """Slack 이 보내는 것과 처리할 함수를 짝짓는다."""
        #: Bolt 는 함수의 인자 이름(ack, body, event …)을 보고 알맞은 값을 넣어 준다.
        app.event("file_shared")(self.on_file)
        app.event("app_home_opened")(self.on_home)
        app.action("open_accept")(self.on_open_accept)
        app.action("decline")(self.on_decline)
        app.action("transcribe")(self.on_transcribe)
        app.action("open_edit")(self.on_open_edit)
        app.action("open_reject")(self.on_open_reject)
        app.action("approve")(self.on_approve)
        app.action("take_over")(self.on_take_over)
        app.action("check")(self.on_check)
        #: 할 일마다 action_id 가 다르다 (done:항목 키). 앞부분이 같은 것을 모두 한 함수가 받는다.
        app.action(re.compile("^done:"))(self.on_done)
        app.action("nudge")(self.on_nudge)
        app.action("open_change")(self.on_open_change)
        app.action("urge")(self.on_urge)
        #: 주소가 달린 버튼도 눌렸다는 알림이 온다. 여는 일은 Slack 이 하므로 받았다고만 답한다.
        app.action("listen")(lambda ack: ack())
        app.view("accept")(self.on_accept)
        #: 고르는 칸은 모두 action_id 가 "v" 다. 그 가운데 봇에게 묻는 것은 접수 창의 검색 칸뿐이다.
        app.options("v")(self.on_search)
        app.view("edit")(self.on_edit)
        app.view("reject")(self.on_reject)
        app.view("pick")(self.on_pick)
        app.view("change")(self.on_change)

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
        suffix = Path(file["name"]).suffix.lower()
        if suffix in _RECORDINGS and self.recorder:
            return self._take_recording(file, suffix)
        if suffix in _RECORDINGS:
            return self._say(self._thread_of(file), "지금 켜진 봇은 녹음을 받지 않습니다. 전사본(`.txt` · `.md`)을 올려 주세요.")
        if suffix not in ACCEPTED or file.get("is_external"):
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
        utterances = parse_transcript(text)[0]
        if not utterances:
            return self._say(thread, "읽을 수 있는 발화가 없습니다. 한 줄에 `이름: 발언` 모양으로 적어 다시 올려 주세요.")
        if len(view.speakers(utterances)) > view.MAX_SPEAKERS:
            return self._say(thread, f"말한 사람이 {view.MAX_SPEAKERS}명을 넘어 받지 않았습니다. 이름이 아닌 것이 `이름:` 자리에 있는지 확인해 다시 올려 주세요.")

        #: 회의 키 = 파일 내용의 해시. 이름을 바꿔 올려도, 다른 사람이 올려도 내용이 같으면 같은 회의다.
        key = "m_" + hashlib.sha256(content).hexdigest()[:12]
        intake = {"channel": self.channel, "thread_ts": thread, "file_name": file["name"], "content": text}
        try:
            run_id = self.store.create_run(key, intake=intake)
        except AlreadyRunning:
            return self._say(thread, self._already(key))
        self.announce(run_id)
        #: 창은 버튼을 누르고 3초 안에 떠야 한다. 처음 보는 사람의 이름은 여기서 미리 물어 둔다.
        self._quietly(self.roster.refresh)

    def _take_recording(self, file: dict, suffix: str) -> None:
        """녹음을 이 컴퓨터에 내려받고 받아쓸지 묻는다. 아직 전사 서비스로 보내지 않는다."""
        thread, folder = self._thread_of(file), self.recorder.folder
        #: 크기는 내려받기 전에 Slack 이 알려 준다 (docs.slack.dev/reference/objects/file-object).
        if file.get("is_external"):
            return
        if why := problem(self.recorder.stt, file["name"], file["size"]):
            return self._say(thread, why)
        part = folder / f"{file['id']}.part"
        #: 큰 녹음은 내려받는 데 몇 분이 걸린다. "내려받는 중" 을 먼저 보내고, 다 받으면 바로 그 메시지가 접수 메시지로 바뀐다.
        #: 아직 실행이 없어 run_id 가 비어 있다. 그래서 메시지의 자리(intake_ts)는 저장소에 적히지 않고 여기에만 남는다.
        place = {"run_id": "", "channel": self.channel, "thread_ts": thread, "intake_ts": None}

        def show(beat: int = 0, seconds: int = 0) -> None:
            self._draw(place, "intake_ts", "녹음을 내려받는 중입니다.", view.downloading(file["name"], beat, seconds), thread)

        def stop(why: str) -> None:
            part.unlink(missing_ok=True)
            self._draw(place, "intake_ts", why, view.only(why), thread)

        self._quietly(show)
        try:
            with self._alive(show):
                key = "m_" + self.fetch_to(file["url_private_download"], self.client.token, part, file["size"])[:12]
        except OSError:
            log.exception("녹음 내려받기 실패 %s", file["id"])
            return stop("녹음을 내려받지 못했습니다. 다시 올려 주세요.")
        if self.store.open_run(key):
            return stop(self._already(key))
        path = part.replace(folder / f"{key}{suffix}")
        before = self.store.heard(key)
        intake = {"channel": self.channel, "thread_ts": thread, "file_name": file["name"], "content": before or "", "intake_ts": place["intake_ts"]}
        try:
            run_id = self.store.create_run(key, intake=intake, recording={"path": str(path), "state": "done" if before else "waiting"})
        except AlreadyRunning:
            #: 같은 녹음 둘이 거의 동시에 왔다. path 는 먼저 온 회의가 쓰고 있으므로 지우지 않는다 (part 는 이미 path 로 옮겨져 없다).
            return stop(self._already(key))
        if before:
            #: 전에 받아쓴 녹음이라 받아쓰기를 거치지 않는다. 목소리는 새 스레드에 다시 올린다.
            self.store.move_recording(run_id, ("done",), "done", voices=self._voices(run_id, path, before))
        self.announce(run_id)
        self._quietly(self.roster.refresh)

    def on_transcribe(self, ack, body, action) -> None:
        """[받아쓰기 시작] 이나 [다시 받아쓰기] 를 눌렀다."""
        ack()
        run_id = action["value"]
        if not self._press(body, run_id, "transcribe", allowed=self._is_approver(body)):
            return
        if not self.recorder:
            return self._whisper(body, run_id, "지금 켜진 봇은 녹음을 받아쓰지 않습니다. 봇을 켠 터미널의 안내를 봐 주세요.")
        if not self.recorder.start(run_id, body["user"]["id"]):
            return self._whisper(body, run_id, "이미 받아쓰고 있거나 끝났습니다. 바뀐 것은 없습니다.")

    def _names(self) -> list[str]:
        """전사 서비스에 알려 줄 이름: 채널 참여자. 읽지 못하면 이름 없이 받아쓴다."""
        self._quietly(self.roster.refresh)
        return [p["name"] for p in self.roster.people]

    def _heard(self, run_id: str) -> None:
        """받아쓰기의 상태가 바뀌었다. 접수 메시지를 다시 그리고, 끝났으면 시킨 사람을 부른다."""
        self._quietly(self.announce, run_id)
        rec, run = self.store.recording(run_id), self.store.get_run(run_id)
        #: 고친 메시지는 알림이 가지 않는다. 오래 걸릴 수 있어 끝났을 때만 새 글로 부른다.
        if run["status"] == "RECEIVED" and rec["state"] in ("done", "failed"):
            intake = self.store.get_intake(run_id)
            text = "다 받아썼습니다. 위 메시지에서 [접수] 를 눌러 주세요." if rec["state"] == "done" else "받아쓰지 못했습니다. 위 메시지에 까닭이 있습니다."
            self._quietly(self._say, intake["thread_ts"] or intake["intake_ts"], f"<@{rec['asked_by']}> 님, {text}")

    def _voices(self, run_id: str, path: Path, content: str) -> str | None:
        """화자마다 말한 대목을 잘라 스레드에 올리고 {화자: 듣는 주소} 를 JSON 으로 돌려준다. 할 수 없으면 None."""
        utterances = parse_transcript(content)[0]
        #: 받아쓰는 사이에 [접수 안 함] 으로 끝난 회의나, 화자가 너무 많아 접수 창을 열 수 없는 회의에는 올리지 않는다.
        if self.store.get_run(run_id)["status"] != "RECEIVED" or len(view.speakers(utterances)) > view.MAX_SPEAKERS:
            return None
        intake = self.store.get_intake(run_id)
        thread = intake["thread_ts"] or intake["intake_ts"]
        try:
            links = registration.audited(self.store.note, run_id, "slack", "voices", self._post_voices, thread, self.cut(path, utterances))
            return json.dumps(links, ensure_ascii=False)
        except Exception as e:
            #: 목소리는 고르는 데 쓰는 도움이다. 없어도 글을 보고 고를 수 있으므로 접수를 막지 않는다.
            log.exception("화자별 목소리를 올리지 못함 %s", run_id)
            lacks = isinstance(e, SlackApiError) and e.response["error"] == "missing_scope"
            why = " 앱에 `files:write` 권한이 없습니다 (docs/SLACK.md 1절)." if lacks else ""
            self._quietly(self._say, thread, f"화자별 목소리를 준비하지 못했습니다.{why} 접수 창에 적힌 말을 보고 골라 주세요.")
            return None

    def _post_voices(self, thread: str, clips: dict[str, bytes]) -> dict[str, str]:
        #: 올리는 순서(주소 받기 → 보내기 → 채널에 걸기)는 SDK 가 한다. https://docs.slack.dev/messaging/working-with-files
        links, about = {}, "화자마다 말한 대목을 세 군데까지 이어 붙였습니다. 들어 보고 접수 창에서 누구인지 골라 주세요.\n한 파일에서 두 사람의 목소리가 들리면 전사 서비스가 둘을 한 화자로 묶은 것입니다. 말을 더 많이 한 사람을 고르고, 승인할 때 [고쳐서 승인] 에서 담당자를 바로잡아 주세요."
        for some in batched(clips.items(), 10):
            files = [{"content": sound, "filename": f"{name}.m4a", "title": name} for name, sound in some]
            sent = self.client.files_upload_v2(channel=self.channel, thread_ts=thread, initial_comment=about, file_uploads=files)
            #: 올린 답에는 ID 와 제목만 있다고 적혀 있어, 듣는 주소는 따로 묻는다. https://docs.slack.dev/reference/methods/files.completeUploadExternal
            links |= {f["title"]: self.client.files_info(file=f["id"])["file"]["permalink"] for f in sent["files"]}
        return links

    def on_open_accept(self, ack, body, action) -> None:
        #: 버튼은 3초 안에 ack 하지 않으면 누른 사람에게 오류가 보인다. 그래서 모든 처리의 첫 줄이 ack 다.
        ack()
        run_id = action["value"]
        if self._press(body, run_id, "open_accept", allowed=self._is_approver(body)):
            intake = self.store.get_intake(run_id)
            try:
                people = self.roster.refresh()
            except SlackApiError:
                #: 목록 없이 창을 열면 모두 "Slack 을 쓰지 않음" 으로 접수돼 알림이 가지 않는다. 그래서 열지 않는다.
                log.exception("채널 참여자를 읽지 못함")
                return self._whisper(body, run_id, "채널 참여자를 읽지 못해 창을 열지 않았습니다. 잠시 뒤 다시 눌러 주세요. 계속되면 앱에 `users:read` 권한이 있는지 확인해 주세요 (docs/SLACK.md 1절).")
            utterances = parse_transcript(intake["content"])[0]
            #: 전사본은 올릴 때 이미 걸렀다. 여기에 걸리는 것은 화자가 너무 잘게 갈린 녹음이다.
            if len(view.speakers(utterances)) > view.MAX_SPEAKERS:
                return self._whisper(body, run_id, f"화자가 {view.MAX_SPEAKERS}명을 넘게 나뉘어 접수 창에 담을 수 없습니다. [접수 안 함] 을 누르고 전사본을 올려 주세요.")
            heard = json.loads((self.store.recording(run_id) or {}).get("voices") or "{}")
            #: 파일 이름이 `2026-12-22 제목` 이면 날짜와 제목을 나눠 채운다. 그대로 제목에 넣으면 폴더 이름에 날짜가 두 번 붙는다.
            title, day = read_name(Path(intake["file_name"]).stem)
            modal = view.intake_modal(run_id, title, day or date.today().isoformat(), utterances, people, self.store.known_roles(), self.store.known_contacts(), heard)
            self.client.views_open(trigger_id=body["trigger_id"], view=modal)

    def on_search(self, ack, body) -> None:
        """접수 창의 검색 칸에 글자를 쳤다. 이름 칸이면 전에 등록한 이름을, 다른 칸이면 채널 참여자를 돌려준다."""
        #: https://docs.slack.dev/reference/interaction-payloads/block_suggestion-payload
        block_id, typed = body["block_id"], body.get("value") or ""
        if block_id.startswith("name:"):
            state = (body.get("view") or {}).get("state") or {}
            return ack(options=view.name_options(block_id, typed, state.get("values") or {}, self.store.known_names(), self._people()))
        ack(options=view.who_options(block_id, typed, self._people(), self.store.known_names()))

    def _people(self) -> list[dict]:
        """마지막으로 읽은 채널 참여자. 봇을 막 켜서 아직 없으면 읽는다."""
        return self.roster.people or self.roster.refresh()

    def on_decline(self, ack, body, action) -> None:
        ack()
        if self._press(body, action["value"], "decline", allowed=self._is_approver(body)):
            self.announce(action["value"])

    def on_accept(self, ack, body) -> None:
        """접수 창을 제출했다. 재료를 저장하고 초안을 만들기 시작한다."""
        run_id = body["view"]["private_metadata"]
        intake = self.store.get_intake(run_id)
        utterances, unread = parse_transcript(intake["content"])
        read, errors = view.read_intake(body["view"]["state"]["values"], view.speakers(utterances), self._people(), self.store.known_names())
        meeting, renamed = read["meeting"], read.pop("renamed")
        if not errors and self.store.same_meeting(meeting["title"], meeting["date"]):
            errors["title"] = "제목과 날짜가 같은 회의가 이미 진행 중이거나 등록됐습니다. 다른 회의라면 제목을 다르게 적어 주세요."
        if errors:
            #: 창을 닫지 않고 그 칸 아래에 오류를 띄운다. 적은 내용은 그대로 남아 있다.
            return ack(response_action="errors", errors=errors)
        ack()
        run = self.store.get_run(run_id)
        #: 초안을 만드는 쪽은 바꾼 이름만 본다. 올린 원본은 그대로 저장소와 Drive 에 남는다.
        utterances = [{**u, "speaker": renamed[u["speaker"]]} for u in utterances]
        material = {**read, "meeting": {"meeting_id": run["meeting_key"], **meeting}, "utterances": utterances, "unread_lines": unread}
        #: 누른 사람이 이 회의의 승인자가 된다 (D-006).
        changes = {"approver": body["user"]["id"], "material": json.dumps(material, ensure_ascii=False)}
        if self._press(body, run_id, "accept", allowed=self._is_approver(body), **changes):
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

    def on_take_over(self, ack, body, action) -> None:
        """승인자 목록의 다른 사람이 이 회의의 승인자가 된다 (D-035)."""
        ack()
        run_id, version = action["value"].split(":")
        user, run = body["user"]["id"], self.store.get_run(run_id)
        #: 지금 승인자는 넘겨받을 것이 없다. 목록에 있는 사람인지는 모든 버튼과 같이 _press 가 본다.
        allowed = bool(run) and run["approver"] != user
        if not self._press(body, run_id, "take_over", version, allowed=allowed, approver=user):
            return
        #: 앞사람을 부르는 예약 알림을 지우고, "알린 상태" 를 비워 메시지를 새 이름으로 다시 그리게 한다. 도중에 꺼져도 다시 켤 때 그려진다.
        intake = self.store.get_intake(run_id)
        self._cancel_reminder(intake)
        self.store.update_intake(run_id, announced=None, reminder_id=None)
        self.announce(run_id)
        self._say(intake["thread_ts"] or intake["intake_ts"], f"<@{user}> 님이 승인을 넘겨받았습니다. <@{run['approver']}> 님은 이 회의를 승인하거나 거절할 수 없습니다.")

    # ── 완료 보고 ─────────────────────────────────────

    def on_done(self, ack, body, action) -> None:
        """DM 에서 할 일의 체크를 켜거나 껐다."""
        ack()
        #: 화면의 체크는 이미 켜져 보인다. 저장하지 않았다는 것을 말해 주지 않으면 끝난 줄 안다.
        self._follow(body, _NOT_CHECKED, self.followup.check, action["action_id"].removeprefix("done:"), body["user"]["id"], bool(action.get("selected_options")))

    def on_nudge(self, ack, body, action) -> None:
        """승인자가 자기 DM 에서 [다시 알리기] 를 눌렀다."""
        ack()
        self._follow(body, _NOT_NUDGED, self.followup.nudge, action["value"], body["user"]["id"])

    def on_open_change(self, ack, body, action) -> None:
        """승인자가 자기 DM 에서 [고치기] 를 눌렀다. 고칠 할 일을 고르는 창을 연다."""
        ack()
        self._follow(body, _NOT_CHANGED, self._open_change, body, action["value"])

    def _open_change(self, body: dict, run_id: str) -> str | None:
        items = self.followup.changeable(run_id, body["user"]["id"])
        if isinstance(items, str):
            return items
        self.client.views_open(trigger_id=body["trigger_id"], view=view.pick_modal(run_id, items))

    def on_pick(self, ack, body) -> None:
        """고칠 할 일을 골랐다. 같은 창을 그 할 일의 내용으로 바꾼다."""
        key = body["view"]["state"]["values"]["item"]["v"]["selected_option"]["value"]
        #: https://docs.slack.dev/surfaces/modals — 제출에 대한 답으로 update 를 주면 창이 닫히지 않고 다음 화면이 된다.
        ack(response_action="update", view=view.change_modal(*self.followup.to_change(key)))

    def on_change(self, ack, body) -> None:
        """고친 담당자 · 기한 · 취소를 저장한다."""
        metadata = body["view"]["private_metadata"]
        now, errors = view.read_change(body["view"]["state"]["values"], self.service.review(metadata.split(":")[0])["meeting"]["date"])
        if errors:
            return ack(response_action="errors", errors=errors)
        ack()
        self._follow(body, _NOT_CHANGED, self.followup.change, metadata, body["user"]["id"], now)

    def _follow(self, body: dict, texts: dict[str, str], do, *args) -> None:
        """등록한 뒤의 누름 하나를 처리하고, 하지 못했으면 누른 사람에게 DM 으로 까닭을 말한다."""
        try:
            result = do(*args)
        except Exception:
            log.exception("누름을 처리하지 못함")
            result = "error"
        if result in texts:
            self.client.chat_postMessage(channel=body["user"]["id"], text=texts[result])

    # ── 홈 탭 ─────────────────────────────────────────

    def on_home(self, event) -> None:
        """누가 봇의 화면을 열었다. 홈 탭이면 열 때마다 새로 그린다."""
        #: https://docs.slack.dev/reference/events/app_home_opened — tab 은 home 이거나 messages 다.
        if event["tab"] == "home":
            self._draw_home(event["user"])

    def on_urge(self, ack, body, action) -> None:
        """승인자가 [알리기] 나 [모두에게 알리기] 를 눌렀다. 다시 묻지 않고 바로 보낸다."""
        ack()
        user, results = body["user"]["id"], {}
        if not self.board or user not in self.approvers:
            return self._draw_home(user)
        #: 누를 때의 저장소를 다시 읽는다. 화면을 열어 둔 사이에 끝난 일이나 다른 승인자가 알린 일은 보내지 않는다.
        waiting = self.followup.to_urge(self.board.people(), user)
        chosen = {who: keys for who, keys in waiting.items() if action["value"] in ("all", who)}
        self._quietly(self._draw_home, user, results, len(chosen))
        with self._alive(self._draw_home, user, results, len(chosen)):
            for who, keys in chosen.items():
                try:
                    results[who] = self.followup.urge(who, keys, user)
                except Exception:
                    #: 한 사람에게 못 보냈다고 나머지까지 못 받으면 안 된다.
                    log.exception("알리지 못함")
                    results[who] = "error"
        self._draw_home(user, results, len(chosen))

    def _draw_home(self, user: str, results: dict[str, str] | None = None, total: int = 0, beat: int = 0, seconds: int = 0) -> None:
        """이 사람의 홈 탭을 지금의 저장소로 그린다. results 는 방금 누른 알리기의 결과(사람 → 결과)이고, total 보다 적으면 아직 보내는 중이다."""
        if not self.board:
            blocks = view.only("연습(--dry)이나 시험으로 켠 봇이라 보여 드릴 현황이 없습니다.")
        elif user not in self.approvers:
            blocks = view.only(f"할 일 현황은 <#{self.channel}> 의 현황판에 있습니다. 내가 맡은 일은 위의 메시지 탭에서 체크합니다. 승인자가 열면 여기에 사람별 현황과 [알리기] 버튼이 보입니다.")
        else:
            people, done = self.board.people(), dict(results or {})
            moving = view.live("urging", beat, seconds, (len(done), total)) if len(done) < total else []
            said = "" if results is None or moving else _urged(done)
            blocks = view.home(people, self.followup.to_urge(people, user), self.followup.told_today(), user, f"{self.followup.now():%m-%d %H:%M}", moving, said)
        #: https://docs.slack.dev/reference/methods/views.publish — 홈 탭은 사람마다 따로라서 다른 사람에게는 보이지 않는다.
        self.client.views_publish(user_id=user, view={"type": "home", "blocks": blocks})

    # ── 알리기 ────────────────────────────────────────

    def announce(self, run_id: str) -> None:
        """저장소의 지금 상태를 Slack 에 그린다. 이미 알린 상태면 아무것도 하지 않는다."""
        run, intake = self.store.get_run(run_id), self.store.get_intake(run_id)
        if intake is None or intake["announced"] == run["status"]:
            return
        ended = run["status"] in _ENDED
        if ended:
            result, link = self._outcome(run)
            #: 파일까지 다 넣은 뒤에 "끝났습니다" 로 바꾼다. 넣는 동안에는 아직 일하는 모습으로 보인다.
            with self._alive(self._show_work, run_id):
                unfiled = self.service.file_papers(run_id, link)
                #: 알림만 확인되지 않은 회의도 등록은 끝난 것이라 올린다 (D-045). 연습이나 되돌린 회의는 올리지 않는다.
                registered = result and not result["dry"] and (run["status"] == "SUCCEEDED" or result["untold"])
                shared = self._share(run, link) if registered else None
        with self._drawing:
            #: 그리는 사이에 다른 스레드가 상태를 바꿨을 수 있어 자물쇠를 잡은 뒤에 다시 읽는다.
            run, intake = self.store.get_run(run_id), self.store.get_intake(run_id)
            moving = [] if ended else self._live(run)
            #: 움직이는 줄은 한 곳에만 둔다. 승인 메시지가 있으면 거기에, 없으면 접수 메시지에.
            self._draw_intake(run, intake, [] if run["draft_version"] else moving)
            thread = intake["thread_ts"] or intake["intake_ts"]
            if run["draft_version"]:
                self._draw_approval(run, intake, moving)
        if run["status"] == "WAITING_APPROVAL":
            self._schedule_reminder(run, thread)
        elif ended:
            self._cancel_reminder(intake)
            self._say(thread, view.closing(run, result, link, archived=bool(self.store.archive(run_id)), link_of=self._link, unfiled=unfiled, shared=shared))
            if self.recorder:
                self.recorder.drop(run_id)
        self.store.update_intake(run_id, announced=run["status"])
        #: 승인을 기다리는 회의도 현황판에 있다. 봇이 일하는 동안에는 그리지 않는다. 바뀔 것이 없는데 기다리는 시간만 1 ~ 2초 는다.
        if self.board and (ended or run["status"] == "WAITING_APPROVAL"):
            self.board.draw(run_id)

    def _draw_intake(self, run: dict, intake: dict, moving: list[dict]) -> None:
        rec = self.store.recording(run["run_id"])
        if rec and rec["state"] != "done":
            return self._draw(intake, "intake_ts", "녹음을 받았습니다. 받아쓸지 골라 주세요.", view.recording_message(run, intake["file_name"], rec, moving), intake["thread_ts"])
        blocks = view.intake_message(run, intake["file_name"], *parse_transcript(intake["content"]), recorded=bool(rec), moving=moving)
        self._draw(intake, "intake_ts", "전사본을 받았습니다. 접수할지 골라 주세요.", blocks, intake["thread_ts"])

    def _draw_approval(self, run: dict, intake: dict, moving: list[dict]) -> None:
        run_id = run["run_id"]
        draft, review = self.store.get_draft(run_id, run["draft_version"]), self.service.review(run_id)
        heard = self.store.recording(run_id) is not None
        #: "승인하면 만들 것" 은 등록이 쓰는 것과 같은 함수로 센다. 화면에 적은 수와 실제로 만드는 수가 갈라질 수 없다.
        counts = registration.count(registration.build_plan(run_id, {**review, "draft": draft}))
        self._draw_people(
            intake, "approval_ts", "회의록 초안의 승인을 기다립니다.", intake["thread_ts"] or intake["intake_ts"],
            lambda members: view.approval_message(run, draft, review, counts, members, heard=heard, moving=moving),
        )

    def _draw_people(self, intake: dict, column: str, text: str, thread: str | None, blocks: Callable[[set[str]], list[dict]]) -> None:
        """사람 이름이 든 메시지를 그린다. blocks 는 @ 로 부를 사람들을 받아 블록을 만드는 함수다."""
        #: 처음 보낼 때는 @ 를 빼고 보내고 곧바로 고친다. 보내는 메시지의 @ 는 그 사람에게 알림이 되기 때문이다 (D-041).
        if intake[column] is None:
            self._draw(intake, column, text, blocks(set()), thread)
        self._draw(intake, column, text, blocks(self._members()), thread)

    def _share(self, run: dict, link: str | None) -> str:
        """등록이 끝난 회의록을 채널에 올리고 그 글의 주소를 돌려준다. 올렸는지 확인하지 못했으면 빈 글."""
        try:
            return registration.audited(self.store.note, run["run_id"], "slack", "share", self._post_minutes, run, link)
        except Exception:
            #: 등록은 이미 끝났다. 채널에 올리지 못했다고 "등록했습니다" 까지 알리지 못하면 안 된다.
            log.exception("회의록을 채널에 올리지 못함 %s", run["run_id"])
            return ""

    def _post_minutes(self, run: dict, link: str | None) -> str:
        #: 스레드 답글을 채널에도 보내는 방법(reply_broadcast)은 쓰지 않는다. 채널에는 답글을 가리키는 표시가 간다고만 적혀 있어,
        #: 표와 목록이 채널에서도 다 보이는지 알 수 없다 (docs.slack.dev/messaging/sending-and-scheduling-messages#threading). 그래서 채널에 온전한 글을 올리고 스레드로 가는 링크를 단다.
        intake, state = self.store.get_intake(run["run_id"]), self.service.review(run["run_id"])
        thread = self._address(intake, intake["thread_ts"] or intake["intake_ts"])
        text = view.minutes_message(run, state, link, thread)[0]
        self._draw_people(intake, "minutes_ts", text, None, lambda members: view.minutes_message(run, state, link, thread, members)[1])
        return self._address(intake, intake["minutes_ts"])

    # ── 기다리는 동안 ─────────────────────────────────

    @contextmanager
    def _alive(self, draw: Callable, *args):
        """안의 일이 끝날 때까지 몇 초마다 draw(*args, 몇 번째, 몇 초째) 를 불러 화면을 움직인다.

        _drawing 을 잡은 채로 열거나 닫지 않는다. draw 도 그 자물쇠를 쓰므로 서로 기다리다 멈춘다.
        """
        ended, began = threading.Event(), time.monotonic()

        def beat() -> None:
            n = 0
            #: wait 는 그 시간만큼 쉬다가 False 를, 그 전에 일이 끝나면 곧바로 True 를 돌려준다.
            while not ended.wait(_BEAT if n < _QUICK_BEATS else _SLOW_BEAT):
                n += 1
                self._quietly(draw, *args, n, round(time.monotonic() - began))

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            ended.set()
            #: 마지막으로 그리던 것이 끝나기를 기다린다. 그러지 않으면 늦게 도착한 "하는 중" 이 끝난 화면을 덮을 수 있다.
            thread.join()

    def _show_work(self, run_id: str, beat: int, seconds: int | None) -> None:
        """이 회의의 움직이는 줄을 다시 그린다. seconds 가 None 이면 멈춘 모습으로 그린다."""
        with self._drawing:
            run, intake = self.store.get_run(run_id), self.store.get_intake(run_id)
            #: 명령줄(approval_run)로 시작한 실행에는 접수 메시지가 없다. 그사이 사람의 차례가 됐으면 그릴 것이 없다.
            if intake is None or not (moving := self._live(run, beat, seconds)):
                return
            #: 여기서 승인 메시지를 새로 보내지는 않는다. 이미 있을 때만 고친다.
            if intake["approval_ts"]:
                self._draw_approval(run, intake, moving)
            else:
                self._draw_intake(run, intake, moving)

    def _live(self, run: dict, beat: int = 0, seconds: int | None = 0) -> list[dict]:
        """지금 봇이 하는 일의 움직이는 줄. 봇이 할 일이 없으면 빈 목록."""
        run_id, status, progress = run["run_id"], run["status"], None
        if status == "RECEIVED":
            #: 접수하기 전에 봇이 하는 일은 받아쓰기뿐이다.
            status = (self.store.recording(run_id) or {}).get("state", status)
        elif status in ("EXECUTING", "COMPENSATING"):
            #: 승인 기록은 그래프가 움직이기 시작해야 그래프의 상태에 들어간다. 그 전에도 같은 수를 세게 저장소의 승인자를 넣는다.
            state = {**self.service.review(run_id), "draft": self.store.get_draft(run_id, run["draft_version"]), "approval": {"approver": run["approver"]}}
            progress = registration.progress(run_id, state, self.store.ledger(run_id), undoing=status == "COMPENSATING")
        return view.live(status, beat, seconds, progress)

    def _quietly(self, show, *args) -> None:
        """화면을 그리다 난 오류로 일을 멈추지 않는다."""
        #: 진행 표시는 덤이다. Slack 이 잠깐 안 된다고 승인된 등록이 서면 안 된다. 못 그린 것은 다음에 그릴 때 따라잡는다.
        try:
            show(*args)
        except Exception:
            log.exception("화면이나 사본을 고치지 못함")

    def _outcome(self, run: dict) -> tuple[dict | None, str | None]:
        """(등록한 결과, 회의록 주소). 승인하지 않은 실행이면 둘 다 None."""
        if run["decision"] != "approve":
            return None, None
        result = registration.outcome(run["run_id"], self.service.review(run["run_id"]), self.store.ledger(run["run_id"]))
        return result, self._link(result["minutes_id"])

    def _link(self, page_id: str | None) -> str | None:
        """Notion 줄의 주소. 연습에는 주소가 없다. 주소를 못 읽어도 결과는 알린다."""
        try:
            return self.link(page_id) if self.link and page_id else None
        except Refused:
            log.exception("Notion 주소를 읽지 못함 %s", page_id)
            return None

    def _draw(self, intake: dict, column: str, text: str, blocks: list[dict], thread: str | None) -> None:
        """메시지가 없으면 보내고, 있으면 고친다. thread 가 None 이면 채널에 바로 보낸다."""
        if intake[column] is None:
            sent = self.client.chat_postMessage(channel=intake["channel"], thread_ts=thread, text=text, blocks=blocks)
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
        #: 몇 초마다 다시 그리는 화면이 쓰므로 매번 Slack 에 묻지 않고 접수할 때 읽은 명단을 쓴다.
        try:
            return {p["id"] for p in self._people()}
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
        #: 이 회의의 승인자라도 목록에서 빠졌으면 받지 않는다 (D-035). 빼는 것은 .env 를 고치고 봇을 다시 켤 때 적용된다.
        if user not in self.approvers:
            changes["allowed"] = False
        try:
            result = self.store.press(run_id, user, action, version, **changes)
        except KeyError:
            result = "unknown"
        if result == "applied":
            return True
        if result == "denied" and self.store.get_run(run_id)["approver"] == user:
            result = "mine" if user in self.approvers else "unlisted"
        self._whisper(body, run_id, _REFUSED[result])
        return False

    def _advance(self, run_id: str) -> None:
        """지금 상태를 먼저 보이고, 그래프를 이어 돌리고, 결과를 알린다."""
        #: 초안은 몇 초에서 몇 분, 등록은 수십 초가 걸린다. 버튼을 먼저 치워야 눌렀는데 아무 일도 없는 것처럼 보이지 않는다.
        self._quietly(self.announce, run_id)
        try:
            with self._alive(self._show_work, run_id):
                self.service.proceed(run_id)
        except Exception:
            log.exception("실행 %s 이 멈춤", run_id)
            #: 움직이던 줄을 멈춘 모습으로 바꾼다. 그대로 두면 아직 일하는 줄 안다.
            self._quietly(self._show_work, run_id, 0, None)
            if intake := self.store.get_intake(run_id):
                self._say(intake["thread_ts"] or intake["intake_ts"], "처리가 중간에 멈췄습니다. 봇을 다시 켜면 멈춘 곳부터 이어 갑니다.")
            return
        self.announce(run_id)

    def _say(self, thread: str | None, text: str) -> None:
        self.client.chat_postMessage(channel=self.channel, thread_ts=thread, text=text)

    def _already(self, key: str) -> str:
        """같은 파일이 이미 있을 때의 답. 그 회의의 접수 메시지로 가는 링크를 붙인다."""
        text = "같은 내용의 파일이 이미 접수됐거나 등록됐습니다. 새로 시작하지 않았습니다."
        run = self.store.open_run(key)
        if run and run["status"] == "MANUAL_REQUIRED":
            text = "이 회의는 등록을 끝내지 못한 채 남아 있어 사람이 정리해야 합니다. 새로 시작하지 않았습니다."
        intake = run and self.store.get_intake(run["run_id"])
        if not intake or not intake["intake_ts"]:
            return text
        return f"{text}\n<{self._address(intake, intake['intake_ts'])}|그 회의 보기>"

    def _address(self, intake: dict, ts: str) -> str:
        """메시지 하나의 주소."""
        return self.client.chat_getPermalink(channel=intake["channel"], message_ts=ts)["permalink"]

    def _thread_of(self, file: dict) -> str | None:
        """파일을 올린 메시지의 자리. 찾지 못하면 None 이고, 그때는 채널에 바로 답한다."""
        for by_channel in file.get("shares", {}).values():
            if shares := by_channel.get(self.channel):
                last = max(shares, key=lambda s: float(s["ts"]))
                return last.get("thread_ts") or last["ts"]
        return None


_SLACK_KEYS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_CHANNEL_ID", "SLACK_APPROVERS")
_REGISTER_KEYS = ("NOTION_TOKEN", "NOTION_MINUTES_ID", "NOTION_TASKS_ID", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN")


def real_tools(store: Store) -> tuple[dict[str, Tool], DriveArchive]:
    """실제로 쓰는 등록 도구 셋과 원본 보관소. 쓸 곳은 모두 .env 와 저장소에서만 온다. 전사본이나 LLM 이 정할 수 없다."""
    notion = NotionTool(config.NOTION_TOKEN, config.NOTION_MINUTES_ID, config.NOTION_TASKS_ID)
    google = GoogleAuth(config.GOOGLE_CLIENT_ID, config.GOOGLE_CLIENT_SECRET, config.GOOGLE_REFRESH_TOKEN)
    return {
        "notion": notion,
        "calendar": CalendarTool(google, store, notion.page_url),
        "slack": SlackNotice(notice_client(config.SLACK_BOT_TOKEN), notion.page_url),
    }, DriveArchive(google)


def open_recorder(store: Store) -> tuple[Recorder | None, str]:
    """(녹음을 받아쓰는 것, 켤 때 터미널에 보일 말). 준비가 안 됐으면 None 이고 봇은 전사본만 받는다."""
    try:
        stt = open_transcriber()
    except Refused as e:
        return None, f"녹음은 받지 않습니다. {e} (docs/ACCOUNTS.md 6절)"
    #: 연습과 실제가 같은 녹음을 받아도 한쪽이 끝나며 다른 쪽의 사본을 지우지 않게 폴더를 나눈다 (dry · runs).
    return Recorder(store, stt, store.path.parent / "recordings" / store.path.stem), f"녹음도 받습니다. 받아쓰기는 실제 {stt.name} 를 부르고 사용량이 듭니다. 가상 회의의 녹음만 올려 주세요."


def door_client(token: str) -> WebClient:
    """화면을 그리는 연결. 잠깐의 오류는 두 번까지 다시 보낸다."""
    #: 답을 놓친 메시지를 다시 보내면 같은 접수 · 승인 메시지가 둘일 수 있다. 둘 다 같은 실행을 가리키고 승인은 한 번만 되므로 못 보내는 것보다 낫다.
    #: 담당자에게 가는 알림은 다르다. 그쪽은 다시 보내지 않는 연결(slack_notice.notice_client)을 따로 쓴다 (D-045).
    return WebClient(token=token, retry_handlers=[
        RateLimitErrorRetryHandler(max_retry_count=2), ConnectionErrorRetryHandler(max_retry_count=2), ServerErrorRetryHandler(max_retry_count=2),
    ])


def require_env(dry: bool = False) -> None:
    """켜는 데 필요한 .env 의 값이 모두 있는가. 없으면 이름을 말하고 끝낸다."""
    #: .env.example 의 `가짜` 가 그대로 남아 있는 것도 채우지 않은 것으로 본다. 진짜 값에는 한글이 없다.
    values = {n: getattr(config, n) for n in _SLACK_KEYS + (() if dry else _REGISTER_KEYS)}
    missing = [n for n, value in values.items() if not value or not str(value).isascii()]
    if not os.getenv("OPENAI_API_KEY"):
        missing.append("OPENAI_API_KEY")
    if missing:
        raise SystemExit(f"members/youngmin/.env 에 채울 것: {', '.join(missing)} (만드는 법: members/youngmin/docs/ 의 SLACK.md 와 ACCOUNTS.md. 등록 없이 켜려면 --dry)")
    require_price(config.OPENAI_MODEL)


def check_tools(tools: dict) -> None:
    """도구마다 쓸 준비가 됐는지 읽기만 해서 본다. 안 됐으면 까닭을 말하고 끝낸다."""
    #: 승인까지 다 받은 뒤에야 "구글 로그인이 끝났다" 를 알게 되지 않게 하려는 것이다.
    for name, tool in tools.items():
        try:
            tool.check()
        except (Refused, Unclear) as e:
            raise SystemExit(f"{name} 을 쓸 수 없습니다: {e} (docs/ACCOUNTS.md)")


def alone():
    """이 컴퓨터에서 봇을 하나만 켠다. 이미 켜져 있으면 까닭을 말하고 끝낸다. 돌려준 것을 쥐고 있는 동안 자리가 잠긴다."""
    #: 둘이 켜지면 Slack 이 이벤트를 나눠 보내, 시험으로 올린 파일이 실제 봇으로 갈 수 있다.
    #: 잠금은 프로그램이 어떻게 끝나든 운영체제가 푼다. 그래서 갑자기 꺼져도 다음에 못 켜는 일이 없다.
    #: https://docs.python.org/3/library/fcntl.html#fcntl.flock
    path = config.DB_PATH.parent / "bot.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("봇이 이미 켜져 있습니다. 항상 켜 둔 봇이면 bash members/youngmin/scripts/bot.sh off 로, 터미널에서 켠 봇이면 그 창에서 Ctrl+C 로 먼저 끄세요.")
    return lock


def listen(door: SlackDoor) -> SocketModeHandler:
    """Slack 이 보내는 것을 이 문으로 잇는다. 아직 듣기 시작하지는 않는다."""
    app = App(client=door.client)
    door.register(app)
    return SocketModeHandler(app, config.SLACK_APP_TOKEN)


def keep(*jobs) -> None:
    """켠 직후부터 10분마다 jobs 를 차례로 부른다. 봇이 켜져 있는 동안 끝나지 않는다."""
    #: 다음 할 때까지 한 번에 자지 않는다. 맥이 잠들면 그동안 시간이 흐르지 않아 늦게 깬다. 할 때가 됐는지는 job 이 스스로 본다.
    while True:
        for job in jobs:
            try:
                job()
            except Exception:
                log.exception("때마다 하는 일이 실패함")
        time.sleep(_EVERY_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Slack 봇 켜기")
    parser.add_argument("--dry", action="store_true", help="연습. 승인해도 Notion · Calendar · 알림에 쓰지 않는다")
    dry = parser.parse_args().dry
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    #: httpx 는 요청마다 주소를 한 줄씩 적는다. 할 일이 많으면 볼 것이 묻혀서 줄인다.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    require_env(dry)
    lock = alone()

    path = config.DRY_DB_PATH if dry else config.DB_PATH
    tools, drive = (dry_tools(), None) if dry else real_tools(Store(path))
    check_tools(tools if dry else {**tools, "drive": drive})

    service = ApprovalService(tools, path, archive=drive.save if drive else None)
    #: 연습은 채널에 현황판을 만들지 않는다. 연습으로 "등록한" 회의가 실제 할 일처럼 보이면 안 된다.
    board = None if dry else Board(service, config.SLACK_CHANNEL_ID, config.SLACK_CANVAS_ID)
    recorder, about = open_recorder(service.store)
    door = SlackDoor(service, door_client(config.SLACK_BOT_TOKEN), config.SLACK_CHANNEL_ID, config.SLACK_APPROVERS, link=None if dry else tools["notion"].page_url, board=board, recorder=recorder)
    handler = listen(door)

    #: 꺼지면서 멈춘 회의를 마저 한다. 버튼을 눌렀을 때와 같은 길이라 화면도 함께 움직인다.
    for run_id in service.store.unfinished():
        door._advance(run_id)
    if recorder:
        recorder.resume()
    for run_id in service.store.unannounced():
        door.announce(run_id)
    #: 지난번에 Notion 에 옮기지 못한 체크를 마저 옮긴다.
    door._quietly(door.followup.catch_up)
    if board:
        threading.Thread(target=keep, args=(board.refresh, door.followup.renew), daemon=True).start()
    print("연습으로 켰습니다. 승인해도 밖에 쓰지 않습니다." if dry else "켰습니다. 승인하면 Notion · Calendar · Slack 에 실제로 씁니다.")
    print(about)
    handler.start()


if __name__ == "__main__":
    main()
