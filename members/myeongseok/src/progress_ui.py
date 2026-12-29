"""업무 상태를 바꾸지 않고 Slack 스레드의 진행 메시지만 갱신한다."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.concurrency import run_in_threadpool


def phase(row: dict[str, Any]) -> tuple[str, str, bool] | None:
    status, audio, extract = row["status"], row["audio"], row["extract"]
    review, registration = row["review"], row["registration"]
    if registration in {"SUCCEEDED", "COMPENSATED", "MANUAL_REQUIRED"}:
        return {
            "SUCCEEDED": ("registered", "✅ 승인된 업무 등록 완료", False),
            "COMPENSATED": ("compensated", "⚠️ 등록 실패 · 생성 항목 되돌리기 완료", False),
            "MANUAL_REQUIRED": ("manual", "⚠️ 외부 등록 상태를 관리자가 확인해야 합니다", False),
        }[registration]
    if review == "REJECTED" or status == "REJECTED":
        return "rejected", "⏹️ 전체 등록 거절 완료 · 보관 원본은 유지됩니다", False
    if review == "APPROVAL_FAILED":
        return "approval-failed", "⚠️ 승인 처리 중단 · 관리자 확인 필요", False
    if review == "APPROVAL_QUEUED":
        return "approving", "⏳ 최종 승인 처리 중", True
    if registration == "COMPENSATING":
        return "compensating", "⏳ 등록 실패 항목을 되돌리는 중", True
    if registration in {"RUNNING", "RETRY", "READY", "WAITING_APPROVAL"}:
        return "registering", "⏳ Notion·Calendar 등록 처리 중", True
    if review == "APPROVED":
        return "approved", "✅ 최종 승인 완료 · 외부 등록 실행 여부는 별도 확인", False
    if extract in {"FAILED", "MANUAL_REQUIRED"}:
        return "extract-failed", "⚠️ AI 추출 중단 · 자동 유료 재호출하지 않습니다", False
    if extract in {"WAITING_REVIEW"} or status == "WAITING_REVIEW":
        return "reviewing", "✋ AI 추출 완료 · 사람의 최종 검토·승인 대기", False
    if extract in {"PENDING", "RUNNING", "RETRY", "LLM_STARTED", "REPLY_SAVED"}:
        return "extracting", "⏳ AI가 할 일·결정·미결을 추출·검증하는 중", True
    if audio == "FAILED":
        return "audio-failed", "⚠️ 음성 처리 중단 · 작업 상태 확인 필요", False
    if audio == "MAPPING":
        if row["samples_pending"]:
            return "samples", "⏳ 화자별 음성 샘플 준비 중", True
        return "speakers", "✋ 음성 전사 완료 · 듣고 화자 이름 확인 대기", False
    if audio == "PUBLISH":
        return "transcript", "⏳ 확인한 화자 이름으로 전사본을 Drive에 저장 중", True
    if status == "ARCHIVED":
        return "extract-waiting", "⏳ AI 추출 시작 대기", True
    if audio in {"PENDING", "WAITING"} or status == "WAITING_TRANSCRIPTION":
        return "transcribing", "⏳ 음성 전사·화자 구분 처리 중", True
    if row["archive"] == "FAILED" or status == "FAILED":
        return "archive-failed", "⚠️ 접수·원본 보관 중단 · 관리자 확인 필요", False
    if status == "APPROVED_FOR_PROCESSING":
        return "archiving", "⏳ 승인한 원본을 Drive에 보관하는 중", True
    return None


class Progress:
    def __init__(self, store: Any):
        self.store = store
        self.next_poll = 0.0
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS progress_messages(
                intake TEXT PRIMARY KEY, message_ts TEXT, phase TEXT NOT NULL,
                began REAL NOT NULL, sent REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                dirty INTEGER NOT NULL DEFAULT 1,
                disabled INTEGER NOT NULL DEFAULT 0, last_error TEXT)""")

    def next(self) -> dict[str, Any] | None:
        now = time.time()
        if now < self.next_poll:
            return None
        self.next_poll = now + 2
        with self.store.connect() as db:
            rows = db.execute("""SELECT i.id,i.channel,i.message_ts,i.status,
                a.status AS archive,j.status AS audio,e.status AS extract,
                r.status AS review,b.status AS registration,
                CASE WHEN j.status='MAPPING' AND (
                    NOT EXISTS(SELECT 1 FROM audio_preview_batches pb WHERE pb.intake=i.id)
                    OR EXISTS(SELECT 1 FROM audio_previews p WHERE p.intake=i.id
                        AND p.status IN ('PENDING','RUNNING','RETRY'))) THEN 1 ELSE 0 END AS samples_pending
                FROM slack_intakes i LEFT JOIN drive_archives a ON a.intake=i.id
                LEFT JOIN audio_jobs j ON j.intake=i.id
                LEFT JOIN live_extractions e ON e.intake=i.id
                LEFT JOIN human_reviews r ON r.intake=i.id
                LEFT JOIN registration_batches b ON b.rowid=(SELECT latest.rowid
                    FROM registration_batches latest WHERE latest.intake=i.id
                    ORDER BY latest.rowid DESC LIMIT 1)
                WHERE i.message_ts IS NOT NULL ORDER BY i.rowid DESC""").fetchall()
            for raw in rows:
                row = dict(raw)
                current = phase(row)
                if current is None:
                    continue
                key, label, active = current
                saved = db.execute(
                    "SELECT * FROM progress_messages WHERE intake=?", (row["id"],)
                ).fetchone()
                # 기동 시 과거 완료·사람 대기 건을 일괄 소급 안내하지 않는다.
                if saved is None:
                    if not active:
                        continue
                    db.execute(
                        "INSERT INTO progress_messages(intake,phase,began) VALUES(?,?,?)",
                        (row["id"], key, now),
                    )
                    saved = db.execute(
                        "SELECT * FROM progress_messages WHERE intake=?", (row["id"],)
                    ).fetchone()
                saved = dict(saved)
                if saved["disabled"]:
                    continue
                if key != saved["phase"]:
                    db.execute(
                        "UPDATE progress_messages SET phase=?,began=?,attempts=0,due=0,dirty=1 WHERE intake=?",
                        (key, now, row["id"]),
                    )
                    saved.update(phase=key, began=now, attempts=0, due=0)
                    changed = True
                else:
                    changed = bool(saved["dirty"])
                if saved["attempts"] >= 4 or saved["due"] > now:
                    continue
                if not changed and (not active or now - saved["sent"] < 60):
                    continue
                minutes = int((now - saved["began"]) // 60)
                suffix = f"\n이 단계 표시 후 {minutes}분 경과" if active and minutes else ""
                if active:
                    stamp = datetime.fromtimestamp(now, timezone(timedelta(hours=9))).strftime(
                        "%H:%M:%S"
                    )
                    suffix += f"\n최근 상태 확인 {stamp} (한국시간)"
                message = label + suffix
                db.execute(
                    "UPDATE progress_messages SET attempts=attempts+1,due=? WHERE intake=?",
                    (now + 30, row["id"]),
                )
                return {**row, "progress_ts": saved["message_ts"], "text": message}
        return None

    async def tick(self, slack: Any) -> bool:
        row = await run_in_threadpool(self.next)
        if row is None:
            return False
        try:
            # https://docs.slack.dev/reference/methods/chat.update/
            # https://docs.slack.dev/reference/methods/chat.postMessage/
            args = {
                "channel": row["channel"],
                "text": row["text"],
                "blocks": [
                    {"type": "section", "text": {"type": "plain_text", "text": row["text"]}}
                ],
            }
            if row["progress_ts"]:
                result = await asyncio.wait_for(
                    slack.call("chat.update", ts=row["progress_ts"], **args), 8
                )
            else:
                result = await asyncio.wait_for(
                    slack.call("chat.postMessage", thread_ts=row["message_ts"], **args), 8
                )
            ts = result.get("ts") or row["progress_ts"]
            if not ts:
                raise ValueError("진행 안내의 메시지 식별자가 없습니다.")
            with self.store.connect() as db:
                db.execute(
                    "UPDATE progress_messages SET message_ts=?,sent=?,attempts=0,dirty=0,last_error=NULL WHERE intake=?",
                    (ts, time.time(), row["id"]),
                )
        except Exception as exc:
            with self.store.connect() as db:
                # 새 메시지 전송 결과가 불명확하면 재전송하여 중복을 만들지 않는다.
                db.execute(
                    "UPDATE progress_messages SET disabled=?,last_error=? WHERE intake=?",
                    (int(not row["progress_ts"]), type(exc).__name__, row["id"]),
                )
        return True
