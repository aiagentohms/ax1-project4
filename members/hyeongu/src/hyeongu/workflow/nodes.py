from langgraph.types import interrupt

from hyeongu.evaluation.loader import load_meeting
from hyeongu.extraction.llm import extract_with_llm
from hyeongu.extraction.verifier import verify
from hyeongu.workflow.state import State


def load_node(state: State) -> dict:
    meeting = load_meeting(state["meeting_id"])

    return {"meeting": meeting}


def extract_node(state: State) -> dict:
    extraction = extract_with_llm(state["meeting"])

    return {"extraction": extraction}


def verify_node(state: State) -> dict:
    verify(state["extraction"], state["meeting"])

    return {}


def wait_approval_node(state: State) -> dict:
    answer = interrupt(
        {"tasks": [item.task for item in state["extraction"].action_items]}
    )

    return {"decision": answer["decision"]}


def execute_node(state: State) -> dict:
    print("[Notion] 여기서 노션 연결")
    return {"status": "SUCCEEDED"}


def reject_node(state: State) -> dict:
    return {"status": "REJECTED"}


def route_approval(state: State) -> str:
    return "execute" if state["decision"] == "approve" else "reject"
