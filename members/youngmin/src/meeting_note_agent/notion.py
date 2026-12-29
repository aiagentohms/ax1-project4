"""Notion 도구: 회의록 DB 에 회의 한 줄, 할 일 DB 에 할 일마다 한 줄을 쓴다."""
from __future__ import annotations

import httpx

from .papers import folder_name
from .registration import Refused, Step, Unclear, minutes_key
from .web import Api

VERSION = "2026-12-01"

#: 속성 이름과 종류. 쓰기 전 점검이 실제 표와 견주고, 값을 넣을 때도 이 종류를 보고 모양을 정한다.
MINUTES = {
    "제목": "title", "회의한 날": "date", "참석자": "multi_select", "결정권자": "multi_select",
    "승인 시각": "date", "항목 키": "rich_text",
}
TASKS = {
    "할 일": "title", "담당자": "select", "기한": "date", "상태": "select", "확정": "select",
    "회의": "relation", "완료일": "date", "보고자": "select", "항목 키": "rich_text",
}

_NOTE = "자동 기록입니다. 고친 내용은 시스템에 반영되지 않습니다."


class NotionTool:
    def __init__(self, token: str, minutes_id: str, tasks_id: str, client: httpx.Client | None = None, **api):
        self.api = Api("https://api.notion.com/v1", lambda: {"Authorization": f"Bearer {token}", "Notion-Version": VERSION}, client, **api)
        self.sources = {"minutes": minutes_id, "task": tasks_id}
        self._urls: dict[str, str] = {}

    def check(self) -> None:
        """두 표가 봇에게 열려 있고 속성의 이름과 종류가 맞는가."""
        for kind, label, schema in (("minutes", "회의록 DB", MINUTES), ("task", "할 일 DB", TASKS)):
            actual = self.api.call("GET", f"/data_sources/{self.sources[kind]}")["properties"]
            if wrong := [f"{name}({type_})" for name, type_ in schema.items() if actual.get(name, {}).get("type") != type_]:
                raise Refused(f"{label}에 없거나 종류가 다른 속성: {', '.join(wrong)}")
        #: 마지막에 본 것이 할 일 DB 다. `회의` 가 다른 표를 가리키면 할 일을 쓸 때마다 거절당하므로 미리 본다.
        if _plain_id(actual["회의"]["relation"]["data_source_id"]) != _plain_id(self.sources["minutes"]):
            raise Refused("할 일 DB 의 `회의` 가 회의록 DB 를 가리키지 않음")

    def find(self, step: Step) -> str | None:
        """항목 키가 같은 줄. 휴지통에 있는 것은 나오지 않는다."""
        query = {"filter": {"property": "항목 키", "rich_text": {"equals": step.key}}, "page_size": 1}
        for wait in (2, 4, 0):
            #: 만들지 않고 읽기만 하는 요청이라 POST 여도 write 가 아니다.
            rows = self.api.call("POST", f"/data_sources/{self.sources[step.kind]}/query", json=query)["results"]
            if rows:
                return rows[0]["id"]
            if wait:
                self.api.sleep(wait)
        return None

    def create(self, step: Step, ids: dict[str, str]) -> str:
        body = _minutes(step) if step.kind == "minutes" else _task(step, ids[minutes_key(step)])
        page = self.api.call("POST", "/pages", write=True, json={"parent": {"type": "data_source_id", "data_source_id": self.sources[step.kind]}, **body})
        self._urls[page["id"]] = page["url"]
        return page["id"]

    def remove(self, step: Step, external_id: str | None) -> None:
        """줄을 휴지통으로 보낸다. 사람이 Notion 에서 되살릴 수 있다."""
        #: 휴지통 보내기: https://developers.notion.com/reference/archive-a-page (연결에 고치기 Update content 권한이 필요하다)
        page_id = external_id or self.find(step)
        if page_id is None:
            #: 찾아보기에는 방금 쓴 줄이 늦게 나올 수 있다. "없다" 고 말하면 거짓 되돌림이 될 수 있어 모른다고 한다.
            raise Unclear("쓰였는지 알 수 없고 찾지 못함")
        page = self.api.call("GET", f"/pages/{page_id}")
        if page["in_trash"]:
            return
        #: 지우기 직전에 이 등록이 만든 줄인지 본다. 사람이 항목 키를 고쳤어도 손대지 않고 사람에게 넘긴다.
        if "".join(t["plain_text"] for t in page["properties"].get("항목 키", {}).get("rich_text", [])) != step.key:
            raise Refused("항목 키가 이 등록의 것이 아니어서 지우지 않음")
        #: 두 번 보내도 결과가 같은 요청이라 write 가 아니다. 답을 못 받으면 web 이 다시 보낸다.
        self.api.call("PATCH", f"/pages/{page_id}", json={"in_trash": True})
        if not self.api.call("GET", f"/pages/{page_id}")["in_trash"]:
            raise Unclear("휴지통으로 보냈지만 그대로 있음")

    def tidy(self, run_id: str) -> None:
        pass

    def report(self, page_id: str, item: dict, done_on: str | None, reporter: str | None) -> None:
        """할 일 줄을 저장소의 지금 값으로 고친다: 상태 · 완료일 · 보고자, 그리고 Slack 에서 고친 적이 있으면 담당자 · 기한."""
        #: 고치기: https://developers.notion.com/reference/patch-page (싣지 않은 속성은 그대로 남는다. Update content 권한)
        #: 비우기: https://developers.notion.com/reference/page-property-values (값의 자리에 null)
        status = "취소" if item.get("cancelled") else "완료" if done_on else "열림"
        properties = {
            "상태": {"select": _option(status)},
            "완료일": {"date": {"start": done_on} if done_on else None},
            "보고자": {"select": _option(reporter) if done_on and reporter else None},
        }
        #: 체크만 한 할 일의 담당자와 기한은 싣지 않는다. 사람이 Notion 에서 고쳐 둔 것을 체크 한 번으로 되돌리지 않는다 (D-055).
        if "first" in item:
            properties["담당자"] = {"select": _option(item["owner"]) if item["owner"] else None}
            properties["기한"] = {"date": {"start": item["due"]} if item["due"] else None}
        self.api.call("PATCH", f"/pages/{page_id}", json={"properties": properties})

    def page_url(self, page_id: str) -> str:
        """사람이 열 주소. 캘린더 설명과 Slack 알림에 넣는다."""
        if page_id not in self._urls:
            try:
                self._urls[page_id] = self.api.call("GET", f"/pages/{page_id}")["url"]
            except Unclear as e:
                #: 주소를 못 읽었으면 아직 아무것도 보내지 않은 것이다. "모름" 이 아니라 "거절" 로 알린다.
                raise Refused(f"회의록 주소를 읽지 못함 ({e})") from e
        return self._urls[page_id]


