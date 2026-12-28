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
from .rules import apply_rules
from .transcript import Meeting, Utterance


class State(TypedDict, total=False):
    """그래프 상태. 실행 하나(run)의 모든 것."""
    meeting: Meeting
    utterances: list[Utterance]
    absent_recipients: list[str]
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
    #: 3단계 읽는 순서 3/6 — graph.py. 바뀐 곳은 여기와 wait_approval, State 의 unread_lines 한 칸이다.
    #: 2단계에는 "Slack 승인 메시지를 여기서 보낸다" 고 적어 두었는데 보내지 않기로 바꿨다.
    #: 이 노드가 도는 순간 저장소의 상태는 아직 VALIDATED 다. 여기서 보내면 사람이 빨리 누른 [승인] 이 "이미 처리된 요청" 으로 거절된다.
    #: 그래서 그래프가 멈추고 저장소에 옮겨 적힌 뒤에 문(slack_door)이 보낸다.
    return {"draft_version": draft_version(state["draft"]), "status": "WAITING_APPROVAL"}


def wait_approval(state: State) -> dict:
    """사람의 결정을 기다린다. 결정 없이 재개하면 다시 여기서 멈춘다."""
    approval = dict(interrupt({"draft_version": state["draft_version"]}))
    #: 고쳐서 승인했으면 고친 초안이 함께 온다. 여기서 초안을 바꿔 놓으면 등록 노드는 언제나 "승인된 초안" 만 보게 된다.
    edited = approval.pop("draft", None)
    update = {"approval": approval, "status": "EXECUTING" if approval["decision"] == "approve" else "REJECTED"}
    return {**update, "draft": edited, "draft_version": draft_version(edited)} if edited else update


def make_register_node(register: Callable[[dict], list[dict]]) -> Callable[[State], dict]:
    """등록 노드를 만든다. 실제로 쓰는 함수를 밖에서 받는다 (지금은 가짜, 4단계에서 진짜)."""
    
    def node(state: State) -> dict:
        return {"effects": register(state["draft"]), "status": "SUCCEEDED"}

    return node


def _failed(state: State) -> bool:
    return state.get("status") == "FAILED"


def build_graph(
    llm_extract: Callable[..., llm.LLMResult] = llm.extract,
    register: Callable[[dict], list[dict]] | None = None,
    checkpointer=None,
):
    """그래프를 조립해 실행할 수 있는 모양으로 돌려준다.

    register 를 주지 않으면 초안에서 끝난다 (평가 실행). 주면 승인 대기와 등록이 붙고, checkpointer 가 필요하다.
    """
    builder = StateGraph(State)
    builder.add_node("validate", validate)
    builder.add_node("extract", make_extract_node(llm_extract))
    builder.add_node("check_rules", check_rules)

    builder.add_edge(START, "validate")
    builder.add_conditional_edges("validate", lambda s: END if _failed(s) else "extract", [END, "extract"])
    builder.add_conditional_edges("extract", lambda s: END if _failed(s) else "check_rules", [END, "check_rules"])
    if register is None:
        builder.add_edge("check_rules", END)
        return builder.compile()
    builder.add_node("request_approval", request_approval)
    builder.add_node("wait_approval", wait_approval)
    builder.add_node("register", make_register_node(register))
    builder.add_edge("check_rules", "request_approval")
    builder.add_edge("request_approval", "wait_approval")
    builder.add_conditional_edges("wait_approval", lambda s: "register" if s["status"] == "EXECUTING" else END, [END, "register"])
    builder.add_edge("register", END)
    return builder.compile(checkpointer=checkpointer)
