"""Slack 파일 이벤트·프로젝트 명단·회의정보 승인 저장."""

from __future__ import annotations

import time
from datetime import date
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from .control import Store
from .slack_config import SlackSettings


class MeetingDetails(BaseModel):
    title: str = Field(min_length=1, max_length=150)
    date: date
    attendees: list[str] = Field(min_length=1, max_length=100)
    decision_makers: list[str] = Field(default_factory=list, max_length=100)
    candidates: list[str] = Field(default_factory=list, max_length=100)
    unlinked_candidates: str = Field(default="", max_length=2000)
    approver: str


class IntakeStore:
    def __init__(self, store: Store, settings: SlackSettings):
        self.store, self.settings = store, settings
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS slack_members (
                    project TEXT NOT NULL, user_id TEXT NOT NULL,
                    name TEXT NOT NULL, role TEXT NOT NULL,
                    PRIMARY KEY(project, user_id)
                );
                CREATE TABLE IF NOT EXISTS slack_events (
                    event_id TEXT PRIMARY KEY, intake TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS slack_intakes (
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, channel TEXT NOT NULL,
                    file_id TEXT NOT NULL, uploader TEXT NOT NULL, status TEXT NOT NULL,
                    filename TEXT, size INTEGER, message_ts TEXT,
                    version INTEGER NOT NULL DEFAULT 1, details TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                    lease_until REAL, last_error TEXT,
                    UNIQUE(team,file_id)
                );
                CREATE TABLE IF NOT EXISTS slack_views (
                    id TEXT PRIMARY KEY, intake TEXT NOT NULL,
                    actor TEXT NOT NULL, version INTEGER NOT NULL,
                    submitted INTEGER NOT NULL DEFAULT 0
                );
            """)

    def bootstrap(self) -> None:
        try:
            project = self.store.project(self.settings.project)
        except ValueError:
            self.store.create_project(self.settings.project, self.settings.admin)
        else:
            if project["admin"] != self.settings.admin:
                raise ValueError(
                    "기존 프로젝트 관리자와 Slack 관리자 ID가 다릅니다. 기존 장부를 자동 변경하지 않았습니다."
                )
        with self.store.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO slack_members VALUES(?,?,?,?)",
                (self.settings.project, self.settings.admin, "관리자", "관리자"),
            )

    def add_member(self, user: str, name: str, role: str, can_approve: bool = False) -> None:
        if not user.startswith(("U", "W")) or not name.strip() or len(name) > 50 or len(role) > 50:
            raise ValueError("Slack 사용자 ID와 50자 이하 이름·역할이 필요합니다.")
        self.store.project(self.settings.project)
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO slack_members VALUES(?,?,?,?) ON CONFLICT(project,user_id) DO UPDATE SET name=excluded.name,role=excluded.role",
                (self.settings.project, user, name.strip(), role),
            )
            self.store.log(db, "SLACK_MEMBER_SAVED", self.settings.project, self.settings.admin)
        if can_approve:
            self.store.allow_approver(self.settings.project, self.settings.admin, user)

    def members(self) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT m.*, a.user_id IS NOT NULL AS can_approve FROM slack_members m LEFT JOIN approvers a ON a.project=m.project AND a.user_id=m.user_id WHERE m.project=? ORDER BY m.name",
                (self.settings.project,),
            ).fetchall()
        if len(rows) > 100:
            raise ValueError("이번 입력창은 프로젝트 참여자 100명까지 지원합니다.")
        return [dict(row) for row in rows]

    def enqueue(self, event_id: str, event: dict[str, Any]) -> str | None:
        if event.get("type") != "file_shared" or event.get("channel_id") != self.settings.channel:
            return None
        file_id = event.get("file_id") or event.get("file", {}).get("id")
        uploader = event.get("user_id")
        if not event_id or not isinstance(file_id, str) or not isinstance(uploader, str):
            raise ValueError("파일 이벤트 필드가 누락됐습니다.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM slack_members WHERE project=? AND user_id=?",
                (self.settings.project, uploader),
            ).fetchone():
                return None
            old = db.execute(
                "SELECT intake FROM slack_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if old:
                return old["intake"]
            existing = db.execute(
                "SELECT id FROM slack_intakes WHERE team=? AND file_id=?",
                (self.settings.team, file_id),
            ).fetchone()
            intake = existing["id"] if existing else uuid4().hex
            if not existing:
                db.execute(
                    "INSERT INTO slack_intakes(id,team,channel,file_id,uploader,status) VALUES(?,?,?,?,?,?)",
                    (
                        intake,
                        self.settings.team,
                        self.settings.channel,
                        file_id,
                        uploader,
                        "RECEIVED",
                    ),
                )
                self.store.log(db, "SLACK_FILE_RECEIVED", intake, uploader)
            db.execute("INSERT INTO slack_events VALUES(?,?)", (event_id, intake))
        return intake

    def get(self, intake: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM slack_intakes WHERE id=?", (intake,)).fetchone()
        if row is None:
            raise ValueError("없는 접수 요청입니다.")
        return dict(row)

    def can_edit(self, intake: str, actor: str, version: int) -> dict[str, Any]:
        row = self.get(intake)
        if actor not in {row["uploader"], self.settings.admin}:
            raise PermissionError("업로더 또는 관리자만 회의정보를 확인할 수 있습니다.")
        if row["version"] != version or row["status"] != "WAITING_INFO":
            raise ValueError("이미 처리했거나 오래된 접수 화면입니다.")
        return row

    def claim(self) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE slack_intakes SET status='FAILED',last_error='WorkerLeaseExpired' WHERE status='PROCESSING' AND attempts>=4 AND lease_until<=?",
                (now,),
            )
            row = db.execute(
                "SELECT * FROM slack_intakes WHERE attempts<4 AND due<=? AND (status IN ('RECEIVED','RETRY') OR (status='PROCESSING' AND lease_until<=?)) ORDER BY due,id LIMIT 1",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE slack_intakes SET status='PROCESSING',attempts=attempts+1,lease_until=? WHERE id=?",
                (now + 60, row["id"]),
            )
        return self.get(row["id"])

    def complete(self, intake: str, filename: str, size: int, message_ts: str) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE slack_intakes SET status='WAITING_INFO',filename=?,size=?,message_ts=? WHERE id=? AND status='PROCESSING'",
                (filename, size, message_ts, intake),
            )

    def fail(self, row: dict[str, Any], kind: str, retryable: bool) -> None:
        status = "RETRY" if retryable and row["attempts"] < 4 else "FAILED"
        with self.store.connect() as db:
            db.execute(
                "UPDATE slack_intakes SET status=?,due=?,last_error=? WHERE id=? AND status='PROCESSING'",
                (status, time.time() + 30 * 2 ** (row["attempts"] - 1), kind, row["id"]),
            )
            self.store.log(db, "SLACK_INTAKE_" + status, row["id"])

    def save_view(self, view: str, intake: str, actor: str, version: int) -> None:
        with self.store.connect() as db:
            db.execute("INSERT INTO slack_views VALUES(?,?,?,?,0)", (view, intake, actor, version))

    def submit(self, view: str, actor: str, details: MeetingDetails) -> str:
        members = {item["user_id"]: item for item in self.members()}
        selected = set(details.attendees + details.candidates + details.decision_makers)
        if not selected <= members.keys() or not set(details.decision_makers) <= set(
            details.attendees
        ):
            raise ValueError(
                "참석자·수행 후보는 프로젝트 명단에서, 결정권자는 실제 참석자 중에서 선택해 주세요."
            )
        if details.approver not in members or not members[details.approver]["can_approve"]:
            raise ValueError("등록된 승인자를 선택해 주세요.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT * FROM slack_views WHERE id=?", (view,)).fetchone()
            if saved is None or saved["actor"] != actor:
                raise PermissionError("이 입력창을 연 사용자만 제출할 수 있습니다.")
            if saved["submitted"]:
                return saved["intake"]
            row = db.execute(
                "SELECT * FROM slack_intakes WHERE id=?", (saved["intake"],)
            ).fetchone()
            if row["status"] != "WAITING_INFO" or row["version"] != saved["version"]:
                raise ValueError("이미 처리했거나 오래된 접수 화면입니다.")
            if actor not in {row["uploader"], self.settings.admin}:
                raise PermissionError("접수 정보 수정 권한이 없습니다.")
            # 실제 Drive 저장은 후속 처리기가 연결된 뒤 실행합니다. 여기서는 승인만 보존합니다.
            db.execute(
                "UPDATE slack_intakes SET status='APPROVED_FOR_PROCESSING',details=? WHERE id=?",
                (details.model_dump_json(), row["id"]),
            )
            db.execute("UPDATE slack_views SET submitted=1 WHERE id=?", (view,))
            self.store.log(db, "ARCHIVE_ANALYSIS_APPROVED", row["id"], actor)
            return row["id"]
