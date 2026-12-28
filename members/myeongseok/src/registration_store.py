"""새 최종 승인에서만 생성되는 외부 실행·보상 장부."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import date
from typing import Any

from .control import Store


def plan(approval: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    operations = []
    seen = set()
    for entry in payload["registration_items"]:
        if entry.get("disposition") != "REGISTER" or entry["position"] in seen:
            raise ValueError("중복 또는 미승인 항목입니다.")
        seen.add(entry["position"])
        kind = entry["kind"]
        if kind not in {"action_items", "decisions", "open_items"}:
            raise ValueError("지원하지 않는 항목 종류입니다.")
        edit = entry["edited"]
        if not edit["text"].strip() or len(edit["text"]) > 1000:
            raise ValueError("항목 내용이 올바르지 않습니다.")
        if kind == "action_items" and not edit.get("owner"):
            raise ValueError("업무 담당자가 필요합니다.")
        if edit.get("due"):
            date.fromisoformat(edit["due"])
        item = {
            "key": hashlib.sha256(f"dispatch:{approval}:{entry['position']}".encode()).hexdigest(),
            "intake": payload["intake"],
            "kind": kind,
            "kind_label": {"action_items": "할 일", "decisions": "결정", "open_items": "미결"}[
                kind
            ],
            "text": edit["text"],
            "owner": edit.get("owner"),
            "owner_name": edit.get("owner_name"),
            "due": edit.get("due"),
            "evidence": entry["original"]["evidence"],
        }
        operations.append({"service": "notion", "item": item})
        if kind == "action_items" and item["due"]:
            operations.append({"service": "calendar", "item": item})
    return operations


class Registrations:
    def __init__(self, store: Store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS registration_batches (
                    approval TEXT PRIMARY KEY, intake TEXT NOT NULL, target TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'WAITING_APPROVAL', attempts INTEGER NOT NULL DEFAULT 0,
                    undo_attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                    lease REAL NOT NULL DEFAULT 0, last_error TEXT,
                    notified INTEGER NOT NULL DEFAULT 0, notice_attempts INTEGER NOT NULL DEFAULT 0,
                    notice_due REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS registration_ops (
                    approval TEXT NOT NULL, sequence INTEGER NOT NULL, service TEXT NOT NULL,
                    item TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', remote_id TEXT,
                    PRIMARY KEY(approval,sequence)
                );
            """)

    def enqueue(
        self, db: Any, approval: str, payload: dict[str, Any], target: dict[str, str]
    ) -> None:
        # 과거 승인을 검색해 넣지 않습니다. 새 최종 제출과 같은 트랜잭션에서만 호출합니다.
        operations = plan(approval, payload)
        db.execute(
            "INSERT INTO registration_batches(approval,intake,target) VALUES(?,?,?)",
            (approval, payload["intake"], json.dumps(target, sort_keys=True)),
        )
        for sequence, operation in enumerate(operations):
            db.execute(
                "INSERT INTO registration_ops(approval,sequence,service,item) VALUES(?,?,?,?)",
                (
                    approval,
                    sequence,
                    operation["service"],
                    json.dumps(operation["item"], ensure_ascii=False),
                ),
            )
        self.store.log(db, "REGISTRATION_CONSENT_SAVED", approval)

    def get(self, approval: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute(
                "SELECT * FROM registration_batches WHERE approval=?", (approval,)
            ).fetchone()
        if row is None:
            raise ValueError("외부 등록 요청이 없습니다.")
        return dict(row)

    def operations(self, approval: str, reverse: bool = False) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM registration_ops WHERE approval=? ORDER BY sequence "
                + ("DESC" if reverse else "ASC"),
                (approval,),
            ).fetchall()
        return [{**dict(row), "item": json.loads(row["item"])} for row in rows]

    def claim(self) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE registration_batches SET status='READY'
                WHERE status='WAITING_APPROVAL' AND approval IN (SELECT id FROM approvals WHERE status='APPROVED')""")
            db.execute(
                """UPDATE registration_batches SET status='MANUAL_REQUIRED',last_error='LeaseExpired'
                WHERE lease<=? AND ((status='RUNNING' AND attempts>=4) OR (status='COMPENSATING' AND undo_attempts>=4))""",
                (now,),
            )
            row = db.execute(
                """SELECT b.* FROM registration_batches b JOIN approvals a ON a.id=b.approval
                WHERE a.status='APPROVED' AND b.due<=? AND b.lease<=? AND
                ((b.status IN ('READY','RETRY','RUNNING') AND b.attempts<4)
                 OR (b.status='COMPENSATING' AND b.undo_attempts<4)) LIMIT 1""",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            compensation = row["status"] == "COMPENSATING"
            field = "undo_attempts" if compensation else "attempts"
            status = "COMPENSATING" if compensation else "RUNNING"
            db.execute(
                f"UPDATE registration_batches SET status=?,{field}={field}+1,lease=? WHERE approval=?",
                (status, now + 300, row["approval"]),
            )
        return self.get(row["approval"])

    def op_state(
        self, approval: str, sequence: int, status: str, remote: str | None = None
    ) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE registration_ops SET status=?,remote_id=COALESCE(?,remote_id) WHERE approval=? AND sequence=?",
                (status, remote, approval, sequence),
            )

    def touch(self, approval: str) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE registration_batches SET lease=? WHERE approval=? AND status IN ('RUNNING','COMPENSATING')",
                (time.time() + 300, approval),
            )

    def finish(self, approval: str, status: str, error: str | None = None) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM registration_batches WHERE approval=?", (approval,)
            ).fetchone()
            db.execute(
                "UPDATE registration_batches SET status=?,last_error=?,lease=0 WHERE approval=?",
                (status, error, approval),
            )
            if status in {"SUCCEEDED", "COMPENSATED", "MANUAL_REQUIRED"}:
                db.execute("UPDATE slack_intakes SET status=? WHERE id=?", (status, row["intake"]))
                db.execute(
                    "UPDATE live_extractions SET status=? WHERE intake=?", (status, row["intake"])
                )
            self.store.log(db, "REGISTRATION_" + status, approval)

    def retry(self, approval: str, status: str, error: str, number: int) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE registration_batches SET status=?,last_error=?,due=?,lease=0 WHERE approval=?",
                (status, error, time.time() + 30 * 2 ** (number - 1), approval),
            )

    def claim_notice(self) -> dict[str, Any] | None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM registration_batches WHERE status IN ('SUCCEEDED','COMPENSATED','MANUAL_REQUIRED') AND notified=0 AND notice_attempts<4 AND notice_due<=? LIMIT 1",
                (time.time(),),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE registration_batches SET notice_attempts=notice_attempts+1,notice_due=? WHERE approval=?",
                (time.time() + 30 * 2 ** row["notice_attempts"], row["approval"]),
            )
        return dict(row)

    def notice_done(self, approval: str) -> None:
        with self.store.connect() as db:
            db.execute("UPDATE registration_batches SET notified=1 WHERE approval=?", (approval,))
