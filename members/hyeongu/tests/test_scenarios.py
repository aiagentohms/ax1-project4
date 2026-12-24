"""T1~T8. LLM과 외부 서비스는 가짜이고 PostgreSQL은 진짜다.

`pytest -k t6`처럼 하나만 돌릴 수 있다. 실제 서비스로 하는 시험은 real/에 있다.
"""

import json
import socket

import httpx
import pytest
from fakes import FakeServices, Killed
from support import (
    CONFIRMED,
    EVENTS,
    NOTHING,
    REGISTERED,
    SCRIPT,
    TASKS,
    FakeLLM,
    SlackUser,
    at_once,
    button,
    find_run,
    logs,
    message_ts,
    new_view_id,
    runs_of,
    status_of,
    statuses,
    submit_directly,
)

from hyeongu.extraction.llm import ExtractionError
from hyeongu.workflow import intake, runner

TIMEOUT = httpx.ReadTimeout("[주입] 응답 없음")


def refused(status: int = 400) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": "[주입]"}, "message": "[주입]"})


def message(services: FakeServices, run_id, name: str = "approval") -> str:
    """승인 메시지(approval)나 접수 DM(receipt)의 지금 내용."""
    blocks = services.messages[message_ts(run_id, name)]

    return json.dumps(blocks, ensure_ascii=False)


def test_network_is_blocked() -> None:
    """가짜를 빠뜨려도 실제 서비스로 요청이 나가지 않는다."""
    with pytest.raises(AssertionError, match="외부"):
        socket.create_connection(("api.notion.com", 443), timeout=1)


# --- T1. 승인 ---


