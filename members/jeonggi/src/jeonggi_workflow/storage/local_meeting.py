"""별도 로컬 작업 폴더의 접수·화자 확인·추출 상태."""
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from time import time

from .speaker_review import ReviewJob

_REVIEW_FIELDS = "run_id, revision, samples, status, confirmation, profile_key, error_code, draft"


@dataclass(frozen=True, slots=True)
class LocalAudioJob:
    run_id: str
    suffix: str
    source_sha256: str


class LocalMeetingStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_meeting_jobs (
                    run_id TEXT PRIMARY KEY,
                    suffix TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN (
                        'SPEECH_QUEUED', 'SPEECH_RUNNING', 'SPEECH_FAILED',
                        'WAITING', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED'
                    )),
                    accepted_at REAL NOT NULL,
                    revision TEXT,
                    samples TEXT,
                    confirmation TEXT,
                    profile_key TEXT,
                    confirmed_at REAL,
                    error_code TEXT,
                    draft TEXT,
                    UNIQUE (suffix, source_sha256)
                );
                CREATE TABLE IF NOT EXISTS local_meeting_events (
                    sequence INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES local_meeting_jobs(run_id),
                    kind TEXT NOT NULL,
                    recorded_at REAL NOT NULL
                );
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    @staticmethod
    def _event(db: sqlite3.Connection, run_id: str, kind: str) -> None:
        db.execute("INSERT INTO local_meeting_events (run_id, kind, recorded_at) VALUES (?, ?, ?)",
                   (run_id, kind, time()))

    def accept(self, origin: LocalAudioJob) -> dict[str, str]:
        # 같은 작업 폴더의 동일 형식·바이트는 브라우저 재제출에도 같은 실행으로 본다.
        with self._connect() as db:
            created = db.execute("""
                INSERT INTO local_meeting_jobs (run_id, suffix, source_sha256, status, accepted_at)
                VALUES (?, ?, ?, 'SPEECH_QUEUED', ?) ON CONFLICT (suffix, source_sha256) DO NOTHING
            """, (origin.run_id, origin.suffix, origin.source_sha256, time())).rowcount
            if created:
                self._event(db, origin.run_id, "LOCAL_AUDIO_ACCEPTED")
            return dict(db.execute("SELECT run_id, status FROM local_meeting_jobs WHERE suffix=? AND source_sha256=?",
                                   (origin.suffix, origin.source_sha256)).fetchone())

    def claim_speech(self) -> LocalAudioJob | None:
        with self._connect() as db:
            row = db.execute("""UPDATE local_meeting_jobs SET status='SPEECH_RUNNING'
                WHERE run_id=(SELECT run_id FROM local_meeting_jobs WHERE status='SPEECH_QUEUED'
                              ORDER BY accepted_at, run_id LIMIT 1) AND status='SPEECH_QUEUED'
                RETURNING run_id, suffix, source_sha256
            """).fetchone()
            if row is None:
                return None
            self._event(db, row["run_id"], "LOCAL_SPEECH_STARTED")
            return LocalAudioJob(**dict(row))

    def finish_speech(self, run_id: str, *, review: tuple[str, str] | None = None, error_code: str | None = None) -> None:
        if (review is None) == (error_code is None):
            raise ValueError("화자 확인 자료와 실패 이유 중 하나만 필요합니다.")
        revision, samples = review if review is not None else (None, None)
        status = "WAITING" if review is not None else "SPEECH_FAILED"
        with self._connect() as db:
            changed = db.execute("""UPDATE local_meeting_jobs SET status=?, revision=?, samples=?, error_code=?
                WHERE run_id=? AND status='SPEECH_RUNNING'
            """, (status, revision, samples, error_code, run_id)).rowcount
            if changed:
                self._event(db, run_id, "SPEAKER_REVIEW_WAITING" if review is not None else "LOCAL_SPEECH_FAILED")

    def speech_status(self, run_id: str) -> dict[str, str | None] | None:
        with self._connect() as db:
            row = db.execute("""SELECT run_id, status, error_code FROM local_meeting_jobs
                WHERE run_id=? AND status IN ('SPEECH_QUEUED', 'SPEECH_RUNNING', 'SPEECH_FAILED')""", (run_id,)).fetchone()
            return dict(row) if row else None

    def list_reviews(self) -> list[dict[str, str]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("""SELECT run_id, status FROM local_meeting_jobs
                ORDER BY (status='WAITING') DESC, accepted_at DESC, run_id LIMIT 40""")]

    def get_review(self, run_id: str) -> ReviewJob | None:
        with self._connect() as db:
            row = db.execute(f"SELECT {_REVIEW_FIELDS} FROM local_meeting_jobs WHERE run_id=? AND revision IS NOT NULL",
                             (run_id,)).fetchone()
            return ReviewJob(**dict(row)) if row else None

    def confirm_review(self, run_id: str, revision: str, confirmation: str, profile_key: str) -> bool:
        with self._connect() as db:
            changed = db.execute("""UPDATE local_meeting_jobs SET status='QUEUED', confirmation=?, confirmed_at=?, profile_key=?
                WHERE run_id=? AND revision=? AND status='WAITING'""",
                (confirmation, time(), profile_key, run_id, revision)).rowcount
            if changed:
                self._event(db, run_id, "SPEAKER_REVIEW_CONFIRMED")
                return True
            return db.execute("""SELECT 1 FROM local_meeting_jobs WHERE run_id=? AND revision=? AND confirmation=?
                AND profile_key=? AND status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')""",
                (run_id, revision, confirmation, profile_key)).fetchone() is not None

    def claim_review(self) -> ReviewJob | None:
        with self._connect() as db:
            row = db.execute(f"""UPDATE local_meeting_jobs SET status='RUNNING'
                WHERE run_id=(SELECT run_id FROM local_meeting_jobs WHERE status='QUEUED'
                              ORDER BY confirmed_at, run_id LIMIT 1) AND status='QUEUED'
                RETURNING {_REVIEW_FIELDS}
            """).fetchone()
            if row is None:
                return None
            self._event(db, row["run_id"], "DRAFT_EXTRACTION_STARTED")
            return ReviewJob(**dict(row))

    def finish_review(self, run_id: str, *, draft: str | None, error_code: str | None) -> None:
        status = "SUCCEEDED" if error_code is None and draft is not None else "FAILED"
        with self._connect() as db:
            changed = db.execute("""UPDATE local_meeting_jobs SET status=?, draft=?, error_code=?
                WHERE run_id=? AND status='RUNNING'""", (status, draft, error_code, run_id)).rowcount
            if changed:
                self._event(db, run_id, f"DRAFT_EXTRACTION_{status}")

    def draft_checksum(self, run_id: str, profile: str) -> str | None:
        with self._connect() as db:
            row = db.execute("""SELECT result_sha256 FROM extraction_attempts
                WHERE run_id=? AND profile=? AND trial=1 AND status='SUCCEEDED'""", (run_id, profile)).fetchone()
            return row[0] if row else None