"""새 Drive 접수 승인, 복사 상태와 변경 피드를 동일 SQLite에 연결한다."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from time import time

from .slack_intake import IntakeRun, IntakeStore
from .slack_review import authorize_dm

_TRANSCRIPTION_POLICY = "drive-local-transcription-sandbox-v1"
_SPEAKER_REVIEW_POLICY = "drive-local-speaker-review-sandbox-v1"


def drive_policy(folder_id: str, *, transcribe: bool = False, speaker_review: bool = False) -> str:
    if speaker_review:
        if not transcribe:
            raise ValueError("화자 확인에는 전사가 필요합니다.")
        return f"{_SPEAKER_REVIEW_POLICY}:{folder_id}"
    version = _TRANSCRIPTION_POLICY if transcribe else "drive-intake-sandbox-v1"
    return f"{version}:{folder_id}"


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
class DriveTranscriptionJob:
    copy: CopyJob
    drive_version: str
    source_sha256: str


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


_JOB_FIELDS = "j.run_id, j.folder_id, r.file_id AS slack_file_id, r.user_id, j.mime_type, j.size, j.status, j.drive_file_id"
_JOB_SOURCE = "FROM drive_copy_jobs j JOIN slack_intake_runs r ON r.run_id = j.run_id"
_JOB_COLUMNS = f"SELECT {_JOB_FIELDS} {_JOB_SOURCE}"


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
                CREATE TABLE IF NOT EXISTS drive_transcription_jobs (
                    run_id TEXT PRIMARY KEY REFERENCES drive_copy_jobs(run_id),
                    drive_file_id TEXT NOT NULL UNIQUE,
                    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64 AND source_sha256 NOT GLOB '*[^0-9a-f]*'),
                    drive_version TEXT,
                    status TEXT NOT NULL CHECK (status IN ('AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),
                    queued_at REAL,
                    started_at REAL,
                    finished_at REAL,
                    error_code TEXT
                );
            """)

    def verified_origin(self, job: DriveTranscriptionJob) -> str:
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='private_recovery_sources'").fetchone():
                return job.copy.run_id
            row = db.execute("SELECT * FROM private_recovery_sources WHERE run_id=?", (job.copy.run_id,)).fetchone()
            if row is None:
                return job.copy.run_id
            if (row["file_id"], row["folder_id"], row["version"], row["digest"]) != (
                    job.copy.drive_file_id, job.copy.folder_id, job.drive_version, job.source_sha256):
                raise ValueError("복구 원본 연결 불일치")
            return row["origin_run"]

    def approve_copy(
        self, run: IntakeRun, *, folder_id: str, file_id: str, meeting_date: str | None, mime_type: str, size: int,
        transcribe: bool = False, speaker_review: bool = False, dm_review_app: str | None = None,
    ) -> bool:
        if ((meeting_date is None) != speaker_review
                or (dm_review_app is not None and not speaker_review)
                or run.policy_version != drive_policy(folder_id, transcribe=transcribe, speaker_review=speaker_review)):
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
            if dm_review_app is not None:
                authorize_dm(db, run, dm_review_app)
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

    def set_file_id(self, run_id: str, file_id: str, *, source_sha256: str) -> bool:
        with self._connect() as db:
            changed = db.execute(
                """UPDATE drive_copy_jobs SET drive_file_id = ? WHERE run_id = ?
                   AND status = 'COPYING' AND drive_file_id IS NULL""", (file_id, run_id),
            ).rowcount
            if not changed:
                return False
            # 전사 승인 범위의 원본 해시도 업로드보다 먼저 고정한다. 저장 전용 승인에는 예약이 없다.
            db.execute(
                """INSERT INTO drive_transcription_jobs (run_id, drive_file_id, source_sha256, status)
                   SELECT j.run_id, j.drive_file_id, ?, 'AWAITING_CONFIRMATION'
                   FROM drive_copy_jobs j JOIN slack_intake_runs r ON r.run_id = j.run_id
                   WHERE j.run_id = ? AND r.status = 'APPROVED'
                     AND r.policy_version IN ((? || j.folder_id), (? || j.folder_id))""",
                (source_sha256, run_id, f"{_TRANSCRIPTION_POLICY}:", f"{_SPEAKER_REVIEW_POLICY}:"),
            )
            return True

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

    def advance_page(self, watch: Watch, next_cursor: str, jobs: Iterable[tuple[CopyJob, str | None]]) -> bool:
        with self._connect() as db:
            # 파일 대조 결과와 커서를 함께 커밋해 누락 또는 재수신을 처리한다.
            moved = db.execute(
                """UPDATE drive_watches SET cursor = ? WHERE folder_id = ?
                   AND channel_id = ? AND cursor = ?""",
                (next_cursor, watch.folder_id, watch.channel_id, watch.cursor),
            ).rowcount
            if not moved:
                return False
            for job, version in jobs:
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
                self._queue_transcription(db, job, version)
        return True

    def _queue_transcription(self, db: sqlite3.Connection, job: CopyJob, version: str | None) -> None:
        now = time()
        status = "QUEUED" if version else "FAILED"
        changed = db.execute(
            """UPDATE drive_transcription_jobs SET status = ?, drive_version = ?, queued_at = ?,
                      finished_at = ?, error_code = ?
               WHERE run_id = ? AND drive_file_id = ? AND status = 'AWAITING_CONFIRMATION'""",
            (status, version, now if version else None, None if version else now,
             None if version else "drive_version_unavailable", job.run_id, job.drive_file_id),
        ).rowcount
        if changed:
            self._event(db, job.run_id, f"DRIVE_TRANSCRIPTION_{status}", now)

    def claim_transcription(self, folder_id: str, *, speaker_review: bool = False) -> DriveTranscriptionJob | None:
        with self._connect() as db:
            row = db.execute(
                f"""SELECT {_JOB_FIELDS}, t.drive_version, t.source_sha256 {_JOB_SOURCE}
                    JOIN drive_transcription_jobs t ON t.run_id = j.run_id AND t.drive_file_id = j.drive_file_id
                    WHERE t.status = 'QUEUED' AND t.drive_version IS NOT NULL AND j.status = 'CONFIRMED'
                      AND j.folder_id = ? AND r.status = 'APPROVED' AND r.policy_version = ?
                    ORDER BY t.queued_at, t.run_id LIMIT 1""",
                (folder_id, drive_policy(folder_id, transcribe=True, speaker_review=speaker_review)),
            ).fetchone()
            if row is None:
                return None
            now = time()
            # 처리 중인 실행을 재시작으로 다시 실행하지 않는다. 선점 상태만 커밋하고 I/O를 시작한다.
            changed = db.execute(
                """UPDATE drive_transcription_jobs SET status = 'RUNNING', started_at = ?
                   WHERE run_id = ? AND status = 'QUEUED'""", (now, row["run_id"]),
            ).rowcount
            if not changed:
                return None
            self._event(db, row["run_id"], "DRIVE_TRANSCRIPTION_STARTED", now)
            data = dict(row)
            version, source_sha256 = data.pop("drive_version"), data.pop("source_sha256")
            return DriveTranscriptionJob(CopyJob(**data), version, source_sha256)

    def finish_transcription(self, run_id: str, *, error_code: str | None = None) -> None:
        with self._connect() as db:
            self._finish_transcription(db, run_id, error_code)

    def _finish_transcription(self, db: sqlite3.Connection, run_id: str, error_code: str | None) -> bool:
        now = time()
        status = "SUCCEEDED" if error_code is None else "FAILED"
        changed = db.execute(
            """UPDATE drive_transcription_jobs SET status = ?, finished_at = ?, error_code = ?
               WHERE run_id = ? AND status = 'RUNNING'""", (status, now, error_code, run_id),
        ).rowcount
        if changed:
            self._event(db, run_id, f"DRIVE_TRANSCRIPTION_{status}", now)
        return bool(changed)
