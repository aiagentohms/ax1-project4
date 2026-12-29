"""공용 SQLite에 추출 슬롯, 고정 설정과 호출 메타데이터만 보관한다."""
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

from pydantic import ValidationError

from ..workflow.extract_contract import Completion, EvidenceDiagnostics, EvidenceNormalization, ModelIdentity, ModelProfile
from ..workflow.extract_input import ExtractionInput


def timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True, slots=True)
class Attempt:
    attempt_id: str
    request_key: str
    status: str
    result_sha256: str | None
    evidence_sha256: str | None


class ExtractionAudit:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS extraction_attempts (
                    run_id TEXT NOT NULL, profile TEXT NOT NULL, trial INTEGER NOT NULL CHECK (trial BETWEEN 1 AND 3),
                    attempt_id TEXT NOT NULL UNIQUE, request_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('RUNNING', 'SUCCEEDED', 'FAILED')),
                    meeting_id TEXT NOT NULL, source_run_id TEXT,
                    input_sha256 TEXT NOT NULL, transcript_sha256 TEXT NOT NULL,
                    prompt_version TEXT NOT NULL, schema_version TEXT NOT NULL,
                    runtime TEXT NOT NULL, requested_model TEXT NOT NULL, requested_settings TEXT NOT NULL,
                    provider TEXT, resolved_model TEXT, model_version TEXT, quantization TEXT,
                    started_at TEXT NOT NULL, model_started_at TEXT, finished_at TEXT,
                    elapsed_ms INTEGER, model_elapsed_ms INTEGER, model_load_ms INTEGER,
                    input_tokens INTEGER, output_tokens INTEGER, effective_effort TEXT,
                    result_sha256 TEXT, evidence_sha256 TEXT, error_code TEXT,
                    PRIMARY KEY(run_id, profile, trial)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS extraction_evidence_diagnostics (
                    attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES extraction_attempts(attempt_id),
                    details TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS extraction_evidence_normalizations (
                    attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES extraction_attempts(attempt_id),
                    details TEXT NOT NULL
                )
            """)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def claim(self, run_id: str, trial: int, attempt_id: str, request_key: str, request: ExtractionInput,
              profile: ModelProfile, prompt_version: str, schema_version: str) -> tuple[Attempt, bool]:
        # 오류가 난 주소나 비밀 설정도 기록하지 않도록 URL은 감사 필드에서 제외한다.
        settings = profile.model_dump_json(exclude={"alias", "runtime", "model_id", "base_url"})
        with self._db() as db:
            created = db.execute("""
                INSERT INTO extraction_attempts (
                    run_id, profile, trial, attempt_id, request_key, status, meeting_id, source_run_id,
                    input_sha256, transcript_sha256, prompt_version, schema_version,
                    runtime, requested_model, requested_settings, started_at
                ) VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, profile, trial) DO NOTHING
                """, (run_id, profile.alias, trial, attempt_id, request_key, request.meeting.meeting_id,
                      request.source_run_id, request.input_sha256, request.transcript_sha256, prompt_version,
                      schema_version, profile.runtime, profile.model_id, settings, timestamp())).rowcount == 1
            row = db.execute("""SELECT attempt_id, request_key, status, result_sha256, evidence_sha256
                                FROM extraction_attempts WHERE run_id = ? AND profile = ? AND trial = ?""",
                             (run_id, profile.alias, trial)).fetchone()
            return Attempt(**dict(row)), created

    def completed_extraction(self, attempt_id: str, request: ExtractionInput, prompt_version: str,
                             schema_version: str) -> Attempt | None:
        with self._db() as db:
            row = db.execute("""SELECT attempt_id, request_key, status, result_sha256, evidence_sha256
                                FROM extraction_attempts WHERE attempt_id = ? AND status = 'SUCCEEDED'
                                AND meeting_id = ? AND source_run_id IS ? AND input_sha256 = ?
                                AND transcript_sha256 = ? AND prompt_version = ? AND schema_version = ?""",
                             (attempt_id, request.meeting.meeting_id, request.source_run_id, request.input_sha256,
                              request.transcript_sha256, prompt_version, schema_version)).fetchone()
        return Attempt(**dict(row)) if row else None

    def record_model(self, attempt_id: str, identity: ModelIdentity) -> None:
        with self._db() as db:
            updated = db.execute("""UPDATE extraction_attempts SET provider = ?, resolved_model = ?, model_version = ?,
                                  quantization = ?, model_started_at = ? WHERE attempt_id = ? AND status = 'RUNNING'""",
                                 (identity.provider, identity.model, identity.version, identity.quantization,
                                  timestamp(), attempt_id)).rowcount
            if updated != 1:
                raise sqlite3.IntegrityError("선점된 추출 시도가 없습니다.")

    def latest_failed_attempt(self, run_id: str, profile: str) -> dict[str, object] | None:
        with self._db() as db:
            row = db.execute("""
                SELECT a.trial, a.error_code, d.details
                FROM extraction_attempts a LEFT JOIN extraction_evidence_diagnostics d USING (attempt_id)
                WHERE a.run_id = ? AND a.source_run_id = a.run_id AND a.profile = ? AND a.status = 'FAILED'
                ORDER BY a.trial DESC LIMIT 1
            """, (run_id, profile)).fetchone()
        if row is None:
            return None
        diagnostic = None
        if row["details"] is not None and row["error_code"] == "extract_invalid_evidence":
            try:
                diagnostic = EvidenceDiagnostics.model_validate_json(row["details"]).model_dump(mode="json")
            except ValidationError:
                # 진단 행이 손상돼도 원문이나 임의 데이터를 반환하지 않는다.
                pass
        return {"trial": row["trial"], "error_code": row["error_code"], "evidence_diagnostics": diagnostic}

    def finish(self, attempt_id: str, elapsed_ms: int, model_elapsed_ms: int | None, completion: Completion | None,
               *, artifacts: tuple[str, str | None] | None = None, error_code: str | None = None,
               evidence_diagnostics: EvidenceDiagnostics | None = None,
               evidence_normalization: EvidenceNormalization | None = None) -> None:
        result_sha, evidence_sha = artifacts if artifacts is not None else (None, None)
        with self._db() as db:
            updated = db.execute("""
                UPDATE extraction_attempts SET status = ?, finished_at = ?, elapsed_ms = ?, model_elapsed_ms = ?,
                    model_load_ms = ?, input_tokens = ?, output_tokens = ?, effective_effort = ?,
                    result_sha256 = ?, evidence_sha256 = ?, error_code = ?
                WHERE attempt_id = ? AND status = 'RUNNING'
                """, ("SUCCEEDED" if artifacts is not None else "FAILED", timestamp(), elapsed_ms, model_elapsed_ms,
                      completion.load_ms if completion else None, completion.input_tokens if completion else None,
                      completion.output_tokens if completion else None, completion.effective_effort if completion else None,
                      result_sha, evidence_sha, error_code, attempt_id)).rowcount
            if updated != 1:
                raise sqlite3.IntegrityError("추출 완료를 같은 시도에 기록하지 못했습니다.")
            if artifacts is None and error_code == "extract_invalid_evidence" and evidence_diagnostics is not None:
                db.execute("INSERT INTO extraction_evidence_diagnostics (attempt_id, details) VALUES (?, ?)",
                           (attempt_id, evidence_diagnostics.model_dump_json()))
            if evidence_normalization is not None:
                db.execute("INSERT INTO extraction_evidence_normalizations (attempt_id, details) VALUES (?, ?)",
                           (attempt_id, evidence_normalization.model_dump_json()))
