"""초안 참조·Notion 승인·외부 효과 이력을 접수와 같은 SQLite에 둔다."""
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from typing import Literal

from .extract_audit import timestamp

_RUN = re.compile(r"[0-9a-f]{32}")
_DRAFT = re.compile(r"drafts/([0-9a-f]{32})/([a-z0-9][a-z0-9_-]{0,39})/r([1-3])/([0-9a-f]{32})_audio_r([1-3])\.json")
_MAX_ARTIFACT = 4 * 1024 * 1024
Decision = Literal["approve", "reject"]


class PublishError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class DraftStamp:
    draft: str
    attempt_id: str
    result_sha256: str
    evidence_sha256: str
    confirmation_sha256: str


@dataclass(frozen=True, slots=True)
class DraftFiles:
    stamp: DraftStamp
    confirmation: str
    result: bytes
    evidence: bytes


@dataclass(frozen=True, slots=True)
class PublishOutcome:
    state: str
    meeting_page_id: str | None
    error_code: str | None
    meeting_url: str | None = None


class NotionPublishStore:
    def __init__(self, runtime: Path) -> None:
        self.runtime = runtime.resolve()
        self.path = self.runtime / "state.sqlite3"
        if self.path.resolve() != self.path or not self.path.is_file():
            raise PublishError("publish_runtime_missing")
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS notion_publications (
                run_id TEXT PRIMARY KEY REFERENCES speaker_review_jobs(run_id),
                approval_revision TEXT NOT NULL, data_source_id TEXT NOT NULL,
                draft TEXT NOT NULL, attempt_id TEXT NOT NULL, result_sha256 TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
                confirmation_sha256 TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('WAITING_APPROVAL', 'EXECUTING', 'REJECTED', 'SUCCEEDED',
                    'FAILED', 'COMPENSATED', 'MANUAL_REQUIRED')),
                requested_at TEXT NOT NULL, actor TEXT, decided_at TEXT, finished_at TEXT,
                meeting_page_id TEXT, meeting_url TEXT, error_code TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS notion_publish_events (
                seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES notion_publications(run_id),
                at TEXT NOT NULL, event TEXT NOT NULL, approval_revision TEXT NOT NULL,
                effect_key TEXT, page_id TEXT, error_code TEXT
            )""")

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        # 다른 런타임을 오타로 지정해 빈 DB를 생성하지 않는다.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _read_file(self, path: Path, digest: str) -> bytes:
        if path.resolve() != path or not isinstance(digest, str) or not path.is_file():
            raise PublishError("publish_draft_unverified")
        try:
            with path.open("rb") as handle:
                value = handle.read(_MAX_ARTIFACT + 1)
        except OSError:
            raise PublishError("publish_draft_unverified") from None
        if len(value) > _MAX_ARTIFACT or sha256(value).hexdigest() != digest:
            raise PublishError("publish_draft_unverified")
        return value

    def _draft(self, db: sqlite3.Connection, run_id: str) -> DraftFiles:
        if not _RUN.fullmatch(run_id):
            raise PublishError("publish_invalid_run")
        try:
            job = db.execute("""SELECT revision, confirmation, draft FROM speaker_review_jobs
                              WHERE run_id = ? AND status = 'SUCCEEDED'""", (run_id,)).fetchone()
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_ERROR:
                raise PublishError("publish_draft_not_ready") from None
            raise
        if job is None or not isinstance(job["confirmation"], str):
            raise PublishError("publish_draft_not_ready")
        match = _DRAFT.fullmatch(job["draft"] or "")
        if match is None or match[1] != run_id or match[4] != run_id or match[3] != match[5]:
            raise PublishError("publish_draft_unverified")
        attempt = db.execute("""SELECT attempt_id, result_sha256, evidence_sha256 FROM extraction_attempts
                            WHERE run_id = ? AND source_run_id = run_id AND meeting_id = run_id AND status = 'SUCCEEDED'
                            AND profile = ? AND trial = ? AND transcript_sha256 = ?""",
                             (run_id, match[2], int(match[3]), job["revision"])).fetchone()
        if attempt is None:
            raise PublishError("publish_draft_unverified")
        verification = sha256(job["confirmation"].encode("utf-8")).hexdigest()
        stamp = DraftStamp(job["draft"], attempt["attempt_id"], attempt["result_sha256"], attempt["evidence_sha256"], verification)
        path = self.runtime / stamp.draft
        result = self._read_file(path, stamp.result_sha256)
        evidence = self._read_file(path.with_name("evidence.json"), stamp.evidence_sha256)
        return DraftFiles(stamp, job["confirmation"], result, evidence)

    def draft(self, run_id: str) -> DraftFiles:
        with self._connect() as db:
            db.execute("BEGIN")
            return self._draft(db, run_id)

    @staticmethod
    def _event(db: sqlite3.Connection, run_id: str, revision: str, event: str, *, effect_key: str | None = None,
               page_id: str | None = None, error_code: str | None = None) -> None:
        db.execute("""INSERT INTO notion_publish_events (run_id, at, event, approval_revision, effect_key, page_id, error_code)
                      VALUES (?, ?, ?, ?, ?, ?, ?)""", (run_id, timestamp(), event, revision, effect_key, page_id, error_code))

    def stage(self, run_id: str, stamp: DraftStamp, revision: str, target: str, effect_keys: tuple[str, ...]) -> None:
        with self._connect(write=True) as db:
            if self._draft(db, run_id).stamp != stamp:
                raise PublishError("publish_stale")
            existing = db.execute("SELECT state, approval_revision FROM notion_publications WHERE run_id = ?",
                                  (run_id,)).fetchone()
            if existing and existing["state"] != "WAITING_APPROVAL":
                raise PublishError("publish_already_decided")
            if existing and existing["approval_revision"] == revision:
                return
            db.execute("""INSERT INTO notion_publications (run_id, approval_revision, data_source_id, draft,
                           attempt_id, result_sha256, evidence_sha256, confirmation_sha256, state, requested_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'WAITING_APPROVAL', ?)
                           ON CONFLICT(run_id) DO UPDATE SET approval_revision = excluded.approval_revision,
                           data_source_id = excluded.data_source_id, draft = excluded.draft,
                           attempt_id = excluded.attempt_id, result_sha256 = excluded.result_sha256,
                           evidence_sha256 = excluded.evidence_sha256, confirmation_sha256 = excluded.confirmation_sha256,
                           requested_at = excluded.requested_at""",
                       (run_id, revision, target, stamp.draft, stamp.attempt_id,
                        stamp.result_sha256, stamp.evidence_sha256, stamp.confirmation_sha256, timestamp()))
            self._event(db, run_id, revision, "WAITING_APPROVAL")
            for key in effect_keys:
                self._event(db, run_id, revision, "NOTION_PLANNED", effect_key=key)

    def decide(self, run_id: str, stamp: DraftStamp, revision: str, target: str, actor: str,
               decision: Decision) -> tuple[PublishOutcome, bool]:
        with self._connect(write=True) as db:
            row = db.execute("SELECT * FROM notion_publications WHERE run_id = ?", (run_id,)).fetchone()
            if (row is None or row["approval_revision"] != revision or row["data_source_id"] != target
                    or (row["draft"], row["attempt_id"], row["result_sha256"], row["evidence_sha256"], row["confirmation_sha256"])
                    != (stamp.draft, stamp.attempt_id, stamp.result_sha256, stamp.evidence_sha256, stamp.confirmation_sha256)):
                raise PublishError("publish_stale")
            if row["state"] != "WAITING_APPROVAL":
                return PublishOutcome(row["state"], row["meeting_page_id"], row["error_code"], row["meeting_url"]), False
            if decision == "approve" and self._draft(db, run_id).stamp != stamp:
                raise PublishError("publish_stale")
            state = "EXECUTING" if decision == "approve" else "REJECTED"
            now = timestamp()
            db.execute("""UPDATE notion_publications SET state = ?, actor = ?, decided_at = ?, finished_at = ?
                          WHERE run_id = ?""", (state, actor, now, now if decision == "reject" else None, run_id))
            self._event(db, run_id, revision, "APPROVED" if decision == "approve" else state)
            return PublishOutcome(state, None, None), decision == "approve"

    def record(self, run_id: str, revision: str, event: str, *, effect_key: str, page_id: str | None = None,
               error_code: str | None = None) -> None:
        with self._connect() as db:
            self._event(db, run_id, revision, event, effect_key=effect_key, page_id=page_id, error_code=error_code)

    def finish(self, run_id: str, revision: str, outcome: PublishOutcome) -> PublishOutcome:
        with self._connect() as db:
            updated = db.execute("""UPDATE notion_publications SET state = ?, meeting_page_id = ?, error_code = ?, meeting_url = ?,
                          finished_at = ?
                          WHERE run_id = ? AND approval_revision = ? AND state = 'EXECUTING'""",
                                 (outcome.state, outcome.meeting_page_id, outcome.error_code, outcome.meeting_url,
                                  timestamp(), run_id, revision))
            if updated.rowcount != 1:
                raise PublishError("publish_outcome_not_saved")
            self._event(db, run_id, revision, outcome.state, page_id=outcome.meeting_page_id, error_code=outcome.error_code)
        return outcome

    def status(self, run_id: str) -> PublishOutcome | None:
        if not _RUN.fullmatch(run_id):
            raise PublishError("publish_invalid_run")
        with self._connect() as db:
            row = db.execute("SELECT state, meeting_page_id, error_code, meeting_url FROM notion_publications WHERE run_id = ?",
                             (run_id,)).fetchone()
        return PublishOutcome(**dict(row)) if row is not None else None
