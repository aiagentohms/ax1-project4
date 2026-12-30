"""프로세스를 재시작해도 재개할 수 있는 로컬 승인 그래프."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .control import Store


class ApprovalState(TypedDict, total=False):
    approval_id: str
    status: str


class Approvals:
    def __init__(self, store: Store, checkpoint_path: Path):
        self.store = store
        self.path = checkpoint_path
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def graph(self) -> Iterator[Any]:
        def review(state: ApprovalState) -> dict[str, str]:
            row = self.store.approval(state["approval_id"])
            # 재개할 때 노드 처음부터 실행되므로 interrupt 앞에서는 조회만 합니다.
            answer = interrupt(
                {
                    "approval_id": row["id"],
                    "approver": row["approver"],
                    "version": row["version"],
                    "payload": row["payload"],
                }
            )
            status = self.store.decide(
                row["id"], answer["actor"], answer["version"], answer["decision"]
            )
            return {"status": status}

        # 공식 문서: https://docs.langchain.com/oss/python/langgraph/interrupts
        # https://docs.langchain.com/oss/python/langgraph/persistence
        # SQLite는 로컬 개발용이며 외부 반영 워커는 아직 연결하지 않았습니다.
        with SqliteSaver.from_conn_string(str(self.path)) as saver:
            builder = StateGraph(ApprovalState)
            builder.add_node("review", review)
            builder.add_edge(START, "review")
            builder.add_edge("review", END)
            yield builder.compile(checkpointer=saver)

    def start(self, approval_id: str) -> dict[str, Any]:
        row = self.store.approval(approval_id)
        config = {"configurable": {"thread_id": approval_id}}
        with self.graph() as graph:
            saved = graph.get_state(config)
            if saved.values:
                return dict(saved.values)
            if row["status"] != "PENDING":
                raise ValueError("이미 결정된 요청은 새로 시작할 수 없습니다.")
            return graph.invoke({"approval_id": approval_id, "status": "WAITING_APPROVAL"}, config)

    def resume(
        self, approval_id: str, actor: str, version: int, decision: Literal["approve", "reject"]
    ) -> dict[str, Any]:
        row = self.store.approval(approval_id)
        if decision not in {"approve", "reject"}:
            raise ValueError("승인 또는 거절만 가능합니다.")
        if row["approver"] != actor or row["version"] != version:
            raise PermissionError("승인자 또는 요청 버전이 일치하지 않습니다.")
        desired = "APPROVED" if decision == "approve" else "REJECTED"
        if row["status"] not in {"PENDING", desired}:
            raise ValueError("이미 다른 결정으로 처리했습니다.")
        config = {"configurable": {"thread_id": approval_id}}
        with self.graph() as graph:
            saved = graph.get_state(config)
            if not saved.values:
                raise ValueError("먼저 승인 대기를 시작해 주세요.")
            if not saved.tasks:
                return dict(saved.values)
            return graph.invoke(
                Command(resume={"actor": actor, "version": version, "decision": decision}), config
            )
