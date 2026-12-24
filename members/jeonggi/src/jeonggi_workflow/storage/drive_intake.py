"""새 Drive 접수 승인, 복사 상태와 변경 피드를 동일 SQLite에 연결한다."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from time import time

from .slack_intake import IntakeRun, IntakeStore


def drive_policy(folder_id: str) -> str:
    return f"drive-intake-sandbox-v1:{folder_id}"


@dataclass(frozen=True, slots=True)
class CopyJob:
    run_id: str
    folder_id: str
    slack_file_id: str
    user_id: str
    mime_type: str
    size: int
    status: str
    drive_file_id: str | None


@dataclass(frozen=True, slots=True)
class Watch:
    folder_id: str
    cursor: str = field(repr=False)
    channel_id: str | None
    token_digest: str | None = field(repr=False)
    resource_id: str | None
    expires_at: float

    @property
    def active(self) -> bool:
        return bool(self.channel_id and self.resource_id and self.expires_at > time())


_JOB_COLUMNS = """SELECT j.run_id, j.folder_id, r.file_id AS slack_file_id, r.user_id,
                         j.mime_type, j.size, j.status, j.drive_file_id
                  FROM drive_copy_jobs j JOIN slack_intake_runs r ON r.run_id = j.run_id"""


class DriveStore(IntakeStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS drive_copy_jobs (
                    run_id TEXT PRIMARY KEY REFERENCES slack_intake_runs(run_id),
                    folder_id TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    size INTEGER NOT NULL CHECK (size > 0),
                    status TEXT NOT NULL CHECK (status IN (
                        'QUEUED', 'COPYING', 'STORED', 'CONFIRMED', 'MANUAL_REQUIRED'
                    )),
                    drive_file_id TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS drive_duplicate_submissions (
                    run_id TEXT NOT NULL REFERENCES slack_intake_runs(run_id),
                    original_run_id TEXT NOT NULL REFERENCES drive_copy_jobs(run_id),
                    detected_at REAL NOT NULL,
                    PRIMARY KEY (run_id, original_run_id),
                    CHECK (run_id <> original_run_id)
                );
                CREATE TABLE IF NOT EXISTS drive_watches (
                    folder_id TEXT PRIMARY KEY,
                    cursor TEXT NOT NULL,
                    channel_id TEXT UNIQUE,
                    token_digest TEXT,
                    resource_id TEXT,
                    expires_at REAL NOT NULL
                );
            """)

    def approve_copy(
        self, run: IntakeRun, *, folder_id: str, file_id: str, meeting_date: str, mime_type: str, size: int,
    ) -> bool:
        if run.policy_version != drive_policy(folder_id):
            return False
        with self._connect() as db:
            # 같은 쓰기 트랜잭션에서 접수 조건을 검증하고 중복이면 결정만 취소한다.
            db.execute("SAVEPOINT drive_decision")
            if not self._decide(db, run, "APPROVED", file_id, meeting_date):
                return False
            watch = self._watch(db, folder_id)
            if not watch or not watch.active:
                db.rollback()
                return False
            prior = db.execute(
                """SELECT j.run_id FROM drive_copy_jobs j JOIN slack_intake_runs r ON r.run_id = j.run_id
                   WHERE r.team_id = ? AND r.file_id = ? LIMIT 1""", (run.team_id, file_id),
            ).fetchone()
            if prior is not None:
                db.execute("ROLLBACK TO drive_decision")
                at = time()
                linked = db.execute(
                    """INSERT INTO drive_duplicate_submissions (run_id, original_run_id, detected_at)
                       VALUES (?, ?, ?) ON CONFLICT(run_id, original_run_id) DO NOTHING""",
                    (run.run_id, prior["run_id"], at),
                ).rowcount
                if linked:
                    self._event(db, run.run_id, "DRIVE_DUPLICATE_SOURCE", at)
                return False
            db.execute(
                """INSERT INTO drive_copy_jobs (run_id, folder_id, mime_type, size, status)
                   VALUES (?, ?, ?, ?, 'QUEUED')""", (run.run_id, folder_id, mime_type, size),
            )
            self._event(db, run.run_id, "DRIVE_COPY_QUEUED", time())
        return True

    def claim_copy(self, run_id: str, folder_id: str) -> CopyJob | None:
        now = time()
        with self._connect() as db:
            changed = db.execute(
                """UPDATE drive_copy_jobs SET status = 'COPYING'
                   WHERE run_id = ? AND folder_id = ? AND status = 'QUEUED' AND EXISTS (
                       SELECT 1 FROM drive_watches WHERE folder_id = ?
                         AND resource_id IS NOT NULL AND expires_at > ?
                   )""", (run_id, folder_id, folder_id, now),
            ).rowcount
            if not changed:
                return None
            self._event(db, run_id, "DRIVE_COPY_STARTED", now)
            row = db.execute(_JOB_COLUMNS + " WHERE j.run_id = ?", (run_id,)).fetchone()
            return CopyJob(**dict(row))

    def set_file_id(self, run_id: str, file_id: str) -> bool:
        with self._connect() as db:
            return bool(db.execute(
                """UPDATE drive_copy_jobs SET drive_file_id = ? WHERE run_id = ?
                   AND status = 'COPYING' AND drive_file_id IS NULL""", (file_id, run_id),
            ).rowcount)

    def note_recheck(self, run_id: str) -> None:
        with self._connect() as db:
            self._event(db, run_id, "DRIVE_COPY_RECHECK", time())

    def finish_copy(self, run_id: str, *, stored: bool) -> None:
        status = "STORED" if stored else "MANUAL_REQUIRED"
        kind = "DRIVE_STORED" if stored else "DRIVE_COPY_MANUAL_REQUIRED"
        with self._connect() as db:
            changed = db.execute(
                "UPDATE drive_copy_jobs SET status = ? WHERE run_id = ? AND status = 'COPYING'",
                (status, run_id),
            ).rowcount
            if changed:
                self._event(db, run_id, kind, time())

    def awaiting_file(self, folder_id: str, file_id: str) -> CopyJob | None:
        with self._connect() as db:
            row = db.execute(
                _JOB_COLUMNS + """ WHERE j.folder_id = ? AND j.drive_file_id = ?
                    AND j.status IN ('COPYING', 'STORED', 'MANUAL_REQUIRED')""",
                (folder_id, file_id),
            ).fetchone()
            return CopyJob(**dict(row)) if row else None

    @staticmethod
    def _watch(db: sqlite3.Connection, folder_id: str) -> Watch | None:
        row = db.execute("SELECT * FROM drive_watches WHERE folder_id = ?", (folder_id,)).fetchone()
        return Watch(**dict(row)) if row else None

    def watch_for(self, folder_id: str) -> Watch | None:
        with self._connect() as db:
            return self._watch(db, folder_id)

    def reserve_watch(self, watch: Watch) -> Watch | None:
        with self._connect() as db:
            changed = db.execute(
                """INSERT INTO drive_watches (folder_id, cursor, channel_id, token_digest, expires_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(folder_id) DO UPDATE SET channel_id = excluded.channel_id,
                     token_digest = excluded.token_digest, resource_id = NULL, expires_at = excluded.expires_at
                   WHERE drive_watches.expires_at <= ?""",
                (watch.folder_id, watch.cursor, watch.channel_id, watch.token_digest, watch.expires_at, time()),
            ).rowcount
            return self._watch(db, watch.folder_id) if changed else None

    def confirm_watch(self, channel_id: str, resource_id: str, expires_at: float) -> bool:
        with self._connect() as db:
            return bool(db.execute(
                "UPDATE drive_watches SET resource_id = ?, expires_at = ? WHERE channel_id = ?",
                (resource_id, expires_at, channel_id),
            ).rowcount)

    def close_watch(self, channel_id: str) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE drive_watches SET channel_id = NULL, token_digest = NULL,
                     resource_id = NULL, expires_at = 0 WHERE channel_id = ?""", (channel_id,),
            )

    def advance_page(self, watch: Watch, next_cursor: str, jobs: Iterable[CopyJob]) -> bool:
        with self._connect() as db:
            # 파일 대조 결과와 커서를 함께 커밋해 누락 또는 재수신을 처리한다.
            moved = db.execute(
                """UPDATE drive_watches SET cursor = ? WHERE folder_id = ?
                   AND channel_id = ? AND cursor = ?""",
                (next_cursor, watch.folder_id, watch.channel_id, watch.cursor),
            ).rowcount
            if not moved:
                return False
            for job in jobs:
                row = db.execute(
                    """SELECT status FROM drive_copy_jobs WHERE run_id = ? AND folder_id = ?
                         AND drive_file_id = ? AND status IN ('COPYING', 'STORED', 'MANUAL_REQUIRED')""",
                    (job.run_id, watch.folder_id, job.drive_file_id),
                ).fetchone()
                if row is None:
                    continue
                if row["status"] != "STORED":
                    self._event(db, job.run_id, "DRIVE_STORED", time())
                db.execute("UPDATE drive_copy_jobs SET status = 'CONFIRMED' WHERE run_id = ?", (job.run_id,))
                self._event(db, job.run_id, "DRIVE_CHANGE_CONFIRMED", time())
        return True
