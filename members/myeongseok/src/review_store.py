"""AI 원본을 보존하면서 사람의 항목별 수정과 최종 승인 의도를 기록합니다."""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .control import instant
from .extraction_store import ExtractionStore
from .registration_store import Registrations


class ItemEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=1000)
    disposition: Literal["REGISTER", "HOLD", "EXCLUDE"]
    owner: str | None = None
    due: date | None = None
    reason: str = Field(default="", max_length=500)

    @field_validator("text")
    @classmethod
    def strip_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("항목 내용을 입력해 주세요.")
        return value.strip()


class Reviews:
    def __init__(self, jobs: ExtractionStore, registration_target: dict[str, str] | None = None):
        self.jobs, self.store = jobs, jobs.store
        self.registration_target = registration_target
        self.registrations = Registrations(self.store)
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS human_reviews (
                    intake TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'REVIEWING', approval TEXT,
                    approved_by TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL DEFAULT 0, lease REAL NOT NULL DEFAULT 0, last_error TEXT,
                    notified INTEGER NOT NULL DEFAULT 0, notice_attempts INTEGER NOT NULL DEFAULT 0,
                    notice_due REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS human_review_items (
                    intake TEXT NOT NULL, position INTEGER NOT NULL, kind TEXT NOT NULL,
                    original TEXT NOT NULL, edited TEXT NOT NULL,
                    disposition TEXT NOT NULL DEFAULT 'PENDING', edited_by TEXT,
                    PRIMARY KEY(intake,position)
                );
                CREATE TABLE IF NOT EXISTS human_review_views (
                    nonce TEXT PRIMARY KEY, view_id TEXT NOT NULL, intake TEXT NOT NULL,
                    actor TEXT NOT NULL, version INTEGER NOT NULL, mode TEXT NOT NULL,
                    position INTEGER, consumed INTEGER NOT NULL DEFAULT 0
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(human_review_views)")}
            if "registration_target" not in columns:
                db.execute("ALTER TABLE human_review_views ADD COLUMN registration_target TEXT")
            item_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(human_review_items)")
            }
            if "locked" not in item_columns:
                db.execute(
                    "ALTER TABLE human_review_items ADD COLUMN locked INTEGER NOT NULL DEFAULT 0"
                )

    def is_approver(self, intake: str, actor: str) -> bool:
        row = self.jobs.archives.intakes.get(intake)
        details = json.loads(row["details"])
        with self.store.connect() as db:
            allowed = db.execute(
                "SELECT 1 FROM approvers WHERE project=? AND user_id=?",
                (self.jobs.archives.intakes.settings.project, actor),
            ).fetchone()
        return actor == details["approver"] and bool(allowed)

    def require_approver(self, intake: str, actor: str) -> None:
        if not self.is_approver(intake, actor):
            raise PermissionError("회의정보에서 지정한 승인자만 수정·최종 승인할 수 있습니다.")

    def check_actor(self, db: Any, intake: str, actor: str) -> None:
        row = db.execute("SELECT details FROM slack_intakes WHERE id=?", (intake,)).fetchone()
        allowed = db.execute(
            "SELECT 1 FROM approvers WHERE project=? AND user_id=?",
            (self.jobs.archives.intakes.settings.project, actor),
        ).fetchone()
        if row is None or json.loads(row["details"])["approver"] != actor or not allowed:
            raise PermissionError("현재 지정된 승인자가 아닙니다.")

    def snapshot(self, intake: str, actor: str) -> dict[str, Any]:
        job = self.jobs.can_view(intake, actor)
        result = json.loads(job["result"])
        roster = self.jobs.archives.intakes.members()
        by_name: dict[str, list[str]] = {}
        for person in roster:
            by_name.setdefault(person["name"], []).append(person["user_id"])
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            created = db.execute(
                "INSERT OR IGNORE INTO human_reviews(intake) VALUES(?)", (intake,)
            ).rowcount
            if created:
                position = 0
                for kind in ("action_items", "decisions", "open_items"):
                    for item in result["extraction"][kind]:
                        owners = by_name.get(item.get("owner"), [])
                        edited = {
                            "text": item.get("task", item.get("text")),
                            "owner": owners[0] if len(owners) == 1 else None,
                            "owner_name": item.get("owner"),
                            "due": item.get("due"),
                            "reason": "",
                        }
                        db.execute(
                            "INSERT INTO human_review_items(intake,position,kind,original,edited,disposition) VALUES(?,?,?,?,?,'REGISTER')",
                            (
                                intake,
                                position,
                                kind,
                                json.dumps(item, ensure_ascii=False),
                                json.dumps(edited, ensure_ascii=False),
                            ),
                        )
                        position += 1
                self.store.log(db, "HUMAN_REVIEW_OPENED", intake, actor)
            # 기존 검토 중 건도 사용자가 아직 선택하지 않은 항목만 새 기본값으로 전환합니다.
            # 완료된 승인과 이미 저장한 보류·제외·등록 선택은 유지합니다.
            changed = db.execute(
                """UPDATE human_review_items SET disposition='REGISTER'
                WHERE intake=? AND disposition='PENDING' AND edited_by IS NULL
                AND EXISTS(SELECT 1 FROM human_reviews WHERE intake=? AND status='REVIEWING')""",
                (intake, intake),
            ).rowcount
            if changed:
                db.execute("UPDATE human_reviews SET version=version+1 WHERE intake=?", (intake,))
                self.store.log(db, "HUMAN_REVIEW_DEFAULTS_UPDATED", intake, actor)
            review = dict(
                db.execute("SELECT * FROM human_reviews WHERE intake=?", (intake,)).fetchone()
            )
            items = [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM human_review_items WHERE intake=? ORDER BY position", (intake,)
                )
            ]
        for item in items:
            item["original"] = json.loads(item["original"])
            item["edited"] = json.loads(item["edited"])
        with self.store.connect() as db:
            execution = db.execute(
                "SELECT status FROM registration_batches WHERE approval=?", (review["approval"],)
            ).fetchone()
        return {
            **review,
            "items": items,
            "can_edit": self.is_approver(intake, actor),
            "roster": roster,
            "can_admin": actor == self.jobs.archives.intakes.settings.admin,
            "registration_target": self.registration_target,
            "execution_status": execution["status"] if execution else None,
        }

    def open_form(
        self,
        intake: str,
        actor: str,
        version: int,
        mode: Literal["item", "final"],
        view_id: str,
        position: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        self.require_approver(intake, actor)
        snapshot = self.snapshot(intake, actor)
        if snapshot["status"] != "REVIEWING" or snapshot["version"] != version:
            raise ValueError("이미 처리했거나 오래된 검토 화면입니다. 결과를 다시 열어 주세요.")
        if mode == "item" and not any(
            item["position"] == position and not item["locked"] for item in snapshot["items"]
        ):
            raise ValueError("항목이 없습니다.")
        if mode == "final" and any(item["disposition"] == "PENDING" for item in snapshot["items"]):
            raise ValueError("모든 항목의 등록 대상·보류·제외를 먼저 선택해 주세요.")
        nonce = uuid4().hex
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO human_review_views(nonce,view_id,intake,actor,version,mode,position,consumed,registration_target) VALUES(?,?,?,?,?,?,?,0,?)",
                (
                    nonce,
                    view_id,
                    intake,
                    actor,
                    version,
                    mode,
                    position,
                    json.dumps(self.registration_target, sort_keys=True)
                    if mode == "final" and self.registration_target
                    else None,
                ),
            )
        return nonce, snapshot

    @staticmethod
    def bound_view(db: Any, nonce: str, view_id: str, actor: str, mode: str) -> dict[str, Any]:
        row = db.execute("SELECT * FROM human_review_views WHERE nonce=?", (nonce,)).fetchone()
        if row is None or row["view_id"] != view_id or row["actor"] != actor or row["mode"] != mode:
            raise PermissionError("이 사용자와 입력창에 발급한 요청이 아닙니다.")
        return dict(row)

    def return_to_review(self, nonce: str, view_id: str, actor: str) -> str:
        """최종 확인을 취소하고 저장된 검토 내용을 그대로 다시 보여준다."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            form = db.execute("SELECT * FROM human_review_views WHERE nonce=?", (nonce,)).fetchone()
            if (
                form is None
                or form["view_id"] != view_id
                or form["actor"] != actor
                or form["mode"] not in {"final", "final_cancelled"}
            ):
                raise PermissionError("현재 사용자와 최종 확인 화면의 요청이 아닙니다.")
            self.check_actor(db, form["intake"], actor)
            review = db.execute(
                "SELECT status FROM human_reviews WHERE intake=?", (form["intake"],)
            ).fetchone()
            if review is None or review["status"] != "REVIEWING":
                raise ValueError("이미 최종 승인 처리된 요청은 뒤로 가기로 취소할 수 없습니다.")
            # 오래된 최종 제출이 나중에 도착해도 승인되지 않게 폼만 폐기한다.
            db.execute(
                "UPDATE human_review_views SET consumed=1,mode='final_cancelled' WHERE nonce=?",
                (nonce,),
            )
            return form["intake"]

    def save_item(self, nonce: str, view_id: str, actor: str, edit: ItemEdit) -> str:
        with self.store.connect() as db:
            form = self.bound_view(db, nonce, view_id, actor, "item")
        self.require_approver(form["intake"], actor)
        roster = {p["user_id"]: p for p in self.jobs.archives.intakes.members()}
        if edit.owner is not None and edit.owner not in roster:
            raise ValueError("수행자 계정을 프로젝트 명단에 먼저 연결해 주세요.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            form = self.bound_view(db, nonce, view_id, actor, "item")
            self.check_actor(db, form["intake"], actor)
            if form["consumed"]:
                return form["intake"]
            review = db.execute(
                "SELECT * FROM human_reviews WHERE intake=?", (form["intake"],)
            ).fetchone()
            if review["status"] != "REVIEWING" or review["version"] != form["version"]:
                raise ValueError("다른 화면에서 변경됐습니다. 결과를 다시 열어 주세요.")
            item = db.execute(
                "SELECT * FROM human_review_items WHERE intake=? AND position=?",
                (form["intake"], form["position"]),
            ).fetchone()
            if item["locked"]:
                raise ValueError("이미 등록된 항목은 업무 후속 관리에서 변경해 주세요.")
            details = json.loads(
                db.execute(
                    "SELECT details FROM slack_intakes WHERE id=?", (form["intake"],)
                ).fetchone()["details"]
            )
            if item["kind"] == "action_items":
                if edit.disposition == "REGISTER" and edit.owner is None:
                    raise ValueError(
                        "등록 대상 업무에는 연결된 담당자를 배정해 주세요. 미정이면 보류를 선택하세요."
                    )
                if edit.due is not None and edit.due.isoformat() < details["date"]:
                    raise ValueError("기한은 회의 날짜보다 빠를 수 없습니다.")
            elif edit.owner is not None or edit.due is not None:
                raise ValueError("결정·미결에는 담당자와 기한을 입력하지 않습니다.")
            edited = edit.model_dump(mode="json", exclude={"disposition"})
            edited["owner_name"] = roster[edit.owner]["name"] if edit.owner else None
            db.execute(
                "UPDATE human_review_items SET edited=?,disposition=?,edited_by=? WHERE intake=? AND position=?",
                (
                    json.dumps(edited, ensure_ascii=False),
                    edit.disposition,
                    actor,
                    form["intake"],
                    form["position"],
                ),
            )
            db.execute(
                "UPDATE human_reviews SET version=version+1 WHERE intake=?", (form["intake"],)
            )
            db.execute("UPDATE human_review_views SET consumed=1 WHERE nonce=?", (nonce,))
            self.store.log(db, "HUMAN_ITEM_SAVED", form["intake"], actor)
        return form["intake"]

    def queue_approval(
        self, nonce: str, view_id: str, actor: str, decision: str = "approve"
    ) -> str:
        if decision not in {"approve", "reject"}:
            raise ValueError("승인 또는 거절을 선택해 주세요.")
        with self.store.connect() as db:
            form = self.bound_view(db, nonce, view_id, actor, "final")
            self.check_actor(db, form["intake"], actor)
        self.require_approver(form["intake"], actor)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            form = self.bound_view(db, nonce, view_id, actor, "final")
            self.check_actor(db, form["intake"], actor)
            if form["consumed"]:
                return form["intake"]
            approved_target = (
                json.loads(form["registration_target"]) if form["registration_target"] else None
            )
            if decision == "approve" and approved_target != self.registration_target:
                raise ValueError("저장 대상이 바뀌었습니다. 최신 승인 화면을 다시 열어 주세요.")
            review = db.execute(
                "SELECT * FROM human_reviews WHERE intake=?", (form["intake"],)
            ).fetchone()
            if review["status"] != "REVIEWING" or review["version"] != form["version"]:
                raise ValueError("수정 이후의 최신 내용을 다시 확인해 주세요.")
            items = [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM human_review_items WHERE intake=? ORDER BY position",
                    (form["intake"],),
                )
            ]
            if any(item["disposition"] == "PENDING" for item in items):
                raise ValueError("검토하지 않은 항목이 있습니다.")
            members = {
                row["user_id"]
                for row in db.execute(
                    "SELECT user_id FROM slack_members WHERE project=?",
                    (self.jobs.archives.intakes.settings.project,),
                )
            }
            details = json.loads(
                db.execute(
                    "SELECT details FROM slack_intakes WHERE id=?", (form["intake"],)
                ).fetchone()["details"]
            )
            payload_items = []
            for item in items:
                edited = json.loads(item["edited"])
                if item["locked"] and item["disposition"] == "REGISTER":
                    raise ValueError("이미 등록된 항목은 다시 등록할 수 없습니다.")
                if (
                    decision == "approve"
                    and item["kind"] == "action_items"
                    and item["disposition"] == "REGISTER"
                    and edited["owner"] not in members
                ):
                    raise ValueError("등록 대상 업무의 담당자 계정을 확인해 주세요.")
                if (
                    decision == "approve"
                    and item["kind"] == "action_items"
                    and edited.get("due")
                    and date.fromisoformat(edited["due"]) < date.fromisoformat(details["date"])
                ):
                    raise ValueError(
                        "기한은 회의 날짜보다 빠를 수 없습니다. 해당 항목을 수정해 주세요."
                    )
                payload_items.append(
                    {
                        "position": item["position"],
                        "kind": item["kind"],
                        "disposition": item["disposition"],
                        "edited": edited,
                        "original": json.loads(item["original"]),
                    }
                )
            approval = uuid4().hex
            payload = {
                "intake": form["intake"],
                "review_version": review["version"],
                "items": payload_items,
                "registration_items": [i for i in payload_items if i["disposition"] == "REGISTER"]
                if decision == "approve"
                else [],
                "decision": decision,
                "registration_target": approved_target,
            }
            project = self.jobs.archives.intakes.settings.project
            now = instant()
            db.execute(
                "INSERT INTO approvals(id,project,approver,payload,created) VALUES(?,?,?,?,?)",
                (
                    approval,
                    project,
                    actor,
                    json.dumps(payload, ensure_ascii=False),
                    now.timestamp(),
                ),
            )
            if approved_target and decision == "approve":
                self.registrations.enqueue(db, approval, payload, approved_target)
            self.store.schedule(
                db, approval, 1, actor, self.jobs.archives.intakes.settings.admin, now
            )
            db.execute(
                "UPDATE human_reviews SET status='APPROVAL_QUEUED',approval=?,approved_by=? WHERE intake=?",
                (approval, actor, form["intake"]),
            )
            db.execute("UPDATE human_review_views SET consumed=1 WHERE nonce=?", (nonce,))
            db.execute(
                "UPDATE live_extractions SET status='APPROVAL_QUEUED' WHERE intake=?",
                (form["intake"],),
            )
            db.execute(
                "UPDATE slack_intakes SET status='APPROVAL_QUEUED' WHERE id=?", (form["intake"],)
            )
            self.store.log(db, "HUMAN_FINAL_APPROVAL_SUBMITTED", form["intake"], actor)
        return form["intake"]

    def reopen_held(self, intake: str, actor: str, version: int) -> None:
        self.require_approver(intake, actor)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.check_actor(db, intake, actor)
            review = db.execute("SELECT * FROM human_reviews WHERE intake=?", (intake,)).fetchone()
            if review is None or review["status"] != "APPROVED" or review["version"] != version:
                raise ValueError("완료된 최신 검토 건만 재심사할 수 있습니다.")
            batch = db.execute(
                "SELECT status FROM registration_batches WHERE approval=?", (review["approval"],)
            ).fetchone()
            held = db.execute(
                "SELECT 1 FROM human_review_items WHERE intake=? AND disposition='HOLD' AND locked=0",
                (intake,),
            ).fetchone()
            if batch is None or batch[0] != "SUCCEEDED" or held is None:
                raise ValueError("등록 완료 건의 보류 항목이 필요합니다.")
            db.execute(
                "UPDATE human_review_items SET locked=1,disposition='EXCLUDE' WHERE intake=? AND disposition='REGISTER'",
                (intake,),
            )
            db.execute(
                "UPDATE human_reviews SET status='REVIEWING',version=version+1,approval=NULL,approved_by=NULL,attempts=0,due=0,lease=0,notified=0,notice_attempts=0,notice_due=0 WHERE intake=?",
                (intake,),
            )
            db.execute("UPDATE human_review_views SET consumed=1 WHERE intake=?", (intake,))
            db.execute(
                "UPDATE live_extractions SET status='WAITING_REVIEW' WHERE intake=?", (intake,)
            )
            db.execute("UPDATE slack_intakes SET status='WAITING_REVIEW' WHERE id=?", (intake,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='review_waits'").fetchone():
                db.execute(
                    "UPDATE review_waits SET generation=generation+1,started=?,first_sent=0,escalation_sent=0 WHERE intake=?",
                    (time.time(), intake),
                )
            self.store.log(db, "HELD_ITEMS_REOPENED", intake, actor)

    def claim(self) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE human_reviews SET status='APPROVAL_FAILED',last_error='LeaseExpired' WHERE status='APPROVAL_QUEUED' AND attempts>=4 AND lease<=?",
                (now,),
            )
            row = db.execute(
                "SELECT * FROM human_reviews WHERE status='APPROVAL_QUEUED' AND attempts<4 AND due<=? AND lease<=? LIMIT 1",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE human_reviews SET attempts=attempts+1,lease=? WHERE intake=?",
                (now + 300, row["intake"]),
            )
            return {**dict(row), "attempts": row["attempts"] + 1}

    def mark_approved(self, intake: str) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM human_reviews WHERE intake=?", (intake,)).fetchone()
            approval = db.execute(
                "SELECT * FROM approvals WHERE id=?", (row["approval"],)
            ).fetchone()
            if (
                approval is None
                or approval["status"] not in {"APPROVED", "REJECTED"}
                or approval["decided_by"] != row["approved_by"]
            ):
                raise ValueError("영속 승인 결과를 확인할 수 없습니다.")
            status = approval["status"]
            db.execute(
                "UPDATE human_reviews SET status=?,last_error=NULL WHERE intake=?", (status, intake)
            )
            db.execute("UPDATE live_extractions SET status=? WHERE intake=?", (status, intake))
            db.execute("UPDATE slack_intakes SET status=? WHERE id=?", (status, intake))
            self.store.log(db, "HUMAN_REVIEW_" + status, intake, row["approved_by"])

    def fail(self, row: dict[str, Any], kind: str) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE human_reviews SET status=?,last_error=?,due=?,lease=0 WHERE intake=? AND status='APPROVAL_QUEUED'",
                (
                    "APPROVAL_QUEUED" if row["attempts"] < 4 else "APPROVAL_FAILED",
                    kind,
                    time.time() + 30 * 2 ** (row["attempts"] - 1),
                    row["intake"],
                ),
            )
            self.store.log(
                db,
                "HUMAN_APPROVAL_RETRY" if row["attempts"] < 4 else "HUMAN_APPROVAL_FAILED",
                row["intake"],
            )
