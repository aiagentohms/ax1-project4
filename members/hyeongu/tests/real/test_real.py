"""T1, T2, T4~T8을 실제 Notion, Calendar, Slack으로 확인한다. `--real`을 붙일 때만 돈다.

- 실제: Notion과 Calendar에 쓰고 다시 조회하기, Slack 메시지. `.env`의 테스트 계정을 쓴다.
- 가짜: LLM(저장해 둔 결과), 올린 대본 내려받기, 승인자가 아닌 사용자 ID. DB는 시험용이다.
- 버튼을 누르는 대신, 진짜 서명 비밀로 서명한 요청을 서버 코드에 보낸다.

만든 페이지, 일정, 메시지는 시험이 끝날 때마다 지우고, 지워졌는지 다시 조회한다.
"""

from collections import Counter
from collections.abc import Callable, Generator
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from support import (
    EVENTS,
    EXTRACTION,
    NOTHING,
    REGISTERED,
    SCRIPT,
    FakeLLM,
    SlackUser,
    logs,
    new_view_id,
    runs_of,
    status_of,
    statuses,
)

from hyeongu.core import http
from hyeongu.core.config import settings
from hyeongu.core.db import open_pool
from hyeongu.core.external_items import get_item, list_items
from hyeongu.integrations import calendar, notion, slack
from hyeongu.server import app
from hyeongu.workflow.compensate import compensate

pytestmark = pytest.mark.real

NOTION_WRITE, CALENDAR_WRITE = "/v1/pages", "/events"  # 새로 만드는 요청의 주소 끝

type Send = Callable[[], httpx.Response]


class RealUser(SlackUser):
    """만든 실행을 기억했다가 지운다."""

    def __init__(self, web: TestClient, user_id: str) -> None:
        super().__init__(web, user_id)
        self.runs: set[UUID] = set()

    def submit_meeting(self, view_id: str | None = None) -> UUID:
        run_id = super().submit_meeting(view_id)
        self.runs.add(run_id)

        return run_id


@pytest.fixture
def boss(monkeypatch: pytest.MonkeyPatch, llm: FakeLLM) -> Generator[RealUser]:
    if not settings.slack_user_id:
        pytest.fail("SLACK_USER_ID가 필요합니다. .env를 확인하세요.")

    monkeypatch.setattr(slack, "download_file", lambda *_: ("회의.txt", SCRIPT.encode()))

    with TestClient(app) as web:
        user = RealUser(web, settings.slack_user_id)
        try:
            yield user
        finally:
            for run_id in user.runs:
                clean_up(run_id)

    for run_id in user.runs:
        assert found(run_id) == NOTHING, f"지우지 못한 것이 있습니다: {run_id}"


@pytest.fixture
def inject(monkeypatch: pytest.MonkeyPatch) -> Generator[dict[tuple[str, int], Any]]:
    """(주소 끝, 몇 번째 만들기 요청) → 그 요청을 대신할 함수. 원래 요청을 보내는 함수를 받는다."""
    rules: dict[tuple[str, int], Callable[[Send], httpx.Response]] = {}
    seen: Counter[str] = Counter()
    real = http.client.request

    def request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        def send() -> httpx.Response:
            return real(method, url, **kwargs)

        for end in (NOTION_WRITE, CALENDAR_WRITE):
            if method == "POST" and str(url).endswith(end):
                seen[end] += 1
                if rule := rules.get((end, seen[end])):
                    return rule(send)

        return send()

    with monkeypatch.context() as patch:
        patch.setattr(http.client, "request", request)
        yield rules


def response_lost(send: Send) -> httpx.Response:
    send()
    raise httpx.ReadTimeout("[주입] 처리됐지만 응답을 잃음")


def not_delivered(_: Send) -> httpx.Response:
    raise httpx.ReadTimeout("[주입] 요청이 가지 않음")


def refused(_: Send) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": "[주입] 거절"}})


def found(run_id: UUID) -> dict[str, int]:
    """실제 서비스를 다시 조회해 센 개수. Notion은 run_id 칸으로, Calendar는 일정 ID로 찾는다."""
    config = notion.require_settings()
    same_run = {"filter": {"property": "run_id", "rich_text": {"equals": str(run_id)}}}

    with open_pool() as pool:

        def pages(db_id: str) -> int:
            path = f"/data_sources/{notion.data_source_id(pool, run_id, db_id)}/query"
            answer = notion.notion(pool, run_id, "POST", path, write=False, json=same_run)
            return len(answer["results"])

        events = [
            calendar.find_event(pool, run_id, calendar.event_id(run_id, number))
            for number in range(1, len(EXTRACTION.action_items) + 1)
        ]

        return {
            "meetings": pages(config.meeting_db_id),
            "tasks": pages(config.task_db_id),
            "events": sum(e is not None and e["status"] != "cancelled" for e in events),
        }


