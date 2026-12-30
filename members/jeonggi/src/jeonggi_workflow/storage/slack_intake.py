"""Slack 접수 대기와 결정을 원문 없이 보존하는 SQLite 저장소."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Literal
from uuid import uuid4

IntakeDecision = Literal["APPROVED", "REJECTED"]


@dataclass(frozen=True, slots=True)
class IntakeRun:
    run_id: str
    team_id: str
    user_id: str
    policy_version: str
    status: str
    expires_at: float
    view_id: str | None
    file_id: str | None
    meeting_date: str | None


class IntakeStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS slack_intake_runs (
                    run_id TEXT PRIMARY KEY,
                    shortcut_key TEXT NOT NULL UNIQUE,
                    team_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN (
                        'WAITING_APPROVAL', 'APPROVED', 'REJECTED', 'FAILED'
                    )),
                    expires_at REAL NOT NULL,
                    view_id TEXT UNIQUE,
                    file_id TEXT,
                    meeting_date TEXT
                );
                CREATE TABLE IF NOT EXISTS slack_intake_events (
                    sequence INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES slack_intake_runs(run_id),
                    kind TEXT NOT NULL,
                    recorded_at REAL NOT NULL
                );
            """)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    @staticmethod
    def _event(db: sqlite3.Connection, run_id: str, kind: str, at: float) -> None:
        db.execute(
            "INSERT INTO slack_intake_events (run_id, kind, recorded_at) VALUES (?, ?, ?)",
            (run_id, kind, at),
        )

    def begin(
        self, shortcut_key: str, team_id: str, user_id: str, policy_version: str
    ) -> str | None:
        run_id, now = uuid4().hex, time()
        with self._connect() as db:
            inserted = db.execute(
                """INSERT INTO slack_intake_runs
                   (run_id, shortcut_key, team_id, user_id, policy_version, status, expires_at)
                   VALUES (?, ?, ?, ?, ?, 'WAITING_APPROVAL', ?)
                   ON CONFLICT(shortcut_key) DO NOTHING""",
                (run_id, shortcut_key, team_id, user_id, policy_version, now + 1800),
            ).rowcount
            if not inserted:
                return None
            self._event(db, run_id, "WAITING_APPROVAL", now)
        return run_id

    def record_view(self, run_id: str, view_id: str) -> None:
        with self._connect() as db:
            changed = db.execute(
                """UPDATE slack_intake_runs SET view_id = ? WHERE run_id = ?
                   AND status = 'WAITING_APPROVAL' AND view_id IS NULL""",
                (view_id, run_id),
            ).rowcount
            if changed:
                self._event(db, run_id, "MODAL_OPENED", time())

    def fail_to_open(self, run_id: str) -> None:
        with self._connect() as db:
            changed = db.execute(
                """UPDATE slack_intake_runs SET status = 'FAILED' WHERE run_id = ?
                   AND status = 'WAITING_APPROVAL' AND view_id IS NULL""",
                (run_id,),
            ).rowcount
            if changed:
                self._event(db, run_id, "MODAL_OPEN_NOT_CONFIRMED", time())

    def get(self, run_id: str) -> IntakeRun | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT run_id, team_id, user_id, policy_version, status, expires_at,
                          view_id, file_id, meeting_date
                   FROM slack_intake_runs WHERE run_id = ?""",
                (run_id,),
            ).fetchone()
            return IntakeRun(**dict(row)) if row else None

    def decide(
        self, run: IntakeRun, decision: IntakeDecision, *,
        file_id: str | None = None, meeting_date: str | None = None,
    ) -> bool:
        # 결정과 감사 이력을 한 트랜잭션에 남겨 재전송에도 한 번만 확정한다.
        with self._connect() as db:
            return self._decide(db, run, decision, file_id, meeting_date)

    def _decide(
        self, db: sqlite3.Connection, run: IntakeRun, decision: IntakeDecision,
        file_id: str | None, meeting_date: str | None,
    ) -> bool:
        now = time()
        changed = db.execute(
            """UPDATE slack_intake_runs SET status = ?, file_id = ?, meeting_date = ?
               WHERE run_id = ? AND team_id = ? AND user_id = ? AND policy_version = ?
               AND view_id = ? AND status = 'WAITING_APPROVAL' AND expires_at > ?""",
            (decision, file_id, meeting_date, run.run_id, run.team_id, run.user_id,
             run.policy_version, run.view_id, now),
        ).rowcount
        if changed:
            self._event(db, run.run_id, decision, now)
        return bool(changed)
