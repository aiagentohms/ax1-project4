"""화자 확인과 추출 대기를 같은 실행으로 보존한다."""
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Literal

from .drive_intake import DriveStore, drive_policy

ReviewStatus = Literal["WAITING", "QUEUED", "RUNNING", "SUCCEEDED", "FAILED"]


@dataclass(frozen=True, slots=True)
class ReviewJob:
    run_id: str
    revision: str
    samples: str
    status: ReviewStatus
    confirmation: str | None
    profile_key: str | None
    error_code: str | None
    draft: str | None


_FIELDS = "run_id, revision, samples, status, confirmation, profile_key, error_code, draft"


class SpeakerReviewStore(DriveStore):
    def __init__(self, path: Path, folder_id: str) -> None:
        super().__init__(path)
        self.folder_id = folder_id
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS speaker_review_jobs (
                run_id TEXT PRIMARY KEY REFERENCES drive_transcription_jobs(run_id),
                folder_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                samples TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('WAITING', 'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED')),
                confirmation TEXT,
                confirmed_at REAL,
                profile_key TEXT,
                error_code TEXT,
                draft TEXT
            )""")

    def finish_ready(self, run_id: str, revision: str, samples: str) -> None:
        # 전사 성공과 화자 확인 대기를 한 커밋에 기록한다. 이전 승인 정책은 승격하지 않는다.
        with self._connect() as db:
            authorized = db.execute("""
                SELECT 1 FROM drive_copy_jobs c JOIN slack_intake_runs r ON r.run_id = c.run_id
                WHERE c.run_id = ? AND c.folder_id = ? AND c.status = 'CONFIRMED'
                  AND r.status = 'APPROVED' AND r.policy_version = ?
            """, (run_id, self.folder_id, drive_policy(self.folder_id, transcribe=True, speaker_review=True))).fetchone()
            if not authorized or not self._finish_transcription(db, run_id, None):
                raise sqlite3.IntegrityError("화자 확인 전이 조건 불충족")
            db.execute("""INSERT INTO speaker_review_jobs (run_id, folder_id, revision, samples, status)
                          VALUES (?, ?, ?, ?, 'WAITING')""", (run_id, self.folder_id, revision, samples))
            self._event(db, run_id, "SPEAKER_REVIEW_WAITING", time())

    def get_review(self, run_id: str) -> ReviewJob | None:
        with self._connect() as db:
            row = db.execute(f"SELECT {_FIELDS} FROM speaker_review_jobs WHERE folder_id = ? AND run_id = ?",
                             (self.folder_id, run_id)).fetchone()
        return ReviewJob(**dict(row)) if row else None

    def requeue_failed_drive_download(self, run_id: str, *, drive_file_id: str, approved_sha256: str) -> bool:
        """운영자가 재검증한 원본의 다운로드 실패만 한 번 큐로 돌린다."""
        now = time()
        with self._connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'speech_audit_events'").fetchone() is None:
                return False
            changed = db.execute("""
                UPDATE drive_transcription_jobs AS t
                SET status = 'QUEUED', queued_at = ?, started_at = NULL, finished_at = NULL, error_code = NULL
                WHERE t.run_id = ? AND t.drive_file_id = ? AND t.source_sha256 = ? AND t.drive_version IS NOT NULL
                  AND t.status = 'FAILED' AND t.error_code = 'drive_original_changed'
                  AND EXISTS (SELECT 1 FROM drive_copy_jobs c JOIN slack_intake_runs r ON c.run_id = r.run_id
                              WHERE c.run_id = t.run_id AND c.drive_file_id = t.drive_file_id AND c.folder_id = ?
                                AND c.status = 'CONFIRMED' AND r.status = 'APPROVED' AND r.policy_version = ?)
                  AND NOT EXISTS (SELECT 1 FROM speaker_review_jobs s WHERE s.run_id = t.run_id)
                  AND NOT EXISTS (SELECT 1 FROM slack_intake_events e WHERE e.run_id = t.run_id
                                    AND e.kind = 'DRIVE_DOWNLOAD_RETRY_REQUESTED')
                  AND (SELECT COUNT(*) FROM speech_audit_events a WHERE a.run_id = t.run_id) = 2
                  AND EXISTS (SELECT 1 FROM speech_audit_events a WHERE a.run_id = t.run_id AND a.stage = 'drive_download'
                               AND a.state = 'STARTED' AND a.input_sha256 = t.source_sha256)
                  AND EXISTS (SELECT 1 FROM speech_audit_events a WHERE a.run_id = t.run_id AND a.stage = 'drive_download'
                               AND a.state = 'FAILED' AND a.error_code = 'drive_original_changed'
                               AND a.input_sha256 = t.source_sha256)
            """, (now, run_id, drive_file_id, approved_sha256, self.folder_id,
                  drive_policy(self.folder_id, transcribe=True, speaker_review=True))).rowcount
            if changed:
                self._event(db, run_id, "DRIVE_DOWNLOAD_RETRY_REQUESTED", now)
            return changed == 1

    def list_reviews(self) -> list[dict[str, str]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT v.run_id, v.status FROM speaker_review_jobs v JOIN drive_transcription_jobs t ON t.run_id = v.run_id
                WHERE v.folder_id = ? ORDER BY (v.status = 'WAITING') DESC, t.finished_at DESC, v.run_id LIMIT 40
            """, (self.folder_id,))]

    def confirm_review(self, run_id: str, revision: str, confirmation: str, profile_key: str) -> bool:
        now = time()
        with self._connect() as db:
            changed = db.execute("""
                UPDATE speaker_review_jobs SET status = 'QUEUED', confirmation = ?, confirmed_at = ?, profile_key = ?
                WHERE folder_id = ? AND run_id = ? AND revision = ? AND status = 'WAITING'
            """, (confirmation, now, profile_key, self.folder_id, run_id, revision)).rowcount
            if changed:
                self._event(db, run_id, "SPEAKER_REVIEW_CONFIRMED", now)
                return True
            return db.execute("""
                SELECT 1 FROM speaker_review_jobs WHERE folder_id = ? AND run_id = ? AND revision = ?
                  AND confirmation = ? AND profile_key = ? AND status <> 'WAITING'
            """, (self.folder_id, run_id, revision, confirmation, profile_key)).fetchone() is not None

    def claim_review(self) -> ReviewJob | None:
        with self._connect() as db:
            row = db.execute(f"""UPDATE speaker_review_jobs SET status = 'RUNNING'
                WHERE run_id = (SELECT run_id FROM speaker_review_jobs WHERE folder_id = ? AND status = 'QUEUED'
                                ORDER BY confirmed_at, run_id LIMIT 1) AND status = 'QUEUED'
                RETURNING {_FIELDS}
            """, (self.folder_id,)).fetchone()
            if row:
                self._event(db, row["run_id"], "DRAFT_EXTRACTION_STARTED", time())
                return ReviewJob(**dict(row))
        return None

    def finish_review(self, run_id: str, *, draft: str | None, error_code: str | None) -> None:
        status = "SUCCEEDED" if error_code is None and draft is not None else "FAILED"
        with self._connect() as db:
            changed = db.execute("""
                UPDATE speaker_review_jobs SET status = ?, draft = ?, error_code = ?
                WHERE folder_id = ? AND run_id = ? AND status = 'RUNNING'
            """, (status, draft, error_code, self.folder_id, run_id)).rowcount
            if changed:
                self._event(db, run_id, f"DRAFT_EXTRACTION_{status}", time())

    def failed_attempt_matches(self, job: ReviewJob, *, alias: str, model: str, input_digest: str,
                               prompt_version: str, schema_version: str) -> bool:
        with self._connect() as db:
            return db.execute("""
                SELECT 1 FROM extraction_attempts a
                JOIN drive_transcription_jobs t ON t.run_id = a.run_id
                JOIN drive_copy_jobs c ON c.run_id = a.run_id
                JOIN slack_intake_runs r ON r.run_id = a.run_id
                WHERE a.run_id = ? AND a.source_run_id = a.run_id AND a.profile = ? AND a.trial = 1
                  AND a.status = 'FAILED' AND a.error_code = ? AND a.runtime = 'basalt'
                  AND a.requested_model = ?
                  AND ((a.error_code = 'basalt_start_exited' AND a.provider IS NULL AND a.resolved_model IS NULL
                        AND a.input_tokens IS NULL AND a.output_tokens IS NULL
                        AND a.result_sha256 IS NULL AND a.evidence_sha256 IS NULL)
                    OR (a.error_code <> 'basalt_start_exited' AND a.provider = 'basalt-local'
                        AND a.resolved_model = a.requested_model))
                  AND a.input_sha256 = ? AND a.transcript_sha256 = ?
                  AND a.prompt_version = ? AND a.schema_version = ?
                  AND t.status = 'SUCCEEDED' AND c.folder_id = ? AND c.status = 'CONFIRMED'
                  AND r.status = 'APPROVED' AND r.policy_version = ?
            """, (job.run_id, alias, job.error_code, model, input_digest, job.revision, prompt_version, schema_version,
                  self.folder_id, drive_policy(self.folder_id, transcribe=True, speaker_review=True))).fetchone() is not None

    def finish_retry(self, job: ReviewJob, *, alias: str, input_digest: str, draft: str) -> bool:
        # 기존 실패 시도는 그대로 둔다. 검증된 두 번째 시도만 같은 화면에 연결한다.
        with self._connect() as db:
            changed = db.execute("""
                UPDATE speaker_review_jobs SET status = 'SUCCEEDED', draft = ?, error_code = NULL
                WHERE folder_id = ? AND run_id = ? AND status = 'FAILED' AND draft IS NULL
                  AND revision = ? AND profile_key = ? AND confirmation = ? AND error_code = ?
                  AND EXISTS (SELECT 1 FROM extraction_attempts a WHERE a.run_id = speaker_review_jobs.run_id
                      AND a.profile = ? AND a.trial = 2 AND a.status = 'SUCCEEDED'
                      AND a.input_sha256 = ? AND a.transcript_sha256 = speaker_review_jobs.revision
                      AND a.result_sha256 IS NOT NULL AND a.evidence_sha256 IS NOT NULL)
            """, (draft, self.folder_id, job.run_id, job.revision, job.profile_key, job.confirmation,
                  job.error_code, alias, input_digest)).rowcount
            if changed:
                self._event(db, job.run_id, "DRAFT_EXTRACTION_RETRY_SUCCEEDED", time())
            return changed == 1
