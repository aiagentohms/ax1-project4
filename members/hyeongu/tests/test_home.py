"""홈 탭 (D40)과 접수 DM 지우기."""

import json
from datetime import date
from uuid import UUID, uuid4

import httpx
import pytest
from fakes import FakeServices
from support import EXTRACTION, FakeLLM, SlackUser, button, message_ts, query, status_of

from hyeongu.core.db import open_pool
from hyeongu.core.meetings import NewMeeting, Person, create_project, end_project, save_meeting
from hyeongu.core.runs import create_run
from hyeongu.models import ActionItem, ProposedChanges
from hyeongu.workflow import changes, channels, home, intake

PEOPLE = ["서정우", "홍나래", "구본혁", "안소희"]


@pytest.fixture
def member() -> str:
    """시험마다 새 사람이라 다른 시험의 업무가 홈 탭에 섞이지 않는다."""
    return f"U{uuid4().hex[:10].upper()}"


@pytest.fixture
def project(member: str, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch) -> UUID:
    """홍나래만 member로 연결한 프로젝트."""
    nothing = (ProposedChanges(changes=[], repeats=[]), llm(None, 1)[1])  # type: ignore[arg-type]
    monkeypatch.setattr(changes, "find_changes_with_llm", lambda *_: nothing)
    people = [Person(name) for name in PEOPLE]

    with open_pool() as pool:
        project_id = create_project(pool, f"[시험] {uuid4()}", people, member)
        assert project_id
        with pool.connection() as conn:
            conn.execute(
                "UPDATE project_members SET slack_user_id = %s WHERE project_id = %s AND name = %s",
                (member, project_id, "홍나래"),
            )

    return project_id


def register(project_id: UUID, approver: str, title: str, uploader: str | None = None) -> UUID:
    people = [Person(name) for name in PEOPLE]
    meeting = NewMeeting(
        f"slack-{uuid4()}", project_id, title, date(2027, 2, 23), people,
        None, approver, "F1", uploader or approver,
    )  # fmt: skip
    with open_pool() as pool:
        save_meeting(pool, meeting)
        run_id, _ = create_run(pool, meeting.meeting_id, meeting.meeting_id, approver)
    intake.process_meeting(run_id, meeting)
    assert status_of(run_id) == "WAITING_APPROVAL"

    return run_id


def extract(llm: FakeLLM, *items: tuple[str, str, date | None]) -> None:
    evidence = EXTRACTION.action_items[0].evidence
    llm.extraction = EXTRACTION.model_copy(
        update={
            "action_items": [
                ActionItem(task=task, owner=owner, due=due, status="확정", evidence=evidence)
                for task, owner, due in items
            ]
        }
    )


def home_of(services: FakeServices, user: str) -> str:
    return json.dumps(services.homes[user], ensure_ascii=False)


def pick(boss: SlackUser, services: FakeServices, user: str, title: str, status: str) -> None:
    """홈 탭에서 상태를 고른다. DM과 달리 response_url이 없다."""
    block = next(b for b in services.homes[user] if title in json.dumps(b, ensure_ascii=False))
    options = block["accessory"]["options"]
    value = next(o for o in options if o["text"]["text"] == status)
    payload = button(uuid4(), "task_status", user)
    del payload["response_url"]
    payload["actions"] = [{"action_id": "task_status", "selected_option": value}]
    assert boss.send(payload).status_code == 200


def test_home_collects_every_meeting(
    boss: SlackUser, services: FakeServices, llm: FakeLLM, project: UUID, member: str
) -> None:
    extract(llm, ("늦은 업무", "홍나래", date(2027, 3, 9)), ("남의 업무", "서정우", None))
    first = register(project, member, "1차 <회의>")
    name = query("SELECT name FROM projects WHERE project_id = %s", project)[0]["name"]
    assert "승인할 회의 1개" in home_of(services, member)
    assert f"{name} › 1차 &lt;회의&gt;" in home_of(services, member)
    assert "https://test.slack.com/archives/D/p1" in home_of(services, member)
    boss.press(first, "approve", user_id=member)
    assert "승인할 회의" not in home_of(services, member)
    assert "내 업무 1개" in home_of(services, member) and "남의 업무" not in home_of(services, member)

    extract(llm, ("빠른 업무", "홍나래", date(2027, 3, 2)))
    second = register(project, member, "2차 회의")
    boss.press(second, "approve", user_id=member)
    shown = home_of(services, member)
    assert f"🗂️ {name} › 2차 회의" in shown
    assert "내 업무 2개" in shown and shown.index("빠른 업무") < shown.index("늦은 업무")

    pick(boss, services, member, "빠른 업무", "완료")
    assert "내 업무 1개" in home_of(services, member) and "빠른 업무" not in home_of(services, member)
    rows = query("SELECT status FROM tasks WHERE run_id = %s", second)
    assert [row["status"] for row in rows] == ["완료"]
    todo = services.messages[message_ts(second, f"todo:{member}")]
    todo = json.dumps(todo, ensure_ascii=False)
    assert "✅" in todo and f"*{name} › 2차 회의*" in todo  # DM도 함께 바뀐다


