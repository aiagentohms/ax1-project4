"""명시적으로 DM을 허용한 실행과 Slack 검토 결정을 같은 SQLite에 보존한다."""
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from time import time
from typing import Literal

from ..config import SlackSettings
from .slack_intake import IntakeRun, IntakeStore

ViewKind = Literal["speaker", "notion", "edit"]
Choice = Literal["approve", "reject"]


@dataclass(frozen=True, slots=True)
class DMRun:
    run_id: str
    delivery: str
    channel: str | None
    message_ts: str | None
    last_render: str | None
    samples: str
    sample_revision: str | None
    notice: str | None
    copy_state: str
    watch_expires: float | None
    speech_state: str | None
    speech_error: str | None
    review_state: str | None
    review_error: str | None
    revision: str | None
    decision_pending: int
    edit_version: int = 0


@dataclass(frozen=True, slots=True)
class ReviewView:
    ticket: str
    run_id: str
    kind: ViewKind
    expires_at: float
    view_id: str
    revision: str
    nonce: str | None
    state: str
    decision: Choice | None


# DM 대상은 서명된 intake의 팀·사용자와 승인 당시 앱으로 고정한다.
_ROWS = """SELECT d.run_id, d.delivery, d.channel, d.message_ts, d.last_render, d.samples,
                  d.sample_revision, d.notice, c.status AS copy_state, w.expires_at AS watch_expires,
                  t.status AS speech_state, t.error_code AS speech_error, v.status AS review_state,
                  v.error_code AS review_error, v.revision,
                  (SELECT count(*) FROM slack_intake_events e WHERE e.run_id = d.run_id AND e.kind = 'SLACK_DRAFT_EDITED') AS edit_version,
                  EXISTS (SELECT 1 FROM slack_review_views x WHERE x.run_id = d.run_id AND x.state IN ('QUEUED', 'RUNNING'))
                      AS decision_pending
           FROM slack_review_dms d JOIN slack_intake_runs r ON r.run_id = d.run_id
           JOIN drive_copy_jobs c ON c.run_id = d.run_id
           LEFT JOIN drive_watches w ON w.folder_id = c.folder_id
           LEFT JOIN drive_transcription_jobs t ON t.run_id = d.run_id
           LEFT JOIN speaker_review_jobs v ON v.run_id = d.run_id AND v.folder_id = c.folder_id
           WHERE r.team_id = ? AND r.user_id = ? AND d.app_id = ? AND c.folder_id = ?
                 AND r.status = 'APPROVED'"""
_VIEW = "ticket, run_id, kind, expires_at, view_id, revision, nonce, state, decision"


def authorize_dm(db: sqlite3.Connection, run: IntakeRun, app_id: str) -> None:
    # 접수 승인·복사 예약과 같은 트랜잭션에서만 호출한다.
    db.execute("INSERT INTO slack_review_dms (run_id, app_id) VALUES (?, ?)", (run.run_id, app_id))
    IntakeStore._event(db, run.run_id, "SLACK_DM_AUTHORIZED", time())


