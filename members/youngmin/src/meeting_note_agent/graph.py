"""LangGraph 그래프: 입력 확인 → 추출 → 규칙 검사 → 초안 → (서비스 실행이면) 승인 대기 → 등록."""

from __future__ import annotations

import hashlib
import json
import operator
from datetime import date
from typing import Annotated, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import llm
from .registration import Registrar
from .rules import apply_rules
from .transcript import Meeting, Utterance


class State(TypedDict, total=False):
    """그래프 상태. 실행 하나(run)의 모든 것."""
    meeting: Meeting
    utterances: list[Utterance]
    absent_recipients: list[str]
    contacts: dict[str, str]
    unread_lines: int
    status: str
    extraction: dict | None
    draft: dict | None
    auto_changes: list[dict]
    model_version: str | None
    draft_version: str
    approval: dict
    effects: list[dict]
    usage: Annotated[list[dict], operator.add]
    errors: Annotated[list[str], operator.add]


def validate(state: State) -> dict:
    """입력이 쓸 만한지 본다. 틀리면 LLM 을 부르지 않고 FAILED 로 끝낸다."""
    problems: list[str] = []
    meeting = state.get("meeting") or {}
    if not state.get("utterances"):
        problems.append("전사본에 발화가 없음")
    if not meeting.get("attendees"):
        problems.append("참석자 명단이 비어 있음")
    try:
        date.fromisoformat(meeting.get("date", ""))
    except ValueError:
        problems.append("회의 날짜가 YYYY-MM-DD 가 아님")
    if problems:
        return {"status": "FAILED", "errors": problems}
    return {"status": "VALIDATED"}


def make_extract_node(llm_extract: Callable[..., llm.LLMResult]) -> Callable[[State], dict]:
    """extract 노드를 만든다. LLM 을 부르는 함수를 밖에서 받는다."""
    def extract(state: State) -> dict:
        result = llm_extract(state["meeting"], state["utterances"], state.get("absent_recipients", []))
        update = {"usage": result.usage, "errors": result.errors, "model_version": result.model_version}
        if result.extraction is None:
            return {**update, "status": "FAILED", "extraction": None}
        return {**update, "extraction": result.extraction}

    return extract


def check_rules(state: State) -> dict:
    """규칙 검사를 돌려 초안을 만든다. 여기까지 오면 PLANNED 다."""
    draft, changes = apply_rules(state["extraction"], state["meeting"], state["utterances"], state.get("absent_recipients", []))
    return {"draft": draft, "auto_changes": changes, "status": "PLANNED"}


def draft_version(draft: dict) -> str:
    """초안 내용의 해시. 내용이 한 글자라도 다르면 다른 판이 된다."""
    return hashlib.sha256(json.dumps(draft, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def request_approval(state: State) -> dict:
    """초안에 판을 매기고 승인 대기로 바꾼다."""
    return {"draft_version": draft_version(state["draft"]), "status": "WAITING_APPROVAL"}


def wait_approval(state: State) -> dict:
    """사람의 결정을 기다린다. 결정 없이 재개하면 다시 여기서 멈춘다."""
    approval = dict(interrupt({"draft_version": state["draft_version"]}))
    #: 고쳐서 승인했으면 고친 초안이 함께 온다. 여기서 초안을 바꿔 놓으면 등록 노드는 언제나 "승인된 초안" 만 보게 된다.
    edited = approval.pop("draft", None)
    update = {"approval": approval, "status": "EXECUTING" if approval["decision"] == "approve" else "REJECTED"}
    return {**update, "draft": edited, "draft_version": draft_version(edited)} if edited else update


_WRITES = {"write_minutes": ("minutes",), "write_tasks": ("task",), "write_calendar": ("meeting", "due"), "notify": ("notice", "handover")}


def _add_registration(builder: StateGraph, registrar: Registrar) -> None:
    """등록 노드들을 차례로 잇는다. 한 노드가 상태를 바꾸면(FAILED · MANUAL_REQUIRED) 거기서 끝나고, COMPENSATING 이면 되돌리러 간다."""
    def write_node(kinds: tuple[str, ...]) -> Callable:
        #: 실행 ID 는 그래프 상태에 없다. 체크포인터에 넘긴 thread_id 가 곧 실행 ID 다.
        return lambda state, config: registrar.write(config["configurable"]["thread_id"], state, kinds)

    builder.add_node("precheck", lambda state, config: registrar.precheck(config["configurable"]["thread_id"], state))
    for name, kinds in _WRITES.items():
        builder.add_node(name, write_node(kinds))
    builder.add_node("verify", lambda state, config: registrar.verify(config["configurable"]["thread_id"], state))

    builder.add_node("compensate", lambda state, config: registrar.compensate(config["configurable"]["thread_id"], state))
    builder.add_edge("compensate", END)

    #: 되돌리러 가는 길은 쓰기 노드에만 있다. 알림이 나간 뒤(verify)에는 되돌리지 않는다. 간 알림은 거둘 수 없다 (D-052).
    def leave(state: State) -> str:
        return "compensate" if state["status"] == "COMPENSATING" else END

    names = ["precheck", *_WRITES, "verify"]
    for here, following in zip(names, names[1:]):
        #: following=following: 람다는 변수의 "나중 값" 을 본다. 기본값으로 묶어 두지 않으면 모든 갈래가 마지막 이름으로 간다.
        builder.add_conditional_edges(here, lambda s, following=following: following if s["status"] == "EXECUTING" else leave(s), [END, "compensate", following])
    builder.add_edge("verify", END)


def _failed(state: State) -> bool:
    return state.get("status") == "FAILED"


def build_graph(
    llm_extract: Callable[..., llm.LLMResult] = llm.extract,
    registrar: Registrar | None = None,
    checkpointer=None,
):
    """그래프를 조립해 실행할 수 있는 모양으로 돌려준다.

    registrar 를 주지 않으면 초안에서 끝난다 (평가 실행). 주면 승인 대기와 등록이 붙고, checkpointer 가 필요하다.
    """
    builder = StateGraph(State)
    builder.add_node("validate", validate)
    builder.add_node("extract", make_extract_node(llm_extract))
    builder.add_node("check_rules", check_rules)

    builder.add_edge(START, "validate")
    builder.add_conditional_edges("validate", lambda s: END if _failed(s) else "extract", [END, "extract"])
    builder.add_conditional_edges("extract", lambda s: END if _failed(s) else "check_rules", [END, "check_rules"])
    if registrar is None:
        builder.add_edge("check_rules", END)
        return builder.compile()
    builder.add_node("request_approval", request_approval)
    builder.add_node("wait_approval", wait_approval)
    builder.add_edge("check_rules", "request_approval")
    builder.add_edge("request_approval", "wait_approval")
    builder.add_conditional_edges("wait_approval", lambda s: "precheck" if s["status"] == "EXECUTING" else END, [END, "precheck"])
    _add_registration(builder, registrar)
    return builder.compile(checkpointer=checkpointer)