def test_rejected_meeting_leaves_home(
    boss: SlackUser, services: FakeServices, project: UUID, member: str
) -> None:
    run_id = register(project, member, "회의")
    boss.press(run_id, "reject", user_id=member)

    assert "승인할 회의" not in home_of(services, member)


def test_ended_project_leaves_home(
    boss: SlackUser, services: FakeServices, llm: FakeLLM, project: UUID, member: str
) -> None:
    """종료한 프로젝트의 업무만 빠지고, 프로젝트 없이 올린 회의의 업무는 남는다."""
    extract(llm, ("끝난 프로젝트 업무", "홍나래", None))
    boss.press(register(project, member, "회의"), "approve", user_id=member)
    extract(llm, ("남는 업무", "홍나래", None))
    other = register(project, member, "프로젝트 없는 회의")
    boss.press(other, "approve", user_id=member)
    query(
        "UPDATE meetings SET project_id = NULL FROM runs r "
        "WHERE r.meeting_id = meetings.meeting_id AND r.run_id = %s RETURNING 1",
        other,
    )
    assert "내 업무 2개" in home_of(services, member)

    with open_pool() as pool:
        assert end_project(pool, project, member) is None
    channels.close_channel(project, member)
    shown = home_of(services, member)
    assert "내 업무 1개" in shown and "🗂️ 프로젝트 없는 회의" in shown and "끝난 프로젝트" not in shown


def test_refusal_is_shown_on_home(
    boss: SlackUser, services: FakeServices, llm: FakeLLM, project: UUID, member: str
) -> None:
    """남의 홈 탭 값을 보내도 바뀌지 않고, 이유가 누른 사람의 홈 탭에 나온다."""
    extract(llm, ("내 일", "홍나래", None))
    run_id = register(project, member, "회의")
    boss.press(run_id, "approve", user_id=member)
    services.homes["U0OTHER"] = services.homes[member]
    pick(boss, services, "U0OTHER", "내 일", "완료")

    assert "담당자만 바꿀 수 있습니다" in home_of(services, "U0OTHER")
    assert "내 일" in home_of(services, member)


def test_failed_home_does_not_stop_anything(
    boss: SlackUser, services: FakeServices, project: UUID, member: str
) -> None:
    services.home_enabled = False
    run_id = register(project, member, "회의")
    boss.press(run_id, "approve", user_id=member)
    assert status_of(run_id) == "SUCCEEDED" and services.homes == {}

    services.home_enabled = True
    services.fail("slack.views.publish", httpx.ReadTimeout("[주입]"), nth=None)
    other = register(project, member, "회의 2")
    boss.press(other, "approve", user_id=member)
    assert status_of(other) == "SUCCEEDED"


def test_many_meetings_and_tasks_fit(
    boss: SlackUser, services: FakeServices, llm: FakeLLM, project: UUID, member: str
) -> None:
    """블록 100개 제한은 가짜 Slack이 확인한다."""
    extract(llm, *((f"업무 {n}", "홍나래", None) for n in range(45)))
    boss.press(register(project, member, "큰 회의"), "approve", user_id=member)
    query("UPDATE tasks SET warning = '경고' WHERE user_id = %s RETURNING 1", member)
    extract(llm)
    for number in range(11):
        register(project, member, f"회의 {number}")
    with open_pool() as pool:
        assert member in home.list_users(pool)

    shown = home_of(services, member)
    assert "승인할 회의 11개" in shown and "외 1개는 메시지 탭" in shown
    assert "내 업무 45개" in shown and "외 5개는 Notion" in shown


def test_receipt_is_deleted_only_for_the_approver(
    services: FakeServices, project: UUID, member: str
) -> None:
    mine = register(project, member, "회의")
    assert message_ts(mine, "receipt") not in services.messages
    assert message_ts(mine, "approval") in services.messages

    others = register(project, member, "회의", uploader="U0UPLOADER")
    receipt = services.messages[message_ts(others, "receipt")]
    assert "회의 분석 완료" in json.dumps(receipt, ensure_ascii=False)

    services.fail("slack.chat.delete", httpx.ReadTimeout("[주입]"))
    kept = register(project, member, "회의")
    receipt = services.messages[message_ts(kept, "receipt")]
    assert "회의 분석 완료" in json.dumps(receipt, ensure_ascii=False)
