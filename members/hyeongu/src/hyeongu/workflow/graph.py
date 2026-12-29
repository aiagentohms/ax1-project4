from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from hyeongu.workflow.nodes import (
    apply_changes_node,
    clean_node,
    compensate_node,
    execute_node,
    extract_node,
    fail_node,
    find_changes_node,
    load_node,
    notify_node,
    reject_node,
    route_approval,
    route_check,
    route_execute,
    route_extract,
    verify_node,
    wait_approval_node,
)
from hyeongu.workflow.state import Context, InputState, State


def build_graph(checkpointer: BaseCheckpointSaver | None = None):
    """체크포인터를 넘기지 않으면 메모리에만 저장한다 (평가용 cli.py)."""
    g = StateGraph(State, input_schema=InputState, context_schema=Context)

    g.add_node("load", load_node)
    g.add_node(node="extract", action=extract_node)
    g.add_node(node="verify", action=verify_node)
    g.add_node(node="execute", action=execute_node)
    g.add_node("notify", notify_node)
    g.add_node("compensate", compensate_node)
    g.add_node(node="reject", action=reject_node)
    g.add_node(node="wait_approval", action=wait_approval_node)
    g.add_node("fail", fail_node)
    g.add_node("clean", clean_node)
    g.add_node("find_changes", find_changes_node)
    g.add_node("apply_changes", apply_changes_node)

    g.add_edge(START, "load")
    g.add_edge("load", "extract")
    g.add_conditional_edges("extract", route_extract, ["clean", "extract", "fail"])
    g.add_edge("clean", "verify")
    g.add_conditional_edges(
        "verify", route_check, path_map=["extract", "find_changes", "fail"]
    )
    g.add_edge("find_changes", "wait_approval")
    g.add_conditional_edges("wait_approval", route_approval, ["execute", "reject"])
    g.add_conditional_edges("execute", route_execute, ["apply_changes", "compensate"])
    g.add_edge("apply_changes", "notify")
    g.add_edge("compensate", END)
    g.add_edge("notify", END)
    g.add_edge("reject", END)
    g.add_edge("fail", END)

    return g.compile(checkpointer=checkpointer or InMemorySaver())
