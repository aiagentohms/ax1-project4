"""서비스 실행: 회의를 받아 승인에서 멈추고, 결정을 받아 이어 가고, 꺼졌던 실행을 잇는다."""
#: ──────────────────────────────────────────────────────────────────────
#: 2단계 읽는 순서 3/4 — approval.py
#: 그래프(graph.py)와 저장소(store.py)를 묶는 곳이다. 문(지금은 터미널, 3단계는 Slack)은 이 파일의 세 함수만 부른다.
#:   start    회의를 넣고 승인 대기까지 돌린다
#:   decide   버튼 누름을 판정하고, 받아들였으면 그래프를 잇는다
#:   recover  프로세스가 꺼져서 멈춘 실행을 잇는다
#:
#: 누가 상태를 바꾸나:
#:   사람의 결정        → 저장소가 먼저 바뀌고(조건부), 그다음 그래프를 잇는다
#:   그래프가 나아간 것 → 그래프가 멈추거나 끝난 뒤 저장소에 옮겨 적는다 (_sync)
#: 그래서 저장소의 상태는 "도는 중 · 대기 · 끝" 만 보인다. 잠깐 지나가는 VALIDATED · PLANNED 는 체크포인트에 남는다.
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import config, llm
from .graph import build_graph
from .store import Store
from .transcript import Meeting, Utterance


class ApprovalService:
    def __init__(
        self,
        register: Callable[[dict], list[dict]],
        db_path: Path = config.DB_PATH,
        llm_extract: Callable[..., llm.LLMResult] = llm.extract,
    ):
        self.store = Store(db_path)
        #: 체크포인터도 같은 파일을 쓴다. 표 이름이 달라(checkpoints, writes) 섞이지 않는다.
        #: check_same_thread=False: SqliteSaver 는 안에서 잠금을 걸고 연결 하나를 여러 스레드에서 쓴다.
        #: 확인한 문서: https://github.com/langchain-ai/langgraph/tree/main/libs/checkpoint-sqlite
        saver = SqliteSaver(sqlite3.connect(db_path, check_same_thread=False, timeout=10))
        self.graph = build_graph(llm_extract, register=register, checkpointer=saver)

    def start(self, meeting: Meeting, utterances: list[Utterance], approver: str, absent_recipients: list[str] | None = None) -> dict:
        """회의를 넣고 승인 대기(또는 FAILED)까지 돌린다. 실행 정보를 돌려준다."""
        run_id = self.store.create_run(meeting["meeting_id"], approver)
        self._run_graph(run_id, {"meeting": meeting, "utterances": utterances, "absent_recipients": absent_recipients or [], "usage": [], "errors": []})
        return self.store.get_run(run_id)

    def decide(self, run_id: str, user: str, action: str, version: str, reason: str | None = None) -> str:
        """누름 하나를 처리한다. action 은 approve / reject. 결과는 store.press 의 네 가지."""
        result = self.store.press(run_id, user, action, version, reason)
        #: applied 는 한 실행에서 딱 한 번만 나온다. 그래서 그래프를 잇는 것도 한 번뿐이다.
        if result == "applied":
            self._continue(run_id)
        return result

    def recover(self) -> list[str]:
        """꺼져서 멈춘 실행을 잇는다. 이은 실행 ID 들을 돌려준다."""
        #: 프로세스를 켤 때 한 번만 부른다. 도는 중에 부르면 지금 돌고 있는 실행을 겹쳐 돌리게 된다.
        #: ponytail: 하나가 예외를 내면 뒤의 실행은 다음에 켤 때 잇는다. 실행이 여럿 쌓이게 되면 하나씩 잡아 넘어간다.
        run_ids = self.store.unfinished()
        for run_id in run_ids:
            self._continue(run_id)
        return run_ids

    def _continue(self, run_id: str) -> None:
        """체크포인트를 보고 멈춘 자리에서 잇는다."""
        snapshot = self.graph.get_state(self._thread(run_id))
        run = self.store.get_run(run_id)
        if not snapshot.values:
            #: 실행 줄만 만들고 첫 체크포인트 전에 꺼졌다. 재료가 남아 있지 않아 이을 수 없다.
            #: 그대로 두면 같은 회의를 다시 올리지 못하므로 FAILED 로 닫는다.
            self.store.transition(run_id, run["status"], "FAILED", "시작하자마자 꺼져 재료가 남지 않음")
        elif snapshot.interrupts and run["decision"]:
            #: 승인에서 멈춰 있고 결정이 저장소에 있다. 결정을 넣어 잇는다. (정상 경로도 이 길로 온다)
            answer = {"decision": run["decision"], "approver": run["approver"], "decided_at": run["decided_at"]}
            self._run_graph(run_id, Command(resume=answer))
        elif snapshot.next and not snapshot.interrupts:
            #: 노드 사이에서 꺼졌다. 재료 없이(None) 부르면 마지막 체크포인트 다음 노드부터 돈다.
            self._run_graph(run_id, None)
        else:
            #: 그래프는 멈추거나 끝났는데 저장소에 옮겨 적기 전에 꺼졌다. 옮겨 적기만 한다.
            self._sync(run_id)

    def _run_graph(self, run_id: str, graph_input) -> None:
        #: durability="sync": 다음 노드로 가기 전에 체크포인트 쓰기를 끝낸다. 기본값("async")은 쓰면서 다음 노드를 시작해,
        #: 꺼졌을 때 마지막 저장이 빠질 수 있다. 꺼져도 이어 가는 것이 목적이라 느리더라도 이쪽을 쓴다.
        self.graph.invoke(graph_input, self._thread(run_id), durability="sync")
        self._sync(run_id)

    def _sync(self, run_id: str) -> None:
        """그래프가 멈추거나 끝난 자리의 상태를 저장소에 옮겨 적는다."""
        state = self.graph.get_state(self._thread(run_id)).values
        run = self.store.get_run(run_id)
        if state.get("draft_version") and state["draft_version"] != run["draft_version"]:
            #: 초안을 먼저 저장하고 상태를 나중에 바꾼다. 거꾸로면 "대기 중인데 볼 초안이 없는" 순간이 생긴다.
            self.store.save_draft(run_id, state["draft_version"], state["draft"])
        if state["status"] != run["status"]:
            reason = " / ".join(state.get("errors", [])) if state["status"] == "FAILED" else None
            self.store.transition(run_id, run["status"], state["status"], reason)

    @staticmethod
    def _thread(run_id: str) -> dict:
        return {"configurable": {"thread_id": run_id}}
