"""Slack 알림 도구: 담당자에게는 맡은 일을, 승인자에게는 직접 전할 사람의 목록을 DM 으로 보낸다. 다시 알리는 DM 과 현황판 캔버스도 여기서 쓴다."""
from __future__ import annotations

from http.client import HTTPException
from typing import Callable

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

from . import slack_view as view
from .registration import Refused, Step, Unclear, minutes_key

_MAYBE_SENT = {"internal_error", "fatal_error", "service_unavailable"}


def notice_client(token: str) -> WebClient:
    """알림만 보내는 연결."""
    return WebClient(token=token, retry_handlers=[RateLimitErrorRetryHandler(max_retry_count=2)])


class SlackNotice:
    def __init__(self, client: WebClient, link: Callable[[str], str]):
        self.client, self.link = client, link

    def check(self) -> None:
        self._call(self.client.auth_test)

    def find(self, step: Step) -> str | None:
        raise Unclear("보낸 알림은 찾아볼 수 없음")

    def create(self, step: Step, ids: dict[str, str]) -> str:
        sent = self._call(self.client.chat_postMessage, channel=step.data["to"], unfurl_links=False, **self._drawn(step, ids, {}))
        return f"{sent['channel']}/{sent['ts']}"

    def redraw(self, step: Step, external_id: str, ids: dict[str, str], checks: dict[str, dict]) -> None:
        """보낸 DM 을 지금의 체크 상태로 다시 그린다. 새 알림은 가지 않는다."""
        #: https://docs.slack.dev/reference/methods/chat.update — DM 은 사람의 ID(U…)가 아니라 보낼 때 받은 대화 ID(D…)로 고친다.
        channel, ts = external_id.split("/")
        self._call(self.client.chat_update, channel=channel, ts=ts, **self._drawn(step, ids, checks))

    #: ── 다시 알리기 (followup 이 부른다) ──

    def remind(self, to: str, data: dict, checks: dict[str, dict]) -> str:
        """열린 일을 새 DM 으로 다시 알리고 그 자리를 돌려준다."""
        sent = self._call(self.client.chat_postMessage, channel=to, unfurl_links=False, **self._reminder(data, checks))
        return f"{sent['channel']}/{sent['ts']}"

    def redraw_reminder(self, place: str, data: dict, checks: dict[str, dict]) -> None:
        """다시 알린 DM 을 지금의 체크 상태로 다시 그린다."""
        channel, ts = place.split("/")
        self._call(self.client.chat_update, channel=channel, ts=ts, **self._reminder(data, checks))

    def _reminder(self, data: dict, checks: dict[str, dict]) -> dict:
        text, blocks = view.reminder_message(data, [self.link(g["minutes_id"]) for g in data["meetings"]], checks)
        return {"text": text, "blocks": blocks}

    #: ── 현황판 캔버스 (board 가 부른다) ──

    def create_canvas(self, channel: str, title: str, text: str) -> str:
        """채널 탭에 붙는 캔버스를 만들고 ID 를 돌려준다."""
        #: https://docs.slack.dev/reference/methods/canvases.create — 무료 워크스페이스에서는 channel_id 를 꼭 주어야 하고 채널마다 하나만 된다.
        content = {"type": "markdown", "markdown": text}
        return self._call(self.client.canvases_create, title=title, channel_id=channel, document_content=content)["canvas_id"]

    def edit_canvas(self, canvas_id: str, text: str) -> None:
        """캔버스의 내용을 통째로 바꾼다."""
        #: https://docs.slack.dev/reference/methods/canvases.edit — section_id 를 주지 않은 replace 는 캔버스 전체를 바꾼다.
        change = {"operation": "replace", "document_content": {"type": "markdown", "markdown": text}}
        self._call(self.client.canvases_edit, canvas_id=canvas_id, changes=[change])

    def lock_canvas(self, canvas_id: str, channel: str) -> None:
        """채널 사람들에게 읽기만 준다."""
        #: https://docs.slack.dev/reference/methods/canvases.access.set — 유료에서만 된다고 적혀 있다. 되지 않아도 다음 갱신이 전체를 다시 쓴다.
        self._call(self.client.canvases_access_set, canvas_id=canvas_id, access_level="read", channel_ids=[channel])

    def _drawn(self, step: Step, ids: dict[str, str], checks: dict[str, dict]) -> dict:
        draw = view.notice_message if step.kind == "notice" else view.handover_message
        text, blocks = draw(step.data, self.link(ids[minutes_key(step)]), checks)
        return {"text": text, "blocks": blocks}

    @staticmethod
    def _call(method: Callable, **args):
        try:
            return method(**args)
        except SlackApiError as e:
            error = e.response.get("error", "")
            if error in _MAYBE_SENT or not error.isidentifier() or e.response.status_code >= 500:
                #: 오류 이름이 아닌 글이 왔으면(장애 때의 HTML 등) 감사 기록에는 응답 코드만 남긴다.
                raise Unclear(f"Slack 오류 {error}", error if error.isidentifier() else e.response.status_code) from e
            #: 캔버스는 몇째 줄이 왜 틀렸는지를 detail 로 따로 알려 준다. 쓰려던 글은 들어 있지 않다 (https://docs.slack.dev/reference/methods/canvases.edit).
            raise Refused(f"Slack 이 받지 않음: {error} {e.response.get('detail') or ''}".rstrip(), error) from e
        except (OSError, HTTPException) as e:
            raise Unclear(f"답을 받지 못함 ({type(e).__name__})") from e