def test_t1_approve_registers_everything(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert services.writes() == []  # 승인 전에는 쓰지 않는다

    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert services.live() == REGISTERED
    assert "등록 완료" in message(services, run_id)

    # 순서와 값까지 추출한 업무와 같다
    titles = [page["properties"]["제목"]["title"] for page in services.task_pages()]
    assert ["".join(p["plain_text"] for p in t) for t in titles] == [i.task for i in CONFIRMED]
    days = [event["start"]["date"] for event in services.events.values()]
    assert days == [item.due.isoformat() for item in CONFIRMED if item.due]


# --- T2. 거절 ---


def test_t2_reject_writes_nothing(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    boss.press(run_id, "reject")

    assert status_of(run_id) == "REJECTED"
    assert services.writes() == []
    assert "거절함" in message(services, run_id)


# --- T3. 잘못된 입력, 잘못된 LLM 출력 ---


def test_t3_unknown_speaker(boss: SlackUser, services: FakeServices, llm: FakeLLM) -> None:
    services.file = f"{SCRIPT}\n박민수: 참석자 명단에 없는 사람입니다.".encode()
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "FAILED"
    assert llm.calls == 0
    assert services.writes() == []
    assert "박민수" in message(services, run_id, "receipt")  # 무엇이 틀렸는지 알려 준다


def test_t3_evidence_not_in_script(boss: SlackUser, services: FakeServices, llm: FakeLLM) -> None:
    item = llm.extraction.action_items[0].model_copy(update={"evidence": "대본에 없는 문장"})
    llm.extraction = llm.extraction.model_copy(update={"action_items": [item]})
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "FAILED"
    assert llm.calls == 3
    assert services.writes() == []


def test_t3_llm_keeps_failing(boss: SlackUser, services: FakeServices, llm: FakeLLM) -> None:
    call = llm(None, 0)[1]  # type: ignore[arg-type]
    llm.calls = 0
    llm.error = ExtractionError("[주입] LLM timeout", retryable=True, call=call)
    run_id = boss.submit_meeting()

    assert status_of(run_id) == "FAILED"
    assert llm.calls == 3
    assert services.writes() == []


# --- T4. 같은 이벤트를 다시 받음 ---


def test_t4_same_submission_again(boss: SlackUser, services: FakeServices) -> None:
    view_id = new_view_id()
    run_id = boss.submit_meeting(view_id)
    sent = len(services.messages)
    boss.submit_meeting(view_id)

    assert len(runs_of(view_id)) == 1
    assert len(services.messages) == sent

    boss.press(run_id, "approve")
    calls = len(services.calls)
    boss.submit_meeting(view_id)

    assert len(runs_of(view_id)) == 1
    assert len(services.calls) == calls
    assert services.live() == REGISTERED
    assert len(logs(run_id, "duplicate_event")) == 2


def test_t4_same_submission_at_once(boss: SlackUser, services: FakeServices, llm: FakeLLM) -> None:
    view_id = new_view_id()
    at_once(5, lambda: submit_directly(view_id, boss.user_id))

    assert status_of(find_run(view_id)) == "WAITING_APPROVAL"
    assert llm.calls == 1
    assert services.count("slack.chat.postMessage") == 2  # 접수 DM과 승인 메시지


def test_t4_crash_right_after_reply(
    boss: SlackUser, services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slack에 응답한 직후 꺼져도 실행이 남아 있어 이어서 할 수 있다."""
    with monkeypatch.context() as patch:
        patch.setattr(intake, "process_meeting", lambda *_: None)
        run_id = boss.submit_meeting()

    assert status_of(run_id) == "RECEIVED"
    assert len(logs(run_id, "received")) == 1
    assert runner.continue_run(run_id, "tester") == (True, "WAITING_APPROVAL")

    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert services.live() == REGISTERED


# --- T5. 같은 승인을 다시 보냄, 권한 없는 승인 ---


def test_t5_not_the_approver(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    boss.press(run_id, "approve", user_id="U0OTHER")

    assert status_of(run_id) == "WAITING_APPROVAL"
    assert services.writes() == []
    assert [log["error"] for log in logs(run_id, "approval_refused")] == ["승인자가 아닙니다."]


def test_t5_forged_signature(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    response = boss.send(button(run_id, "approve", boss.user_id), secret="wrong")

    assert response.status_code == 401
    assert status_of(run_id) == "WAITING_APPROVAL"
    assert services.writes() == []


@pytest.mark.parametrize(
    ("first", "status", "live"),
    [("approve", "SUCCEEDED", REGISTERED), ("reject", "REJECTED", NOTHING)],
)
def test_t5_approve_after_done(
    boss: SlackUser, services: FakeServices, first: str, status: str, live: dict[str, int]
) -> None:
    run_id = boss.submit_meeting()
    boss.press(run_id, first)
    writes = services.writes()
    boss.press(run_id, "approve")

    assert status_of(run_id) == status
    assert services.writes() == writes
    assert services.live() == live
    assert len(logs(run_id, "approval_refused")) == 1


def test_t5_same_approval_at_once(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    at_once(5, lambda: runner.resume(run_id, "approve", boss.user_id))

    assert status_of(run_id) == "SUCCEEDED"
    assert services.live() == REGISTERED
    assert services.count("notion.create") == TASKS + 1
    assert len(logs(run_id, "approval_refused")) == 4


# --- T6. 쓰기 timeout ---


@pytest.mark.parametrize("kind", ["notion.create", "calendar.create"])
def test_t6_response_lost(boss: SlackUser, services: FakeServices, kind: str) -> None:
    """처리됐는데 응답만 잃었다. 다시 보내지 않고 조회로 확인한다."""
    run_id = boss.submit_meeting()
    services.fail(kind, TIMEOUT, nth=2, processed=True)
    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert services.live() == REGISTERED
    assert services.count(kind) == {"notion.create": TASKS + 1, "calendar.create": EVENTS}[kind]


def test_t6_event_not_delivered(boss: SlackUser, services: FakeServices) -> None:
    """요청이 가지 않았다. 없는 것을 확인하고 같은 ID로 한 번 더 보낸다."""
    run_id = boss.submit_meeting()
    services.fail("calendar.create", TIMEOUT, nth=2)
    boss.press(run_id, "approve")

    assert status_of(run_id) == "SUCCEEDED"
    assert services.live() == REGISTERED
    assert services.count("calendar.create") == EVENTS + 1


def test_t6_page_not_found_is_left_to_people(boss: SlackUser, services: FakeServices) -> None:
    """Notion은 ID를 우리가 정할 수 없다. 조회해도 없으면 다시 보내지 않고 사람에게 넘긴다."""
    run_id = boss.submit_meeting()
    services.fail("notion.create", TIMEOUT, nth=3)
    boss.press(run_id, "approve")

    assert status_of(run_id) == "MANUAL_REQUIRED"
    assert services.count("notion.create") == 3
    assert services.live() == NOTHING
    assert "만들어졌는지 확인하지 못했습니다" in message(services, run_id)


def test_t6_crash_after_write(boss: SlackUser, services: FakeServices) -> None:
    """페이지를 만든 직후 꺼졌다. 이어서 하면 만든 것을 찾아 쓰고, 다시 만들지 않는다."""
    run_id = boss.submit_meeting()
    services.fail("notion.create", Killed(), nth=3, processed=True)

    with pytest.raises(Killed):
        runner.resume(run_id, "approve", boss.user_id)

    assert status_of(run_id) == "EXECUTING"
    assert runner.continue_run(run_id, "tester") == (True, "SUCCEEDED")
    assert services.live() == REGISTERED
    assert services.count("notion.create") == TASKS + 1


# --- T7. 일부 성공 후 실패, 되돌리기 성공 ---


def test_t7_last_event_fails(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    services.fail("calendar.create", refused(), nth=EVENTS)
    boss.press(run_id, "approve")

    assert statuses(run_id)[-3:] == ["EXECUTING", "COMPENSATING", "COMPENSATED"]
    assert len(services.pages) == TASKS + 1  # 실제로 만들었다가
    assert len(services.events) == EVENTS - 1
    assert services.live() == NOTHING  # 모두 지웠다

    undone = [call for call in services.calls if call in ("calendar.delete", "notion.trash")]
    assert undone == ["calendar.delete"] * (EVENTS - 1) + ["notion.trash"] * (TASKS + 1)
    assert "모두 지웠습니다" in message(services, run_id)


def test_t7_crash_while_undoing(boss: SlackUser, services: FakeServices) -> None:
    run_id = boss.submit_meeting()
    services.fail("calendar.create", refused(), nth=EVENTS)
    services.fail("notion.trash", Killed(), nth=2, processed=True)

    with pytest.raises(Killed):
        runner.resume(run_id, "approve", boss.user_id)

    assert status_of(run_id) == "COMPENSATING"
    assert runner.continue_run(run_id, "tester") == (True, "COMPENSATED")
    assert services.live() == NOTHING
    assert services.count("notion.trash") == TASKS + 1  # 같은 것을 두 번 지우지 않는다


# --- T8. 되돌리기 실패 ---


def test_t8_page_edited_by_person(boss: SlackUser, services: FakeServices) -> None:
    """사람이 고친 페이지는 지우지 않고, 어디에 남았는지 알려 준다."""

    def edit() -> None:
        services.task_pages()[0]["properties"]["상태"] = {"select": {"name": "진행 중"}}

    run_id = boss.submit_meeting()
    services.fail("calendar.create", refused(), nth=EVENTS, also=edit)
    boss.press(run_id, "approve")

    assert status_of(run_id) == "MANUAL_REQUIRED"
    assert services.live() == {"meetings": 0, "tasks": 1, "events": 0}

    edited = services.task_pages()[0]
    text = message(services, run_id)
    assert not edited["in_trash"]
    assert "확인할 것 1개" in text and "사람이 고친 것" in text
    assert edited["id"].replace("-", "") in text  # 페이지 링크
    assert "직접 지우는 방법" in text


def test_t8_undo_request_fails(boss: SlackUser, services: FakeServices) -> None:
    """하나를 지우지 못해도 나머지는 끝까지 지운다."""
    run_id = boss.submit_meeting()
    services.fail("calendar.create", refused(), nth=EVENTS)
    services.fail("notion.trash", refused(500))
    boss.press(run_id, "approve")

    assert status_of(run_id) == "MANUAL_REQUIRED"
    assert services.live() == {"meetings": 0, "tasks": 1, "events": 0}
    assert services.count("notion.trash") == TASKS + 1
    assert "지우지 못했습니다" in message(services, run_id)
