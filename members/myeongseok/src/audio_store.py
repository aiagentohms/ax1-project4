"""음성 원본·전사 응답·사람의 화자 확인을 재시작 가능한 장부에 보존한다."""

from __future__ import annotations

import json
import time
from typing import Any
from uuid import uuid4

from .audio_previews import initialize
from .speech_api import validate_utterances


class AudioStore:
    def __init__(self, archives: Any):
        self.archives, self.intakes, self.store = archives, archives.intakes, archives.store
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS audio_jobs(
                    intake TEXT PRIMARY KEY, job_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
                    raw_id TEXT NOT NULL, raw_digest TEXT NOT NULL, folder TEXT NOT NULL,
                    uploads INTEGER NOT NULL DEFAULT 0, polls INTEGER NOT NULL DEFAULT 0,
                    failures INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                    lease REAL NOT NULL DEFAULT 0, began REAL NOT NULL,
                    result TEXT, mapping TEXT, transcript_id TEXT, transcript_digest TEXT,
                    notice_attempts INTEGER NOT NULL DEFAULT 0, notice_due REAL NOT NULL DEFAULT 0,
                    notified INTEGER NOT NULL DEFAULT 0, last_error TEXT);
                CREATE TABLE IF NOT EXISTS audio_views(
                    nonce TEXT PRIMARY KEY, intake TEXT NOT NULL, actor TEXT NOT NULL,
                    view_id TEXT, expires REAL NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
            """)
        initialize(self.store)

    def get(self, intake: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM audio_jobs WHERE intake=?", (intake,)).fetchone()
        if row is None:
            raise ValueError("음성 요청이 없습니다.")
        return dict(row)

    def claim(self) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT a.* FROM drive_archives a JOIN slack_intakes i ON i.id=a.intake
                WHERE a.status='STORED' AND i.status='WAITING_TRANSCRIPTION'
                AND NOT EXISTS(SELECT 1 FROM audio_jobs j WHERE j.intake=a.intake)""").fetchall()
            for row in rows:
                db.execute(
                    "INSERT INTO audio_jobs(intake,job_id,raw_id,raw_digest,folder,began) VALUES(?,?,?,?,?,?)",
                    (
                        row["intake"],
                        str(uuid4()),
                        row["drive_id"],
                        row["digest"],
                        row["folder_id"],
                        now,
                    ),
                )
            db.execute(
                """UPDATE audio_jobs SET status='FAILED',last_error='TranscriptionDeadline'
                WHERE status IN ('PENDING','WAITING') AND (began<? OR polls>=720)""",
                (now - 3600,),
            )
            row = db.execute(
                """SELECT * FROM audio_jobs WHERE status IN ('PENDING','WAITING','PUBLISH')
                AND failures<4 AND due<=? AND lease<=? ORDER BY due,intake LIMIT 1""",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE audio_jobs SET lease=? WHERE intake=?", (now + 180, row["intake"]))
        return self.get(row["intake"])

    def update(self, intake: str, **values: Any) -> None:
        allowed = {
            "status",
            "uploads",
            "polls",
            "due",
            "lease",
            "result",
            "mapping",
            "transcript_id",
            "transcript_digest",
            "notified",
            "last_error",
        }
        if not values or set(values) - allowed:
            raise ValueError("허용되지 않은 음성 장부 필드")
        with self.store.connect() as db:
            db.execute(
                "UPDATE audio_jobs SET "
                + ",".join(key + "=?" for key in values)
                + " WHERE intake=?",
                (*values.values(), intake),
            )

    def fail(self, job: dict[str, Any], error: Exception) -> None:
        # 오류 원문에는 원본·경로·토큰이 섞일 수 있으므로 클래스명만 저장한다.
        count = job["failures"] + 1
        with self.store.connect() as db:
            changed = db.execute(
                """UPDATE audio_jobs SET failures=?,status=?,due=?,lease=0,last_error=?
                WHERE intake=? AND status NOT IN ('DONE','MAPPING','FAILED')""",
                (
                    count,
                    "FAILED" if count >= 4 or isinstance(error, ValueError) else job["status"],
                    time.time() + 30 * 2 ** (count - 1),
                    type(error).__name__,
                    job["intake"],
                ),
            ).rowcount
            if changed and (count >= 4 or isinstance(error, ValueError)):
                db.execute(
                    "UPDATE audio_jobs SET notified=0,notice_attempts=0,notice_due=0 WHERE intake=?",
                    (job["intake"],),
                )

    def can_map(self, intake: str, actor: str) -> tuple[dict[str, Any], dict[str, Any]]:
        row, job = self.intakes.get(intake), self.get(intake)
        details = json.loads(row["details"])
        if actor not in {row["uploader"], self.intakes.settings.admin, details["approver"]}:
            raise PermissionError("화자 확인 권한이 없습니다.")
        if job["status"] != "MAPPING" or row["status"] != "WAITING_TRANSCRIPTION":
            raise ValueError("화자 확인 대기 상태가 아닙니다.")
        return row, job

    def open_form(self, intake: str, actor: str) -> str:
        self.can_map(intake, actor)
        nonce = uuid4().hex
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO audio_views(nonce,intake,actor,expires) VALUES(?,?,?,?)",
                (nonce, intake, actor, time.time() + 1800),
            )
        return nonce

    def bind(self, nonce: str, view_id: str) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE audio_views SET view_id=? WHERE nonce=? AND view_id IS NULL",
                (view_id, nonce),
            )

    def save_mapping(self, nonce: str, view_id: str, actor: str, mapping: dict[str, str]) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            form = db.execute("SELECT * FROM audio_views WHERE nonce=?", (nonce,)).fetchone()
            if (
                form is None
                or form["actor"] != actor
                or form["view_id"] != view_id
                or form["expires"] < time.time()
            ):
                raise PermissionError("화자 확인 화면의 권한 또는 유효기간 오류")
            if form["consumed"]:
                return
            row = db.execute("SELECT * FROM slack_intakes WHERE id=?", (form["intake"],)).fetchone()
            job = db.execute(
                "SELECT * FROM audio_jobs WHERE intake=?", (form["intake"],)
            ).fetchone()
            if job["status"] != "MAPPING" or row["status"] != "WAITING_TRANSCRIPTION":
                raise ValueError("이미 처리된 화자 확인입니다.")
            if actor not in {
                row["uploader"],
                self.intakes.settings.admin,
                json.loads(row["details"])["approver"],
            }:
                raise PermissionError("현재 화자 확인 권한이 없습니다.")
            speakers = {
                str(item["speaker"]) for item in validate_utterances(json.loads(job["result"]))
            }
            attendees = set(json.loads(row["details"])["attendees"])
            if set(mapping) != speakers or any(
                value not in attendees | {"unknown"} for value in mapping.values()
            ):
                raise ValueError("실제 참석자 또는 이름 미확인만 선택할 수 있습니다.")
            db.execute(
                "UPDATE audio_jobs SET mapping=?,status='PUBLISH',due=0,lease=0 WHERE intake=?",
                (json.dumps(mapping), form["intake"]),
            )
            db.execute("UPDATE audio_views SET consumed=1 WHERE nonce=?", (nonce,))
            self.store.log(db, "AUDIO_SPEAKERS_CONFIRMED", form["intake"], actor)

    def publish_complete(self, intake: str) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM audio_jobs WHERE intake=?", (intake,)).fetchone()
            if job["status"] != "PUBLISH" or not job["transcript_id"]:
                raise ValueError("전사본 게시 상태가 아닙니다.")
            db.execute(
                "UPDATE drive_archives SET drive_id=?,digest=? WHERE intake=?",
                (job["transcript_id"], job["transcript_digest"], intake),
            )
            db.execute("UPDATE audio_jobs SET status='DONE',lease=0 WHERE intake=?", (intake,))
            db.execute(
                "UPDATE slack_intakes SET status='ARCHIVED' WHERE id=? AND status='WAITING_TRANSCRIPTION'",
                (intake,),
            )
            self.store.log(db, "AUDIO_TRANSCRIPT_READY", intake)
