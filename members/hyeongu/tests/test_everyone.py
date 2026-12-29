"""담당자 `전체` (D39). 승인할 때는 한 줄이고, 등록은 참석자마다 하나씩 한다."""

import json
from collections import Counter
from datetime import date
from uuid import UUID, uuid4

import pytest
from fakes import FakeServices, Killed
from support import EXTRACTION, FakeLLM, SlackUser, message_ts, query, status_of

from hyeongu.core.db import open_pool
from hyeongu.core.meetings import NewMeeting, Person, create_project, save_meeting
from hyeongu.core.runs import create_run
from hyeongu.integrations.slack_views import chosen_owners
from hyeongu.models import ActionItem, ProposedChanges
from hyeongu.workflow import changes, intake, nodes, runner

BOSS = "U0BOSS"
PEOPLE = ["서정우", "홍나래", "구본혁", "안소희"]
DUE = date(2027, 3, 2)


def item(task: str, owner: str | None, due: date | None = DUE) -> ActionItem:
    status = "확정" if owner else "확인 필요"
    evidence = EXTRACTION.action_items[0].evidence

    return ActionItem(task=task, owner=owner, due=due, status=status, evidence=evidence)


def submit(boss: SlackUser, llm: FakeLLM, *items: ActionItem) -> UUID:
    llm.extraction = EXTRACTION.model_copy(update={"action_items": list(items)})
    run_id = boss.submit_meeting()
    assert status_of(run_id) == "WAITING_APPROVAL"

    return run_id


def blocks_of(services: FakeServices, run_id: UUID) -> list[dict]:
    return services.messages[message_ts(run_id, "approval")]


def choices(services: FakeServices, run_id: UUID) -> list[str]:
    return [b["block_id"] for b in blocks_of(services, run_id) if "accessory" in b]


def registered(services: FakeServices) -> Counter[tuple[str, str]]:
    """(업무명, 담당자)마다 남아 있는 Notion 페이지 수."""
    found: Counter[tuple[str, str]] = Counter()
    for page in services.task_pages():
        values = page["properties"]
        title = "".join(part["plain_text"] for part in values["제목"]["title"])
        found[title, values["담당자"]["select"]["name"]] += 1

    return found


def test_t1_same_task_for_all_is_one_row(
    boss: SlackUser, services: FakeServices, llm: FakeLLM
) -> None:
    run_id = submit(boss, llm, item("메일 쓰기", "홍나래"), *(item("구현하기", p) for p in PEOPLE))
    assert choices(services, run_id) == ["register:1", "register:2,3,4,5"]
    shown = json.dumps(blocks_of(services, run_id), ensure_ascii=False)
    assert "새로 등록할 업무 2개" in shown and shown.count("전체 (4명)") == 1

    boss.press(run_id, "approve", chosen={"register:1": "register", "register:2,3,4,5": "register"})
    assert status_of(run_id) == "SUCCEEDED"
    each = {("구현하기", person): 1 for person in PEOPLE}
    assert registered(services) == {("메일 쓰기", "홍나래"): 1, **each}
    assert services.live()["events"] == 5
    assert "전체 (4명)" in json.dumps(blocks_of(services, run_id), ensure_ascii=False)


def test_excluding_the_row_excludes_everyone(
    boss: SlackUser, services: FakeServices, llm: FakeLLM
) -> None:
    run_id = submit(boss, llm, item("메일 쓰기", "홍나래"), *(item("구현하기", p) for p in PEOPLE))
    boss.press(run_id, "approve", chosen={"register:2,3,4,5": "skip"})

    assert registered(services) == {("메일 쓰기", "홍나래"): 1}


def test_different_tasks_are_not_grouped(
    boss: SlackUser, services: FakeServices, llm: FakeLLM
) -> None:
    """한 명이 빠졌거나, 기한이 다르거나, 한 사람이 두 번 나오면 묶지 않는다."""
    three = [item("가", person) for person in PEOPLE[:3]]
    other_day = [item("나", p, None if p == "안소희" else DUE) for p in PEOPLE]
    twice = [item("다", person) for person in [*PEOPLE[:3], PEOPLE[0]]]
    run_id = submit(boss, llm, *three, *other_day, *twice)

    assert choices(services, run_id) == [f"register:{number}" for number in range(1, 12)]


def test_t4_t6_choose_everyone_and_continue(
    boss: SlackUser, services: FakeServices, llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`전체`를 고른 업무를 등록하다 꺼져도, 이어서 하면 한 사람에 하나씩만 남는다."""
    run_id = submit(boss, llm, item("모여서 공유", None), item("메일 쓰기", "홍나래"))
    menu = next(b for b in blocks_of(services, run_id) if b.get("block_id") == "owner:1")
    assert [o["value"] for o in menu["accessory"]["options"]] == ["-", "*", *PEOPLE]

    clicked = {"state": {"values": {"owner:1": {"owner": {"selected_option": {"value": "*"}}}}}}

    write = nodes.notion_pages.write_task
    written = []

    def killed(*args: object) -> object:
        if len(written) == 3:
            raise Killed()
        written.append(args)
        return write(*args)  # type: ignore[arg-type]

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(nodes.notion_pages, "write_task", killed)
        runner.resume(run_id, "approve", BOSS, chosen_owners(clicked))
    assert sum(registered(services).values()) == 3

    runner.continue_run(run_id, BOSS)
    assert status_of(run_id) == "SUCCEEDED"
    each = {("모여서 공유", person): 1 for person in PEOPLE}
    assert registered(services) == {("메일 쓰기", "홍나래"): 1, **each}
    assert services.live()["events"] == 5
    rows = query("SELECT number, title FROM tasks WHERE run_id = %s ORDER BY number", run_id)
    assert [row["number"] for row in rows] == [1, 2, 3, 4, 5]  # 메일 쓰기의 번호는 그대로 2이다
    assert rows[1]["title"] == "메일 쓰기"


def test_warning_names_the_project(
    boss: SlackUser, services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    nothing = (ProposedChanges(changes=[], repeats=[]), nodes.extract_with_llm(None, 1)[1])  # type: ignore[arg-type]
    monkeypatch.setattr(changes, "find_changes_with_llm", lambda *_: nothing)
    title = f"[시험] 먼저 <올린> 곳 {uuid4()}"
    services.file += f"\n서정우: {uuid4()}".encode()  # 다른 시험의 대본과 다르게 한다
    people = [Person(name) for name in PEOPLE]

    with open_pool() as pool:
        project_id = create_project(pool, title, people, BOSS)
        meeting = NewMeeting(
            f"slack-{uuid4()}", project_id, "회의", date(2027, 2, 23), people, None, BOSS, "F1", BOSS
        )
        save_meeting(pool, meeting)
        first, _ = create_run(pool, meeting.meeting_id, meeting.meeting_id, BOSS)
    intake.process_meeting(first, meeting)
    assert status_of(first) == "WAITING_APPROVAL"

    def shown() -> str:
        return json.dumps(blocks_of(services, boss.submit_meeting()), ensure_ascii=False)

    where = f"'{title.replace('<', '&lt;').replace('>', '&gt;')}' 프로젝트에서"
    assert f"같은 대본이 {where} 이미 승인을 기다리고" in shown()