class SlackReviewStore(IntakeStore):
    def __init__(self, path: Path, settings: SlackSettings, folder_id: str) -> None:
        super().__init__(path)
        self.team_id = settings.team_id
        self.user_id = settings.approver_user_id
        self.app_id = settings.app_id
        self.folder_id = folder_id
        self._scope = (self.team_id, self.user_id, self.app_id, folder_id)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS slack_review_dms (
                    run_id TEXT PRIMARY KEY REFERENCES slack_intake_runs(run_id),
                    app_id TEXT NOT NULL,
                    delivery TEXT NOT NULL DEFAULT 'PENDING',
                    channel TEXT, message_ts TEXT, last_render TEXT,
                    samples TEXT NOT NULL DEFAULT 'LOCAL_ONLY',
                    sample_revision TEXT, sample_files TEXT, notice TEXT,
                    UNIQUE (channel, message_ts)
                );
                CREATE TABLE IF NOT EXISTS slack_review_views (
                    ticket TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES slack_review_dms(run_id),
                    kind TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    view_id TEXT UNIQUE, revision TEXT, nonce TEXT,
                    state TEXT NOT NULL DEFAULT 'OPENING', decision TEXT
                );
                CREATE INDEX IF NOT EXISTS slack_review_views_queue ON slack_review_views(state, run_id);
            """)

    def get_dm(self, run_id: str) -> DMRun | None:
        with self._connect() as db:
            row = db.execute(_ROWS + " AND d.run_id = ?", (*self._scope, run_id)).fetchone()
        return DMRun(**dict(row)) if row else None

    def dms(self) -> list[DMRun]:
        with self._connect() as db:
            return [DMRun(**dict(row)) for row in db.execute(_ROWS + " AND d.delivery IN ('PENDING','ACTIVE')",
                                                            self._scope)]

    def claim_dm(self, run_id: str) -> bool:
        with self._connect() as db:
            return bool(db.execute("UPDATE slack_review_dms SET delivery = 'POSTING' WHERE run_id = ? AND delivery = 'PENDING'",
                                   (run_id,)).rowcount)

    def track_channel(self, run_id: str, channel: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE slack_review_dms SET channel = ? WHERE run_id = ? AND delivery = 'POSTING'", (channel, run_id))

    def finish_dm(self, run_id: str, render: str, ts: str | None) -> None:
        with self._connect() as db:
            db.execute("UPDATE slack_review_dms SET delivery = ?, message_ts = ?, last_render = ? WHERE run_id = ?",
                       ("ACTIVE" if ts else "MANUAL_REQUIRED", ts, render, run_id))
            self._event(db, run_id, "SLACK_DM_VERIFIED" if ts else "SLACK_DM_UNVERIFIED", time())

    def claim_update(self, run_id: str, render: str, previous: str | None) -> bool:
        # 같은 상태를 폴링할 때 동일 내용으로 무한 재전송하지 않는다.
        with self._connect() as db:
            return bool(db.execute("""UPDATE slack_review_dms SET last_render = ? WHERE run_id = ?
                  AND delivery = 'ACTIVE' AND last_render IS ? AND last_render IS NOT ?""",
                                   (render, run_id, previous, render)).rowcount)

    def audit(self, run_id: str, event: str) -> None:
        with self._connect() as db:
            self._event(db, run_id, event, time())

    def notice(self, run_id: str, code: str | None) -> None:
        with self._connect() as db:
            db.execute("UPDATE slack_review_dms SET notice = ? WHERE run_id = ?", (code, run_id))

    def approve_samples(self, run_id: str, revision: str) -> None:
        with self._connect() as db:
            changed = db.execute("""UPDATE slack_review_dms SET samples = 'QUEUED', sample_revision = ? WHERE run_id = ?
                      AND delivery = 'ACTIVE' AND samples = 'LOCAL_ONLY' AND EXISTS (
                          SELECT 1 FROM speaker_review_jobs v WHERE v.run_id = slack_review_dms.run_id
                          AND v.revision = ? AND v.status = 'WAITING')""", (revision, run_id, revision)).rowcount
            if changed:
                self._event(db, run_id, "SLACK_SAMPLES_APPROVED", time())

    def claim_samples(self, run_id: str) -> bool:
        with self._connect() as db:
            return bool(db.execute("UPDATE slack_review_dms SET samples = 'SENDING' WHERE run_id = ? AND samples = 'QUEUED'",
                                   (run_id,)).rowcount)

    def finish_samples(self, run_id: str, state: str, file_ids: tuple[str, ...] = ()) -> None:
        with self._connect() as db:
            db.execute("UPDATE slack_review_dms SET samples = ?, sample_files = ? WHERE run_id = ? AND samples = 'SENDING'",
                       (state, json.dumps(file_ids), run_id))
            self._event(db, run_id, f"SLACK_SAMPLES_{state}", time())

    def reserve_view(self, run_id: str, ticket: str, kind: ViewKind) -> bool:
        with self._connect() as db:
            return bool(db.execute("""INSERT INTO slack_review_views (ticket, run_id, kind, expires_at)
                 VALUES (?, ?, ?, ?) ON CONFLICT(ticket) DO NOTHING""", (ticket, run_id, kind, time() + 900)).rowcount)

    def bind_view(self, ticket: str, view_id: str, revision: str, nonce: str | None) -> None:
        with self._connect() as db:
            db.execute("""UPDATE slack_review_views SET state = 'OPEN', view_id = ?, revision = ?, nonce = ?
                          WHERE ticket = ? AND state = 'OPENING'""", (view_id, revision, nonce, ticket))

    def get_view(self, ticket: str) -> ReviewView | None:
        with self._connect() as db:
            row = db.execute(f"SELECT {_VIEW} FROM slack_review_views WHERE ticket = ? AND view_id IS NOT NULL",
                             (ticket,)).fetchone()
        return ReviewView(**dict(row)) if row else None

    def finish_speaker(self, view: ReviewView) -> None:
        with self._connect() as db:
            changed = db.execute("UPDATE slack_review_views SET state = 'DONE' WHERE ticket = ? AND state = 'OPEN'",
                                 (view.ticket,)).rowcount
            if changed:
                self._event(db, view.run_id, "SLACK_SPEAKERS_SUBMITTED", time())

    def hold_publication(self, view: ReviewView) -> bool:
        with self._connect() as db:
            if not db.execute("""UPDATE slack_review_views SET state='DONE' WHERE ticket=? AND kind='notion'
                    AND state='OPEN' AND expires_at>? AND EXISTS (SELECT 1 FROM notion_publications
                    WHERE run_id=? AND approval_revision=? AND state='WAITING_APPROVAL')""",
                    (view.ticket, time(), view.run_id, view.revision)).rowcount:
                return False
            db.execute("UPDATE slack_review_dms SET notice='publish_held' WHERE run_id=?", (view.run_id,))
            self._event(db, view.run_id, "SLACK_PUBLICATION_HELD", time())
            return True

    def queue_decision(self, view: ReviewView, decision: Choice) -> bool:
        with self._connect() as db:
            changed = db.execute("""UPDATE slack_review_views SET state = 'QUEUED', decision = ?
                        WHERE ticket = ? AND state = 'OPEN' AND expires_at > ?""", (decision, view.ticket, time())).rowcount
            if changed:
                self._event(db, view.run_id, f"SLACK_PUBLICATION_{decision.upper()}_QUEUED", time())
                return True
            row = db.execute("SELECT state FROM slack_review_views WHERE ticket = ?", (view.ticket,)).fetchone()
            return bool(row and row["state"] != "OPEN")

    def claim_decision(self) -> ReviewView | None:
        with self._connect() as db:
            row = db.execute(f"""UPDATE slack_review_views SET state = 'RUNNING' WHERE ticket = (
                SELECT v.ticket FROM slack_review_views v JOIN slack_review_dms d ON d.run_id = v.run_id
                JOIN slack_intake_runs r ON r.run_id = d.run_id JOIN drive_copy_jobs c ON c.run_id = d.run_id
                WHERE v.state = 'QUEUED' AND v.kind = 'notion' AND d.delivery = 'ACTIVE'
                AND r.status = 'APPROVED' AND r.team_id = ? AND r.user_id = ? AND d.app_id = ? AND c.folder_id = ?
                ORDER BY v.expires_at, v.ticket LIMIT 1
                ) AND state = 'QUEUED' RETURNING {_VIEW}""", self._scope).fetchone()
        return ReviewView(**dict(row)) if row else None

    def finish_decision(self, view: ReviewView, *, code: str | None) -> None:
        with self._connect() as db:
            db.execute("UPDATE slack_review_views SET state = ? WHERE ticket = ? AND state = 'RUNNING'",
                       ("FAILED" if code else "DONE", view.ticket))
            db.execute("UPDATE slack_review_dms SET notice = ? WHERE run_id = ?", (code, view.run_id))
            self._event(db, view.run_id, "SLACK_PUBLICATION_DECISION_FAILED" if code else "SLACK_PUBLICATION_DECISION_APPLIED", time())
