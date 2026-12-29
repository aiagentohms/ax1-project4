"""Slack 알림 도구: 담당자에게는 맡은 일을, 승인자에게는 직접 전할 사람의 목록을 DM 으로 보낸다."""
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
            raise Refused(f"Slack 이 받지 않음: {error}", error) from e
        except (OSError, HTTPException) as e:
            raise Unclear(f"답을 받지 못함 ({type(e).__name__})") from e
