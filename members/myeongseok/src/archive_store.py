"""승인된 접수의 Drive 저장 및 완료 안내를 영속 관리합니다."""

from __future__ import annotations

import time
from typing import Any

from .audio_config import is_audio
from .slack_intake import IntakeStore


class ArchiveStore:
    def __init__(self, intakes: IntakeStore):
        self.intakes = intakes
        self.store = intakes.store
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS drive_archives (
                intake TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'PENDING',
                drive_id TEXT, folder_id TEXT, digest TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                due REAL NOT NULL DEFAULT 0, lease REAL, last_error TEXT,
                notified INTEGER NOT NULL DEFAULT 0, notice_attempts INTEGER NOT NULL DEFAULT 0,
                notice_due REAL NOT NULL DEFAULT 0
            )""")

    def claim(self) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO drive_archives(intake)
                SELECT id FROM slack_intakes WHERE status='APPROVED_FOR_PROCESSING'""")
            db.execute(
                "UPDATE drive_archives SET status='FAILED',last_error='LeaseExpired' WHERE status='RUNNING' AND lease<=? AND attempts>=4",
                (now,),
            )
            row = db.execute(
                """SELECT a.intake FROM drive_archives a JOIN slack_intakes i ON i.id=a.intake
                WHERE i.status='APPROVED_FOR_PROCESSING' AND a.attempts<4 AND a.due<=?
                AND (a.status IN ('PENDING','RETRY') OR (a.status='RUNNING' AND a.lease<=?))
                ORDER BY a.due,a.intake LIMIT 1""",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE drive_archives SET status='RUNNING',attempts=attempts+1,lease=? WHERE intake=?",
                (now + 300, row["intake"]),
            )
        return self.get(row["intake"])

    def get(self, intake: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM drive_archives WHERE intake=?", (intake,)).fetchone()
        if row is None:
            raise ValueError("보관 요청이 없습니다.")
        return dict(row)

    def prepare(self, intake: str, drive_id: str, folder: str, digest: str) -> None:
        # 외부 생성 전에 ID를 저장하여 응답 유실·재시작에도 같은 파일로 재조정합니다.
        with self.store.connect() as db:
            changed = db.execute(
                "UPDATE drive_archives SET drive_id=?,folder_id=?,digest=? WHERE intake=? AND status='RUNNING' AND drive_id IS NULL",
                (drive_id, folder, digest, intake),
            ).rowcount
            if changed != 1:
                raise ValueError("이미 준비했거나 처리 중이 아닌 보관 요청입니다.")

    def complete(self, intake: str) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                "UPDATE drive_archives SET status='STORED',last_error=NULL WHERE intake=? AND status='RUNNING' AND drive_id IS NOT NULL",
                (intake,),
            ).rowcount
            if changed != 1:
                raise ValueError("보관 완료를 기록할 수 없습니다.")
            row = db.execute("SELECT filename FROM slack_intakes WHERE id=?", (intake,)).fetchone()
            next_status = "WAITING_TRANSCRIPTION" if is_audio(row["filename"] or "") else "ARCHIVED"
            db.execute(
                "UPDATE slack_intakes SET status=? WHERE id=? AND status='APPROVED_FOR_PROCESSING'",
                (next_status, intake),
            )
            self.store.log(db, "DRIVE_ARCHIVED", intake)

    def fail(self, row: dict[str, Any], kind: str, retryable: bool) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE drive_archives SET status=?,due=?,last_error=? WHERE intake=? AND status='RUNNING'",
                (
                    "RETRY" if retryable and row["attempts"] < 4 else "FAILED",
                    time.time() + 30 * 2 ** (row["attempts"] - 1),
                    kind,
                    row["intake"],
                ),
            )
            self.store.log(db, "DRIVE_ARCHIVE_FAILED", row["intake"])

    def claim_notice(self) -> dict[str, Any] | None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM drive_archives WHERE status='STORED' AND notified=0 AND notice_attempts<4 AND notice_due<=? LIMIT 1",
                (time.time(),),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE drive_archives SET notice_attempts=notice_attempts+1,notice_due=? WHERE intake=?",
                (time.time() + 300, row["intake"]),
            )
        return self.get(row["intake"])

    def notice_done(self, intake: str) -> None:
        with self.store.connect() as db:
            db.execute("UPDATE drive_archives SET notified=1 WHERE intake=?", (intake,))
