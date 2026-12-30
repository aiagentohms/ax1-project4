"""원문을 복제하지 않는 전사 단계별 메타데이터 감사 기록."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from ..workflow.speech import SpeechError, StageEvent


class SpeechAudit:
    def __init__(self, path: Path) -> None:
        self.path = path

    def record(self, event: StageEvent) -> None:
        # 기존 접수·Drive 테이블은 건드리지 않고 엔진 실행 전후에만 짧게 기록한다.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS speech_audit_events (
                        sequence INTEGER PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        input_sha256 TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        state TEXT NOT NULL CHECK (state IN ('STARTED', 'SUCCEEDED', 'FAILED')),
                        occurred_at TEXT NOT NULL,
                        model TEXT,
                        audio_ms INTEGER,
                        elapsed_ms INTEGER,
                        error_code TEXT
                    )
                """)
                db.execute("""
                    INSERT INTO speech_audit_events (
                        run_id, input_sha256, stage, state, occurred_at, model, audio_ms, elapsed_ms, error_code
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (event.run_id, event.input_sha256, event.stage, event.state, event.occurred_at,
                      event.model, event.audio_ms, event.elapsed_ms, event.error_code))
        except (OSError, sqlite3.Error) as error:
            raise SpeechError("speech_audit_write_failed") from error
