"""운영 추출의 선점·응답 보존·중복 LLM 호출 차단 장부."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from uuid import uuid4

from .archive_store import ArchiveStore


class ExtractionStore:
    def __init__(self, archives: ArchiveStore):
        self.archives = archives
        self.store = archives.store
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS live_extractions (
                intake TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                lease REAL NOT NULL DEFAULT 0, reservation TEXT, reply TEXT, result TEXT,
                last_error TEXT, notified INTEGER NOT NULL DEFAULT 0,
                notice_attempts INTEGER NOT NULL DEFAULT 0, notice_due REAL NOT NULL DEFAULT 0
            )""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(live_extractions)")}
            if "generation" not in columns:
                db.execute(
                    "ALTER TABLE live_extractions ADD COLUMN generation TEXT NOT NULL DEFAULT 'original'"
                )
            db.execute("""CREATE TABLE IF NOT EXISTS live_extraction_retries(
                id TEXT PRIMARY KEY,intake TEXT NOT NULL,actor TEXT NOT NULL,
                created REAL NOT NULL,previous TEXT NOT NULL)""")

    def request_retry(self, intake: str, actor: str, expected_reply_digest: str) -> None:
        """사람이 지정한 실패 건만 원본 응답 보존 후 새 예산·체크포인트로 1회 재추출한다."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM live_extractions WHERE intake=?", (intake,)).fetchone()
            source = db.execute("SELECT * FROM slack_intakes WHERE id=?", (intake,)).fetchone()
            if row is None or source is None:
                raise ValueError("재추출 대상이 없습니다.")
            details = json.loads(source["details"])
            if actor not in {self.archives.intakes.settings.admin, details["approver"]}:
                raise PermissionError("관리자 또는 지정 승인자만 재추출을 승인할 수 있습니다.")
            if (
                row["status"] != "FAILED"
                or source["status"] != "ARCHIVED"
                or not row["reply"]
                or hashlib.sha256(row["reply"].encode()).hexdigest() != expected_reply_digest
            ):
                raise ValueError("승인 대상 실패 응답 또는 상태가 변경됐습니다.")
            # 검토·등록을 시작한 건은 결과를 덮어쓰지 않는다.
            for table in ("human_reviews", "registration_batches"):
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone():
                    if db.execute(
                        "SELECT 1 FROM " + table + " WHERE intake=?", (intake,)
                    ).fetchone():
                        raise ValueError("이미 검토·등록한 건은 재추출할 수 없습니다.")
            if (
                db.execute(
                    "SELECT count(*) FROM live_extraction_retries WHERE intake=?", (intake,)
                ).fetchone()[0]
                >= 2
            ):
                raise ValueError("사람 승인 재추출 한도 2회에 도달했습니다.")
            generation = uuid4().hex
            db.execute(
                "INSERT INTO live_extraction_retries VALUES(?,?,?,?,?)",
                (generation, intake, actor, time.time(), json.dumps(dict(row), ensure_ascii=False)),
            )
            db.execute(
                """UPDATE live_extractions SET generation=?,status='PENDING',attempts=0,due=0,lease=0,
                reservation=NULL,reply=NULL,result=NULL,last_error=NULL,notified=0,notice_attempts=0,notice_due=0
                WHERE intake=?""",
                (generation, intake),
            )
            self.store.log(db, "LIVE_EXTRACTION_RETRY_APPROVED", intake, actor)

    def get(self, intake: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM live_extractions WHERE intake=?", (intake,)).fetchone()
        if row is None:
            raise ValueError("추출 요청이 없습니다.")
        return dict(row)

    def claim(self) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO live_extractions(intake)
                SELECT a.intake FROM drive_archives a JOIN slack_intakes i ON i.id=a.intake
                WHERE a.status='STORED' AND i.status='ARCHIVED'""")
            # 호출 직후 종료되면 청구·응답 여부가 불명확합니다. 자동 재호출하지 않습니다.
            db.execute(
                "UPDATE live_extractions SET status='MANUAL_REQUIRED',last_error='LLMOutcomeUnknown' WHERE status='LLM_STARTED' AND lease<=?",
                (now,),
            )
            db.execute(
                "UPDATE live_extractions SET status='FAILED',last_error='PreparationLeaseExpired' WHERE status='RUNNING' AND lease<=? AND attempts>=4",
                (now,),
            )
            db.execute(
                "UPDATE live_extractions SET status='FAILED',last_error='ValidationLeaseExpired' WHERE status='REPLY_SAVED' AND lease<=? AND attempts>=4",
                (now,),
            )
            row = db.execute(
                """SELECT * FROM live_extractions WHERE due<=? AND (
                (status IN ('PENDING','RETRY') AND attempts<4)
                OR (status='RUNNING' AND lease<=? AND attempts<4)
                OR (status='REPLY_SAVED' AND lease<=? AND attempts<4))
                ORDER BY due,intake LIMIT 1""",
                (now, now, now),
            ).fetchone()
            if row is None:
                return None
            status = "REPLY_SAVED" if row["reply"] else "RUNNING"
            db.execute(
                "UPDATE live_extractions SET status=?,attempts=attempts+1,lease=? WHERE intake=?",
                (status, now + 300, row["intake"]),
            )
        return self.get(row["intake"])

    def begin_call(self, intake: str, reservation: str) -> None:
        with self.store.connect() as db:
            changed = db.execute(
                "UPDATE live_extractions SET status='LLM_STARTED',reservation=? WHERE intake=? AND status='RUNNING' AND reply IS NULL",
                (reservation, intake),
            ).rowcount
            if changed != 1:
                raise ValueError("이미 호출한 요청입니다.")
            self.store.log(db, "LIVE_LLM_STARTED", intake)

    def save_reply(self, intake: str, reply: dict[str, Any]) -> None:
        with self.store.connect() as db:
            changed = db.execute(
                "UPDATE live_extractions SET status='REPLY_SAVED',reply=? WHERE intake=? AND status='LLM_STARTED'",
                (json.dumps(reply, ensure_ascii=False), intake),
            ).rowcount
            if changed != 1:
                raise ValueError("응답 저장 상태가 맞지 않습니다.")

    def complete(self, intake: str, result: dict[str, Any]) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                "UPDATE live_extractions SET status='WAITING_REVIEW',result=?,last_error=NULL WHERE intake=? AND status='REPLY_SAVED'",
                (json.dumps(result, ensure_ascii=False), intake),
            ).rowcount
            if changed != 1:
                raise ValueError("검토 대기로 전환할 수 없습니다.")
            db.execute(
                "UPDATE slack_intakes SET status='WAITING_REVIEW' WHERE id=? AND status='ARCHIVED'",
                (intake,),
            )
            self.store.log(db, "LIVE_EXTRACTION_VALIDATED", intake)

    def fail(self, intake: str, kind: str, retryable: bool = False) -> None:
        row = self.get(intake)
        if row["status"] in {"WAITING_REVIEW", "FAILED", "MANUAL_REQUIRED"}:
            return
        if row["status"] == "LLM_STARTED":
            status = "MANUAL_REQUIRED"
        elif row["status"] == "REPLY_SAVED" and retryable and row["attempts"] < 4:
            status = "REPLY_SAVED"
        else:
            status = "RETRY" if retryable and row["attempts"] < 4 and not row["reply"] else "FAILED"
        with self.store.connect() as db:
            db.execute(
                "UPDATE live_extractions SET status=?,last_error=?,due=?,lease=0 WHERE intake=? AND status NOT IN ('WAITING_REVIEW','FAILED','MANUAL_REQUIRED')",
                (status, kind, time.time() + 30 * 2 ** (row["attempts"] - 1), intake),
            )
            self.store.log(db, "LIVE_EXTRACTION_" + status, intake)

    def claim_notice(self) -> dict[str, Any] | None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM live_extractions WHERE status IN ('WAITING_REVIEW','FAILED','MANUAL_REQUIRED') AND notified=0 AND notice_attempts<4 AND notice_due<=? LIMIT 1",
                (time.time(),),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE live_extractions SET notice_attempts=notice_attempts+1,notice_due=? WHERE intake=?",
                (time.time() + 30 * 2 ** row["notice_attempts"], row["intake"]),
            )
        return self.get(row["intake"])

    def notice_done(self, intake: str) -> None:
        with self.store.connect() as db:
            db.execute("UPDATE live_extractions SET notified=1 WHERE intake=?", (intake,))

    def can_view(self, intake: str, actor: str) -> dict[str, Any]:
        row = self.archives.intakes.get(intake)
        details = json.loads(row["details"])
        allowed = {
            row["uploader"],
            self.archives.intakes.settings.admin,
            details["approver"],
            *details["attendees"],
            *details["decision_makers"],
            *details["candidates"],
        }
        if actor not in allowed:
            raise PermissionError("회의 관계자만 추출 상세를 볼 수 있습니다.")
        job = self.get(intake)
        if not job["result"] or job["status"] not in {
            "WAITING_REVIEW",
            "APPROVAL_QUEUED",
            "APPROVED",
            "REJECTED",
            "SUCCEEDED",
            "COMPENSATED",
            "MANUAL_REQUIRED",
        }:
            raise ValueError("검토 가능한 추출 결과가 없습니다.")
        return job
