from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from hyeongu.core.config import settings
from hyeongu.workflow.nodes import (
    clean_node,
    execute_node,
    extract_node,
    fail_node,
    load_node,
    reject_node,
    route_approval,
    route_check,
    route_extract,
    verify_node,
    wait_approval_node,
)
from hyeongu.workflow.state import InputState, State


def build_graph():
    g = StateGraph(State, input_schema=InputState)

    g.add_node("load", load_node)
    g.add_node(node="extract", action=extract_node)
    g.add_node(node="verify", action=verify_node)
    g.add_node(node="execute", action=execute_node)
    g.add_node(node="reject", action=reject_node)
    g.add_node(node="wait_approval", action=wait_approval_node)
    g.add_node("fail", fail_node)
    g.add_node("clean", clean_node)

    g.add_edge(START, "load")
    g.add_edge("load", "extract")
    g.add_conditional_edges("extract", route_extract, ["clean", "extract", "fail"])
    g.add_edge("clean", "verify")
    g.add_conditional_edges(
        "verify", route_check, path_map=["extract", "wait_approval", "fail"]
    )
    g.add_conditional_edges("wait_approval", route_approval, ["execute", "reject"])
    g.add_edge("execute", END)
    g.add_edge("reject", END)
    g.add_edge("fail", END)

    return g.compile(checkpointer=InMemorySaver())


if __name__ == "__main__":
    graph = build_graph()

    for decision in ("approve", "reject"):
        print(f"=== {decision} ===")
        config: RunnableConfig = {
            "configurable": {"thread_id": decision},
            "recursion_limit": settings.recursion_limit,
        }
        paused = graph.invoke({"meeting_id": "P2"}, config=config)

        if "__interrupt__" not in paused:
            print("결과 : ", paused["status"], paused["error"])
            continue

        print("멈춤 : ", paused["__interrupt__"][0].value)
        final = graph.invoke(Command(resume={"decision": decision}), config=config)

        print("결과 : ", final["status"])
