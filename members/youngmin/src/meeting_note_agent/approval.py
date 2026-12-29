from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Callable

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import audit, config, llm, papers
from .graph import build_graph
from .registration import Refused, Registrar, Tool, Unclear, audited, outcome, revised
from .store import Store
from .transcript import Meeting, Utterance


class ApprovalService:
    def __init__(
        self,
        tools: dict[str, Tool],
        db_path: Path = config.DB_PATH,
        llm_extract: Callable[..., llm.LLMResult] = llm.extract,
        archive: Callable[..., str] | None = None,
    ):
        self.archive = archive
        self.store = Store(db_path)
        self.store.note = audit.Audit(audit.path_for(db_path)).add
    
        saver = SqliteSaver(sqlite3.connect(db_path, check_same_thread=False, timeout=10))
        self.registrar = Registrar(self.store, tools)
        self.graph = build_graph(llm_extract, registrar=self.registrar, checkpointer=saver)

    def start(self, meeting: Meeting, utterances: list[Utterance], approver: str, absent_recipients: list[str] | None = None) -> dict:
        """회의를 넣고 승인 대기(또는 FAILED)까지 돌린다. 실행 정보를 돌려준다."""
        material = {"meeting": meeting, "utterances": utterances, "absent_recipients": absent_recipients or []}
        run_id = self.store.create_run(meeting["meeting_id"], approver, material)
        self.proceed(run_id)
        return self.store.get_run(run_id)

    def decide(self, run_id: str, user: str, action: str, version: str, reason: str | None = None) -> str:
        """누름 하나를 처리한다. action 은 approve / reject. 결과는 store.press 의 네 가지."""
        result = self.store.press(run_id, user, action, version, reason=reason)
        if result == "applied":
            self.proceed(run_id)
        return result

    def review(self, run_id: str) -> dict:
        """승인 화면에 필요한 그래프 상태: 회의 정보, 자동으로 바꾼 것, 불참 수신자, 읽지 못한 줄 수."""
        return self.graph.get_state(self._thread(run_id)).values

    def current(self, run_id: str) -> dict:
        """review 에 등록한 뒤 고친 담당자 · 기한 · 취소까지 겹친 것. 등록이 끝난 회의의 지금 할 일은 여기서 본다."""
        return revised(run_id, self.review(run_id), self.store.changes(run_id))

    def recover(self) -> list[str]:
        """꺼져서 멈춘 실행을 잇는다. 이은 실행 ID 들을 돌려준다."""
        
        done = []
        for run_id in self.store.unfinished():
            try:
                self.proceed(run_id)
                done.append(run_id)
            except Exception:
                logging.exception("실행 %s 을 잇지 못함", run_id)
        return done

    def proceed(self, run_id: str) -> None:
        """체크포인트를 보고 멈춘 자리에서 잇는다. 아직 시작하지 않았으면 처음부터 돌린다."""
        snapshot = self.graph.get_state(self._thread(run_id))
        run = self.store.get_run(run_id)
        if not snapshot.values:
            
            if problem := self._archive(run):
                self.store.transition(run_id, "VALIDATED", "FAILED", reason=problem)
                return
            self._run_graph(run_id, {**json.loads(run["material"]), "usage": [], "errors": []})
        elif snapshot.interrupts and run["decision"]:
          
            edited = run["draft_version"] != snapshot.values["draft_version"]
            answer = {"decision": run["decision"], "approver": run["approver"], "decided_at": run["decided_at"], "edited": edited}
            if edited:
               
                answer["draft"] = self.store.get_draft(run_id, run["draft_version"])
            self._run_graph(run_id, Command(resume=answer))
        elif snapshot.next and not snapshot.interrupts:
            
            self._run_graph(run_id, None)
        else:
           
            self._sync(run_id)

    def _archive(self, run: dict) -> str | None:
        """접수한 파일의 원본을 보관한다. 못 했으면 사람에게 보일 까닭을 돌려준다."""
        intake = self.store.get_intake(run["run_id"])
        
        if not (self.archive and intake):
            return None
        meeting = json.loads(run["material"])["meeting"]
        #: 녹음에서 온 회의의 원본은 받아쓴 글이 아니라 이 컴퓨터에 받아 둔 녹음이다.
        rec = self.store.recording(run["run_id"])
        original = Path(rec["path"]) if rec else intake["content"]
        try:
            file_id = audited(self.store.note, run["run_id"], "drive", "archive", self.archive, run["meeting_key"], "original", meeting, original, Path(intake["file_name"]).suffix.lower())
            self.store.save_archive(run["run_id"], file_id)
        except (Refused, Unclear) as e:
            return f"Drive 에 원본을 보관하지 못함 ({e})"
        return None

    def file_papers(self, run_id: str, link: str | None = None) -> str | None:
        """등록이 끝난 회의의 전사본과 회의록을 Drive 에 넣는다. 못 넣었으면 까닭을 돌려준다. 등록은 그대로 둔다 (D-060)."""
        run, intake = self.store.get_run(run_id), self.store.get_intake(run_id)
        if not (self.archive and intake) or run["decision"] != "approve":
            return None
        state = self.review(run_id)
        #: 알림만 확인되지 않은 회의도 등록은 끝난 것이다 (D-045).
        if run["status"] != "SUCCEEDED" and not outcome(run_id, state, self.store.ledger(run_id))["untold"]:
            return None
        meeting = state["meeting"]
        try:
            #: 이미 넣은 것은 Drive 에서 찾아 그대로 둔다. 넣다가 꺼졌다 켜도 둘이 되지 않는다.
            for kind, text in {
                "transcript": papers.transcript_md(meeting, state["utterances"]),
                "minutes": papers.minutes_md(meeting, state["draft"], run["decided_at"], link),
            }.items():
                audited(self.store.note, run_id, "drive", "archive", self.archive, run["meeting_key"], kind, meeting, text)
        except (Refused, Unclear) as e:
            return str(e)
        except Exception:
            #: 등록은 이미 끝났다. 덤인 파일 때문에 "등록했습니다" 를 알리지 못하면 안 된다.
            logging.exception("전사본과 회의록을 넣다 오류 %s", run_id)
            return "알 수 없는 오류"
        return None

    def _run_graph(self, run_id: str, graph_input) -> None:
        self.graph.invoke(graph_input, self._thread(run_id), durability="sync")
        self._sync(run_id)

    def _sync(self, run_id: str) -> None:
        """그래프가 멈추거나 끝난 자리의 상태를 저장소에 옮겨 적는다."""
        state = self.graph.get_state(self._thread(run_id)).values
        run = self.store.get_run(run_id)
        if state.get("draft_version") and state["draft_version"] != run["draft_version"]:
            self.store.save_draft(run_id, state["draft_version"], state["draft"])
        if state["status"] != run["status"]:
            if run["status"] == "VALIDATED":
                for n, call in enumerate(state.get("usage", []), 1):
                    self.store.note(run_id, "llm", model=call["model"], result=call["type"], attempt=n, **{k: call[k] for k in ("input_tokens", "output_tokens", "cost_usd")})
            changes = {"reason": " / ".join(state.get("errors", []))} if state["status"] in ("FAILED", "COMPENSATED", "MANUAL_REQUIRED") else {}
            self.store.transition(run_id, run["status"], state["status"], **changes)

    @staticmethod
    def _thread(run_id: str) -> dict:
        return {"configurable": {"thread_id": run_id}}
