import time

from langgraph.types import interrupt

from hyeongu.core.config import settings
from hyeongu.core.usage import as_invalid
from hyeongu.evaluation.loader import load_meeting
from hyeongu.extraction.cleaner import clean
from hyeongu.extraction.llm import ExtractionError, extract_with_llm
from hyeongu.extraction.verifier import VerificationError, verify
from hyeongu.workflow.state import State


# 텍스트 -> 미팅 객체
def load_node(state: State) -> dict:
    meeting = load_meeting(state["meeting_id"])

    return {"meeting": meeting}


# 미팅 객체 -> 추출 객체
def extract_node(state: State) -> dict:
    attempts = state.get("attempts", 0) + 1
    calls = state.get("calls", [])
    if attempts > 1:
        time.sleep(2 ** (attempts - 1))  # 2초, 4초

    try:
        extraction, call = extract_with_llm(state["meeting"], attempts)
    except ExtractionError as e:
        return {
            "error": str(e),
            "retryable": e.retryable,
            "attempts": attempts,
            "calls": [*calls, e.call],
        }

    return {
        "extraction": extraction,
        "error": None,
        "attempts": attempts,
        "calls": [*calls, call],
    }


# 추출 형식 검증
def verify_node(state: State) -> dict:
    try:
        verify(state["extraction"], state["meeting"])
    except VerificationError as e:
        *previous, last = state["calls"]
        return {
            "error": str(e),
            "retryable": True,
            "calls": [*previous, as_invalid(last)],
        }

    return {"error": None}


# 사용자의 승인을 기다리는 노드
def wait_approval_node(state: State) -> dict:
    answer = interrupt(
        {"tasks": [item.task for item in state["extraction"].action_items]}
    )

    return {"decision": answer["decision"]}


# 사용자가 확정시 실행
def execute_node(state: State) -> dict:
    print("[Notion] 여기서 노션 연결")

    return {"status": "SUCCEEDED"}


# 사용자가 취소시 실행
def reject_node(state: State) -> dict:
    return {"status": "REJECTED"}


# 사용자 선택에 따른 노드 분기 함수
def route_approval(state: State) -> str:
    return "execute" if state["decision"] == "approve" else "reject"


# LLM 호출 실패시 호출
def fail_node(state: State) -> dict:
    return {"status": "FAILED"}


# LLM 호출 성공 여부 분기 함수
def route_check(state: State) -> str:
    if state["error"] is None:
        return "wait_approval"
    if state["retryable"] and state["attempts"] < settings.max_attempts:
        return "extract"

    return "fail"


# 추출 뒤 분기 함수
def route_extract(state: State) -> str:
    if state["error"] is None:
        return "clean"
    if state["retryable"] and state["attempts"] < settings.max_attempts:
        return "extract"

    return "fail"


# LLM이 놓친 항목 직접 거르기
def clean_node(state: State) -> dict:
    clean_extraction = clean(state["extraction"], state["meeting"])

    return {"extraction": clean_extraction}
