"""Notion에 쓰는 할 일과 회의 페이지의 칸과 본문."""

from typing import Any
from uuid import UUID

from hyeongu.core.db import Pool
from hyeongu.core.external_items import ExternalItem, change_payload
from hyeongu.core.http import ChangedError, ExternalError, UnknownResultError
from hyeongu.core.tasks import TODO
from hyeongu.integrations.notion import (
    BODY,
    PageKind,
    Payload,
    from_text,
    get_page,
    notion,
    to_text,
    write_page,
)
from hyeongu.models import Extraction, Meeting
from shared.schemas.result import ActionItem


def write_meeting(
    pool: Pool, run_id: UUID, source_id: str, meeting: Meeting, extraction: Extraction
) -> ExternalItem:
    payload = {
        "제목": meeting.title,
        "회의 날짜": meeting.date.isoformat(),
        "참석자": ", ".join(meeting.attendees),
        "run_id": str(run_id),
        BODY: meeting_body(extraction),
    }

    return write_page(pool, run_id, MEETING, source_id, f"{run_id}:meeting", payload)


def write_task(
    pool: Pool,
    run_id: UUID,
    source_id: str,
    number: int,
    task: ActionItem,
    meeting_url: str,
    calendar_event_id: str,
) -> ExternalItem:
    item_key = f"{run_id}:{number}"
    payload = {
        "제목": task.task,
        "담당자": task.owner,
        "마감일": task.due.isoformat() if task.due else None,
        "상태": TODO,
        "근거": task.evidence,
        "회의록 링크": meeting_url,
        "run_id": str(run_id),
        "run_item_key": item_key,
        "calendar_event_id": calendar_event_id,
    }

    return write_page(pool, run_id, TASK, source_id, item_key, payload)


def change_task(pool: Pool, item: ExternalItem, wanted: Payload) -> None:
    """업무의 `상태`, `담당자`, `마감일` 칸을 wanted에 맞추고 다시 읽어 확인한다.

    `상태`는 우리 DB가 기준이라 덮어쓴다. 나머지는 사람이 고쳤으면 두고 ChangedError를 낸다.
    """
    page = get_page(pool, item)

    if page["in_trash"]:
        raise ExternalError(f"Notion 페이지가 휴지통에 있습니다: {item.external_id}")

    current = task_from_properties(page["properties"])
    # 우리가 바꾸려는 칸만 본다. 바꿀 것이 없는 칸은 사람이 고쳤어도 건드리지 않는다
    target = {k: v for k, v in wanted.items() if k == "상태" or v != item.payload[k]}
    edited = [
        name
        for name, value in target.items()
        if name != "상태" and current[name] not in (item.payload[name], value)
    ]
    target = {name: value for name, value in target.items() if name not in edited}
    patch = {name: value for name, value in target.items() if current[name] != value}

    if patch:
        properties = task_to_properties({**item.payload, **patch})
        try:
            notion(
                pool,
                item.run_id,
                "PATCH",
                f"/pages/{item.external_id}",
                write=True,
                json={"properties": {name: properties[name] for name in patch}},
            )
        except UnknownResultError:
            pass  # 바로 아래에서 다시 읽어 확인한다 (T6)

        after = task_from_properties(get_page(pool, item)["properties"])

        if any(after[name] != value for name, value in patch.items()):
            raise UnknownResultError(f"Notion 값이 바뀌지 않았습니다: {item.external_id}")

    before = {name: current[name] for name in target}
    change_payload(pool, item, {**item.payload, **target}, before)

    if edited:
        raise ChangedError(
            f"사람이 고친 칸이 있습니다: {item.external_id} {', '.join(edited)}"
        )


def meeting_body(extraction: Extraction) -> list[list[str]]:
    """결정, 미결, 확인이 필요한 할 일. 확정 할 일은 할 일 표에만 둔다."""
    unclear = [item for item in extraction.action_items if item.status != "확정"]
    sections = {
        "결정": [with_evidence(d.text, d.evidence) for d in extraction.decisions],
        "정하지 못한 것": [with_evidence(o.text, o.evidence) for o in extraction.open_items],
        "확인이 필요한 업무": [
            with_evidence(
                f"{t.task} (담당자 {t.owner or '없음'}, 기한 {t.due or '없음'})", t.evidence
            )
            for t in unclear
        ],
    }
    body: list[list[str]] = []

    for title, lines in sections.items():
        body.append(["heading_2", title])
        body += [["bulleted_list_item", line] for line in lines or ["없음"]]

    return body


def with_evidence(text: str, evidence: str) -> str:
    return f'{text}\n근거: "{evidence}"'


def task_to_properties(payload: Payload) -> dict[str, Any]:
    owner, due = payload["담당자"], payload["마감일"]

    return {
        "제목": {"title": to_text(payload["제목"])},
        "담당자": {"select": {"name": owner} if owner else None},
        "마감일": {"date": {"start": due} if due else None},
        "상태": {"select": {"name": payload["상태"]}},
        "근거": {"rich_text": to_text(payload["근거"])},
        "회의록 링크": {"url": payload["회의록 링크"]},
        "run_id": {"rich_text": to_text(payload["run_id"])},
        "run_item_key": {"rich_text": to_text(payload["run_item_key"])},
        "calendar_event_id": {"rich_text": to_text(payload["calendar_event_id"])},
    }


def task_from_properties(properties: dict[str, Any]) -> Payload:
    """task_to_properties의 반대. 우리가 쓴 값과 비교할 수 있는 모양으로 바꾼다."""
    owner, due = properties["담당자"]["select"], properties["마감일"]["date"]
    status = properties["상태"]["select"]

    return {
        "제목": from_text(properties["제목"]["title"]),
        "담당자": owner["name"] if owner else None,
        "마감일": due["start"] if due else None,
        "상태": status["name"] if status else None,
        "근거": from_text(properties["근거"]["rich_text"]),
        "회의록 링크": properties["회의록 링크"]["url"],
        "run_id": from_text(properties["run_id"]["rich_text"]),
        "run_item_key": from_text(properties["run_item_key"]["rich_text"]),
        "calendar_event_id": from_text(properties["calendar_event_id"]["rich_text"]),
    }


def meeting_to_properties(payload: Payload) -> dict[str, Any]:
    return {
        "제목": {"title": to_text(payload["제목"])},
        "회의 날짜": {"date": {"start": payload["회의 날짜"]}},
        "참석자": {"rich_text": to_text(payload["참석자"])},
        "run_id": {"rich_text": to_text(payload["run_id"])},
    }


def meeting_from_properties(properties: dict[str, Any]) -> Payload:
    day = properties["회의 날짜"]["date"]

    return {
        "제목": from_text(properties["제목"]["title"]),
        "회의 날짜": day["start"] if day else None,
        "참석자": from_text(properties["참석자"]["rich_text"]),
        "run_id": from_text(properties["run_id"]["rich_text"]),
    }


TASK = PageKind("run_item_key", task_to_properties, task_from_properties)
MEETING = PageKind("run_id", meeting_to_properties, meeting_from_properties)