def writes(run_id: UUID) -> int:
    """Notion과 Calendar에 보낸 쓰기 요청의 수."""
    calls = [log["detail"] for log in logs(run_id, "external_call")]

    return sum(call["write"] and "/api/" not in call["request"] for call in calls)


def edit_first_task(run_id: UUID, status: str) -> None:
    """사람이 Notion에서 1번 업무의 상태를 바꾼 것처럼 고친다."""
    properties = {"상태": {"select": {"name": status}}}

    with open_pool() as pool:
        item = get_item(pool, notion.SERVICE, f"{run_id}:1")
        assert item
        path = f"/pages/{item.external_id}"
        notion.notion(pool, run_id, "PATCH", path, write=True, json={"properties": properties})


def clean_up(run_id: UUID) -> None:
    assert settings.slack_bot_token
    headers = {"Authorization": f"Bearer {settings.slack_bot_token.get_secret_value()}"}

    with open_pool() as pool:
        compensate(pool, run_id, unknown=True)

        for item in list_items(pool, run_id):
            if item.service == slack.SERVICE and item.external_id:
                body = {"channel": item.payload["channel"], "ts": item.external_id}
                url = f"{slack.API}/chat.delete"
                answer = httpx.post(url, headers=headers, json=body, timeout=10).json()
                assert answer["ok"], answer  # Slack은 실패해도 HTTP 200을 보낸다


def test_t1_t4_t5_approve_once(boss: RealUser) -> None:
    """승인하면 한 번만 등록한다. 같은 제출, 같은 승인, 다른 사람의 승인은 아무것도 바꾸지 않는다."""
    view_id = new_view_id()
    run_id = boss.submit_meeting(view_id)
    boss.submit_meeting(view_id)  # T4
    boss.press(run_id, "approve", user_id="U0OTHER")  # T5

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert found(run_id) == NOTHING

    boss.press(run_id, "approve")  # T1

    assert status_of(run_id) == "SUCCEEDED"
    assert found(run_id) == REGISTERED

    count = writes(run_id)
    boss.press(run_id, "approve")  # T5
    boss.submit_meeting(view_id)  # T4

    assert len(runs_of(view_id)) == 1
    assert writes(run_id) == count
    assert found(run_id) == REGISTERED
    assert len(logs(run_id, "approval_refused")) == 2


def test_t2_reject(boss: RealUser) -> None:
    run_id = boss.submit_meeting()
    boss.press(run_id, "reject")

    assert status_of(run_id) == "REJECTED"
    assert writes(run_id) == 0
    assert found(run_id) == NOTHING


def test_t6_write_timeouts(boss: RealUser, inject: dict[tuple[str, int], Any]) -> None:
    run_id = boss.submit_meeting()
    inject[NOTION_WRITE, 2] = response_lost
    inject[CALENDAR_WRITE, 1] = response_lost
    inject[CALENDAR_WRITE, 2] = not_delivered
    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert found(run_id) == REGISTERED  # 중복도 누락도 없다
    assert writes(run_id) == sum(REGISTERED.values()) + 1  # 가지 않은 요청만 다시 보냈다


def test_t7_undo_everything(boss: RealUser, inject: dict[tuple[str, int], Any]) -> None:
    run_id = boss.submit_meeting()
    inject[CALENDAR_WRITE, EVENTS] = refused
    boss.press(run_id, "approve")

    assert statuses(run_id)[-3:] == ["EXECUTING", "COMPENSATING", "COMPENSATED"]
    assert found(run_id) == NOTHING


def test_t8_keep_edited_page(boss: RealUser, inject: dict[tuple[str, int], Any]) -> None:
    run_id = boss.submit_meeting()

    def edit_then_refuse(send: Send) -> httpx.Response:
        edit_first_task(run_id, "진행 중")
        return refused(send)

    inject[CALENDAR_WRITE, EVENTS] = edit_then_refuse
    boss.press(run_id, "approve")

    try:
        assert status_of(run_id) == "MANUAL_REQUIRED"
        assert found(run_id) == {"meetings": 0, "tasks": 1, "events": 0}
    finally:
        edit_first_task(run_id, "시작 전")  # 고친 값을 되돌려야 정리할 때 지울 수 있다