def _plain_id(value: str) -> str:
    return value.replace("-", "").lower()


def _text(text: str) -> list[dict]:
    """글을 Notion 의 모양으로. 한 토막은 2,000자까지라 나눈다."""
    return [{"type": "text", "text": {"content": text[i:i + 1000]}} for i in range(0, len(text), 1000)]


def _option(name: str) -> dict:
    """선택지 하나. 처음 보는 이름이면 Notion 이 선택지로 더한다."""
    #: 선택지 이름에는 쉼표를 쓸 수 없다. 그대로 보내면 승인까지 받은 회의가 거절당한다.
    #: https://developers.notion.com/reference/page-property-values
    return {"name": " ".join(name.replace(",", " ").split())}


_SHAPES = {
    "title": _text, "rich_text": _text,
    "date": lambda v: {"start": v}, "select": _option, "multi_select": lambda v: [_option(name) for name in v],
    "relation": lambda v: [{"id": v}],
}


def _properties(schema: dict[str, str], values: dict[str, str | list[str] | None]) -> dict:
    """값이 있는 속성만 싣는다. 빼놓은 속성은 빈 칸으로 만들어진다."""
    return {name: {schema[name]: _SHAPES[schema[name]](value)} for name, value in values.items() if value}


def _block(kind: str, text: str, **extra) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": _text(text), **extra}}


def _minutes(step: Step) -> dict:
    meeting, draft = step.data["meeting"], step.data["draft"]
    items, attendees = draft["action_items"], meeting["attendees"]
    makers = [a["name"] for a in attendees if "결정권자" in a["role"]]
    off = sum(not (i["owner"] and i["due"]) for i in items)

    def section(title: str, rows: list[dict]) -> list[dict]:
        return [_block("heading_2", title), *(rows or [_block("paragraph", "없음")])]

    def task(i: dict) -> dict:
        tail = " · 확인 필요" if i["status"] == "확인 필요" else ""
        quote = {"children": [_block("quote", i["evidence"])]} if i["evidence"] else {}
        return _block("bulleted_list_item", f"{i['task']} — 담당 {i['owner'] or '없음'} · 기한 {i['due'] or '없음'}{tail}", **quote)

    summary = f"승인 {step.data['approved_at']} · 할 일 {len(items)}건" + (f" (담당자나 기한이 없어 캘린더에 넣지 않은 일 {off}건)" if off else "")
    children = [
        _block("callout", _NOTE),
        *section("결정", [_block("bulleted_list_item", d["text"]) for d in draft["decisions"]]),
        *section("할 일", [task(i) for i in items]),
        *section("미결", [_block("bulleted_list_item", o["text"]) for o in draft["open_items"]]),
        *section("등록 요약", [_block("paragraph", summary)]),
    ]
    if len(children) > 100:
        raise Refused(f"결정 · 할 일 · 미결이 너무 많아 한 페이지에 담지 못함 (블록 {len(children)}개, 한도 100개)")
    values = {
        "제목": folder_name(meeting), "회의한 날": meeting["date"], "참석자": [a["name"] for a in attendees],
        "결정권자": makers, "승인 시각": step.data["approved_at"], "항목 키": step.key,
    }
    return {"properties": _properties(MINUTES, values), "children": children}


def _task(step: Step, minutes_id: str) -> dict:
    item = step.data["item"]
    return {"properties": _properties(TASKS, {
        "할 일": item["task"], "담당자": item["owner"], "기한": item["due"], "상태": "열림", "확정": item["status"],
        "회의": minutes_id, "항목 키": step.key,
    })}
