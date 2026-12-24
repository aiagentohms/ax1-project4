"""LangGraph 그래프. 1단계는 입력 확인 → 추출 → 규칙 검사 → 초안(PLANNED)까지다."""
#: ──────────────────────────────────────────────────────────────────────
#: 읽는 순서 8/9 — graph.py
#: 지금까지의 파일(전사본, 스키마, 프롬프트, LLM, 규칙)을 하나의 흐름으로 잇는 곳이다.
#:
#:   START → validate ─(입력이 틀림)→ END  [FAILED]
#:              │
#:              ▼
#:           extract ─(재시도 뒤에도 실패)→ END  [FAILED]
#:              │
#:              ▼
#:         check_rules → END  [PLANNED]   ← 1단계는 여기까지. 초안이 완성된 상태
#:
#: 뒤 단계에서 check_rules 다음에 노드가 붙는다:
#:   승인 요청(멈춤) → 등록 → 결과 조회 / 되돌리기   (설계 문서 ① 5절의 전체 그림)
#: 그때도 앞의 세 노드는 그대로다. 평가 실행은 초안에서 끝나므로 뒤 노드를 타지 않는다.
#:
#: LangGraph 의 기본 셋만 기억하면 이 파일이 읽힌다.
#:   상태(State) : 노드들이 돌려 가며 읽고 쓰는 dict
#:   노드        : 상태를 받아 "바꿀 칸만" dict 로 돌려주는 함수
#:   간선        : 다음에 갈 노드. 조건부 간선은 상태를 보고 갈 곳을 고른다
#: 확인한 문서: https://langchain-ai.github.io/langgraph/concepts/low_level/
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import operator
from datetime import date
from typing import Annotated, Callable, TypedDict

from langgraph.graph import END, START, StateGraph

from . import llm
from .rules import apply_rules
from .transcript import Meeting, Utterance


class State(TypedDict, total=False):
    """그래프 상태. 실행 하나(run)의 모든 것."""

    #: total=False : 모든 키가 선택이다. 처음에는 재료만 있고, 노드를 지날수록 칸이 채워진다.
    #: ── 문(평가 실행기 · 나중에는 Slack)이 채워서 넣는 재료 ──
    meeting: Meeting
    utterances: list[Utterance]
    absent_recipients: list[str]
    #: ── 노드가 채우는 칸 ──
    #: 실행 상태. 팀 규약 C7 의 11개 이름만 쓴다 (RECEIVED, VALIDATED, PLANNED, … FAILED).
    status: str
    #: LLM 출력 원본 (schemas.Extraction 을 dict 로 바꾼 것). 줄 번호와 due_phrase 가 들어 있다.
    extraction: dict | None
    #: 규칙 검사를 지난 팀 형식 초안. 결과 파일의 action_items · decisions · open_items 가 된다.
    draft: dict | None
    #: 코드가 바꾼 것 (rules.py). 승인 화면의 "자동으로 바꾼 것".
    auto_changes: list[dict]
    #: 응답에 적혀 온 모델 이름.
    model_version: str | None
    #: Annotated[list, operator.add] 는 "이 칸은 덮어쓰지 말고 이어 붙여라" 는 표시다(리듀서).
    #: 노드가 {"errors": ["새 오류"]} 를 돌려주면 기존 목록 뒤에 붙는다.
    #: 표시가 없는 칸은 노드가 돌려준 값으로 덮어쓴다.
    usage: Annotated[list[dict], operator.add]
    errors: Annotated[list[str], operator.add]


def validate(state: State) -> dict:
    """입력이 쓸 만한지 본다. 틀리면 LLM 을 부르지 않고 FAILED 로 끝낸다."""
    #: 발제 시험 T3 의 앞부분: "잘못된 입력 → 검증 → 안전 종료".
    #: LLM 을 부르기 전에 거르면 돈도 시간도 쓰지 않는다.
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
    #: RECEIVED(받음) → VALIDATED(확인됨). 서비스에서는 이 전이가 "[접수] 누름 + Drive 보관" 이다.
    return {"status": "VALIDATED"}


def make_extract_node(llm_extract: Callable[..., llm.LLMResult]) -> Callable[[State], dict]:
    """extract 노드를 만든다. LLM 을 부르는 함수를 밖에서 받는다."""
    #: 함수를 만드는 함수(클로저)로 둔 이유: 시험에서 진짜 LLM 대신 가짜 함수를 끼우려고.
    #: build_graph(llm_extract=가짜) 로 부르면 그래프 전체를 API 호출 없이 돌릴 수 있다 (tests/test_graph.py).
    def extract(state: State) -> dict:
        result = llm_extract(state["meeting"], state["utterances"], state.get("absent_recipients", []))
        update = {"usage": result.usage, "errors": result.errors, "model_version": result.model_version}
        if result.extraction is None:
            #: 재시도를 다 쓰고도 쓸 만한 출력을 못 받았다. 밖에 쓴 것이 없으니 되돌릴 것도 없다.
            return {**update, "status": "FAILED", "extraction": None}
        return {**update, "extraction": result.extraction}

    return extract


def check_rules(state: State) -> dict:
    """규칙 검사를 돌려 초안을 만든다. 여기까지 오면 PLANNED 다."""
    draft, changes = apply_rules(state["extraction"], state["meeting"], state["utterances"], state.get("absent_recipients", []))
    #: VALIDATED → PLANNED. "무엇을 등록할지" 가 정해진 상태다.
    #: 이 초안을 그대로 얼려 둔다. 사람이 승인 화면에서 고치더라도 팀 결과 파일은 고치기 전의 이 초안이다.
    return {"draft": draft, "auto_changes": changes, "status": "PLANNED"}


def _failed(state: State) -> bool:
    return state.get("status") == "FAILED"


def build_graph(llm_extract: Callable[..., llm.LLMResult] = llm.extract):
    """그래프를 조립해 실행할 수 있는 모양으로 돌려준다."""
    builder = StateGraph(State)
    builder.add_node("validate", validate)
    builder.add_node("extract", make_extract_node(llm_extract))
    builder.add_node("check_rules", check_rules)

    builder.add_edge(START, "validate")
    #: 조건부 간선: 노드가 끝난 뒤 함수를 불러 다음 갈 곳을 정한다.
    #: 람다가 돌려주는 글자가 곧 다음 노드 이름이다. 세 번째 인자는 "갈 수 있는 곳" 의 목록으로,
    #: 그래프 그림을 그릴 때와 오타를 잡을 때 쓰인다.
    builder.add_conditional_edges("validate", lambda s: END if _failed(s) else "extract", [END, "extract"])
    builder.add_conditional_edges("extract", lambda s: END if _failed(s) else "check_rules", [END, "check_rules"])
    builder.add_edge("check_rules", END)
    #: compile() 에 체크포인터를 주지 않았다. 1단계는 한 번에 끝까지 가므로 멈췄다 이어 갈 일이 없다.
    #: 승인 대기를 붙이는 단계에서 여기에 checkpointer 가 들어온다.
    return builder.compile()
