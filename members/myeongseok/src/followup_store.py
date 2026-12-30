"""등록된 업무의 확인·이의·승인자 변경과 영속 실행 대기열."""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any
from uuid import uuid4

from .review_store import Reviews


class Followups:
    def __init__(self, reviews: Reviews, admin: str):
        self.reviews, self.store, self.admin = reviews, reviews.store, admin
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tracked_tasks(
                    id TEXT PRIMARY KEY, approval TEXT NOT NULL, intake TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1, item TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'REGISTERED', reason TEXT NOT NULL DEFAULT '',
                    notion_id TEXT NOT NULL, calendar_id TEXT, busy INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS task_forms(
                    nonce TEXT PRIMARY KEY, task TEXT NOT NULL, actor TEXT NOT NULL,
                    version INTEGER NOT NULL, view_id TEXT, consumed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS task_changes(
                    id TEXT PRIMARY KEY, task TEXT NOT NULL, before TEXT NOT NULL, after TEXT NOT NULL,
                    target TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'QUEUED',
                    attempts INTEGER NOT NULL DEFAULT 0, lease REAL NOT NULL DEFAULT 0,
                    due REAL NOT NULL DEFAULT 0, last_error TEXT, new_calendar TEXT,
                    phase TEXT NOT NULL DEFAULT 'START');
            """)

    def seed(self) -> None:
        with self.store.connect() as db:
            rows = db.execute("""SELECT o.*,b.intake FROM registration_ops o
                JOIN registration_batches b ON b.approval=o.approval
                WHERE b.status='SUCCEEDED' AND o.status='DONE' AND o.service='notion'""").fetchall()
            for row in rows:
                item = json.loads(row["item"])
                if item["kind"] != "action_items":
                    continue
                calendar = db.execute(
                    "SELECT remote_id FROM registration_ops WHERE approval=? AND service='calendar' AND item=? AND status='DONE'",
                    (row["approval"], row["item"]),
                ).fetchone()
                db.execute(
                    "INSERT OR IGNORE INTO tracked_tasks(id,approval,intake,item,notion_id,calendar_id) VALUES(?,?,?,?,?,?)",
                    (
                        item["key"],
                        row["approval"],
                        row["intake"],
                        row["item"],
                        row["remote_id"],
                        calendar[0] if calendar else None,
                    ),
                )

    def get(self, identity: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM tracked_tasks WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("등록된 업무가 없습니다.")
        return {**dict(row), "item": json.loads(row["item"])}

    def tasks(self, approval: str, owner: str | None, actor: str) -> list[dict[str, Any]]:
        if actor != self.admin:
            raise PermissionError("현재는 관리자 본인의 후속 관리 테스트만 허용합니다.")
        self.seed()
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT id FROM tracked_tasks WHERE approval=? ORDER BY rowid", (approval,)
            ).fetchall()
        return [
            task
            for row in rows
            if (task := self.get(row[0])) and (owner is None or task["item"]["owner"] == owner)
        ]

    def open_form(self, identity: str, actor: str, version: int) -> tuple[str, dict[str, Any]]:
        if actor != self.admin:
            raise PermissionError("본인 테스트만 허용합니다.")
        task = self.get(identity)
        if task["busy"] or task["version"] != version:
            raise ValueError("처리 중이거나 오래된 화면입니다.")
        nonce = uuid4().hex
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO task_forms(nonce,task,actor,version) VALUES(?,?,?,?)",
                (nonce, identity, actor, version),
            )
        return nonce, task

    def bind(self, nonce: str, view: str, actor: str) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE task_forms SET view_id=? WHERE nonce=? AND actor=? AND view_id IS NULL",
                (view, nonce, actor),
            )

    def submit(
        self,
        nonce: str,
        view: str,
        actor: str,
        choice: str,
        reason: str = "",
        text: str | None = None,
        owner: str | None = None,
        due: str | None = None,
    ) -> str:
        if actor != self.admin:
            raise PermissionError("현재는 본인 테스트만 허용합니다.")
        with self.store.connect() as db:
            form = db.execute(
                "SELECT * FROM task_forms WHERE nonce=? AND actor=? AND view_id=?",
                (nonce, actor, view),
            ).fetchone()
        if form is None:
            raise PermissionError("이 사용자에게 발급한 입력창이 아닙니다.")
        task = self.get(form["task"])
        if form["consumed"]:
            return task["id"]
        allowed = {"ack", "object", "complete", "keep", "change", "cancel"}
        if choice not in allowed or task["state"] in {"CANCELLED", "COMPLETED"}:
            raise ValueError("허용되지 않는 업무 처리입니다.")
        if task["state"] == "UNDER_REVIEW" and choice in {"ack", "complete"}:
            raise ValueError("이의 검토가 끝난 뒤 확인·완료할 수 있습니다.")
        if choice in {"keep", "change", "cancel"}:
            self.reviews.require_approver(task["intake"], actor)
        if choice == "keep" and task["state"] != "UNDER_REVIEW":
            raise ValueError("이의 검토 중인 업무만 유지 결정할 수 있습니다.")
        if choice in {"object", "change", "cancel"} and not reason.strip():
            raise ValueError("이의 또는 변경 이유가 필요합니다.")
        if len(reason) > 500:
            raise ValueError("이유는 500자 이하로 입력해 주세요.")
        changed = dict(task["item"])
        if choice == "change":
            roster = {p["user_id"]: p for p in self.reviews.jobs.archives.intakes.members()}
            if owner not in roster or not text or not text.strip() or len(text) > 1000:
                raise ValueError("연결된 담당자와 업무 내용이 필요합니다.")
            details = json.loads(self.reviews.jobs.archives.intakes.get(task["intake"])["details"])
            if due and date.fromisoformat(due) < date.fromisoformat(details["date"]):
                raise ValueError("기한은 회의 날짜보다 빠를 수 없습니다.")
            changed.update(
                text=text.strip(), owner=owner, owner_name=roster[owner]["name"], due=due
            )
        state = {
            "ack": "ACKNOWLEDGED",
            "object": "UNDER_REVIEW",
            "complete": "COMPLETED",
            "keep": "REGISTERED",
            "change": "REGISTERED",
            "cancel": "CANCELLED",
        }[choice]
        after = {**task, "item": changed, "state": state, "reason": reason.strip()}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM tracked_tasks WHERE id=?", (task["id"],)).fetchone()
            consumed = db.execute(
                "SELECT consumed FROM task_forms WHERE nonce=?", (nonce,)
            ).fetchone()[0]
            if consumed:
                return task["id"]
            if current["version"] != form["version"] or current["busy"]:
                raise ValueError("다른 화면에서 변경됐습니다. 최신 업무를 다시 열어 주세요.")
            if choice in {"keep", "change", "cancel"}:
                self.reviews.check_actor(db, task["intake"], actor)
            target = db.execute(
                "SELECT target FROM registration_batches WHERE approval=?", (task["approval"],)
            ).fetchone()[0]
            db.execute(
                "INSERT INTO task_changes(id,task,before,after,target) VALUES(?,?,?,?,?)",
                (
                    uuid4().hex,
                    task["id"],
                    json.dumps(task, ensure_ascii=False),
                    json.dumps(after, ensure_ascii=False),
                    target,
                ),
            )
            db.execute(
                "UPDATE tracked_tasks SET busy=1,version=version+1 WHERE id=?", (task["id"],)
            )
            db.execute("UPDATE task_forms SET consumed=1 WHERE nonce=?", (nonce,))
            self.store.log(db, "TASK_" + choice.upper() + "_APPROVED", task["id"], actor)
        return task["id"]

    def claim(self) -> dict[str, Any] | None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE task_changes SET status='MANUAL_REQUIRED',last_error='LeaseExpired' WHERE status='RUNNING' AND lease<=? AND attempts>=4",
                (time.time(),),
            )
            row = db.execute(
                "SELECT * FROM task_changes WHERE status IN ('QUEUED','RETRY','RUNNING') AND lease<=? AND due<=? AND attempts<4 ORDER BY rowid LIMIT 1",
                (time.time(), time.time()),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE task_changes SET status='RUNNING',attempts=attempts+1,lease=? WHERE id=?",
                (time.time() + 180, row["id"]),
            )
            result = dict(row)
        return {
            **result,
            "attempts": result["attempts"] + 1,
            "before": json.loads(result["before"]),
            "after": json.loads(result["after"]),
        }

    def finish(self, row: dict[str, Any], status: str, error: str | None = None) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if status == "SUCCEEDED":
                task = row["after"]
                db.execute(
                    "UPDATE tracked_tasks SET item=?,state=?,reason=?,calendar_id=?,busy=0 WHERE id=?",
                    (
                        json.dumps(task["item"], ensure_ascii=False),
                        task["state"],
                        task["reason"],
                        task["calendar_id"],
                        row["task"],
                    ),
                )
            elif status == "COMPENSATED":
                db.execute("UPDATE tracked_tasks SET busy=0 WHERE id=?", (row["task"],))
            db.execute(
                "UPDATE task_changes SET status=?,last_error=?,lease=0 WHERE id=?",
                (status, error, row["id"]),
            )
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='test_dm_outbox'").fetchone():
                old, new = row["before"], row["after"]
                text = (
                    "[Dispatch 후속 관리 테스트 · 본인에게만 전송]\n처리 결과: "
                    + status
                    + "\n기존 담당자: "
                    + (old["item"].get("owner_name") or "미정")
                    + "\n변경 담당자: "
                    + (new["item"].get("owner_name") or "미정")
                    + "\n"
                    + new["item"]["text"]
                    + "\n기한: "
                    + (new["item"].get("due") or "미정")
                    + "\n상태: "
                    + (new["state"] if status == "SUCCEEDED" else old["state"])
                    + "\n실제 팀원에게는 전송하지 않았습니다."
                )
                db.execute(
                    "INSERT OR IGNORE INTO test_dm_outbox(approval,part,owner,recipient,text) VALUES(?,0,?,?,?)",
                    ("change:" + row["id"], new["item"]["owner"], self.admin, text),
                )
            self.store.log(db, "TASK_CHANGE_" + status, row["id"])
