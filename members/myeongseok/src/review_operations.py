"""검토 대기 알림과 승인자 교체. 모든 알림은 본인 시험 발송함으로만 갑니다."""

from __future__ import annotations

import json
import time
from typing import Any

from .review_store import Reviews


class ReviewOperations:
    def __init__(self, reviews: Reviews, admin: str):
        self.reviews, self.store, self.admin = reviews, reviews.store, admin
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS review_waits(
                intake TEXT PRIMARY KEY, approver TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
                started REAL NOT NULL, first_sent INTEGER NOT NULL DEFAULT 0,
                escalation_sent INTEGER NOT NULL DEFAULT 0)""")

    def tick(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self.store.connect() as db:
            unopened = db.execute(
                "SELECT intake FROM live_extractions WHERE status='WAITING_REVIEW' AND intake NOT IN (SELECT intake FROM human_reviews)"
            ).fetchall()
        for row in unopened:
            self.reviews.snapshot(row[0], self.admin)
        count = 0
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT r.intake,r.status,i.details FROM human_reviews r JOIN slack_intakes i ON i.id=r.intake"
            ).fetchall()
            for row in rows:
                approver = json.loads(row["details"])["approver"]
                wait = db.execute(
                    "SELECT * FROM review_waits WHERE intake=?", (row["intake"],)
                ).fetchone()
                if row["status"] != "REVIEWING":
                    if wait:
                        db.execute(
                            "UPDATE test_dm_outbox SET status='CANCELLED' WHERE approval LIKE ? AND status='PENDING'",
                            ("reminder:" + row["intake"] + ":%",),
                        )
                    continue
                if wait is None:
                    db.execute(
                        "INSERT INTO review_waits(intake,approver,started) VALUES(?,?,?)",
                        (row["intake"], approver, now),
                    )
                    continue
                if wait["approver"] != approver:
                    db.execute(
                        "UPDATE test_dm_outbox SET status='CANCELLED' WHERE approval LIKE ? AND status='PENDING'",
                        ("reminder:" + row["intake"] + ":%",),
                    )
                    db.execute(
                        "UPDATE review_waits SET approver=?,generation=generation+1,started=?,first_sent=0,escalation_sent=0 WHERE intake=?",
                        (approver, now, row["intake"]),
                    )
                    continue
                for delay, field, label in (
                    (3600, "first_sent", "승인자 검토 대기 1시간"),
                    (86400, "escalation_sent", "관리자 안내: 검토 대기 24시간"),
                ):
                    if not wait[field] and now - wait["started"] >= delay:
                        identity = f"reminder:{row['intake']}:{wait['generation']}:{field}"
                        text = (
                            "[Dispatch 알림 테스트 · 본인에게만 전송]\n"
                            + label
                            + "\n자동 승인하지 않았습니다. 회의 접수 스레드에서 검토해 주세요."
                        )
                        count += db.execute(
                            "INSERT OR IGNORE INTO test_dm_outbox(approval,part,owner,recipient,text) VALUES(?,0,?,?,?)",
                            (identity, approver, self.admin, text),
                        ).rowcount
                        db.execute(
                            f"UPDATE review_waits SET {field}=1 WHERE intake=?", (row["intake"],)
                        )
        return count

    def reassign(self, intake: str, actor: str, version: int, approver: str) -> None:
        if actor != self.admin:
            raise PermissionError("관리자만 승인자를 교체할 수 있습니다.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            review = db.execute("SELECT * FROM human_reviews WHERE intake=?", (intake,)).fetchone()
            if review is None or review["status"] != "REVIEWING" or review["version"] != version:
                raise ValueError("검토 중인 최신 요청만 교체할 수 있습니다.")
            project = self.reviews.jobs.archives.intakes.settings.project
            if not db.execute(
                "SELECT 1 FROM approvers WHERE project=? AND user_id=?", (project, approver)
            ).fetchone():
                raise PermissionError("승인 권한이 등록된 참여자만 선택할 수 있습니다.")
            row = db.execute("SELECT details FROM slack_intakes WHERE id=?", (intake,)).fetchone()
            details = json.loads(row[0])
            if details["approver"] == approver:
                return
            details["approver"] = approver
            db.execute(
                "UPDATE slack_intakes SET details=? WHERE id=?",
                (json.dumps(details, ensure_ascii=False), intake),
            )
            db.execute("UPDATE human_reviews SET version=version+1 WHERE intake=?", (intake,))
            db.execute("UPDATE human_review_views SET consumed=1 WHERE intake=?", (intake,))
            db.execute(
                "UPDATE test_dm_outbox SET status='CANCELLED' WHERE approval LIKE ? AND status='PENDING'",
                ("reminder:" + intake + ":%",),
            )
            # 기존 세대 번호를 남겨야 교체 후 새 알림이 이전 발송함 키와 충돌하지 않습니다.
            self.store.log(db, "REVIEW_APPROVER_REASSIGNED", intake, actor)


def reassign_modal(reviews: Reviews, intake: str, actor: str, version: int) -> dict[str, Any]:
    from .review_ui import field
    from .slack_ui import plain

    if actor != reviews.jobs.archives.intakes.settings.admin:
        raise PermissionError("관리자만 접근할 수 있습니다.")
    snapshot = reviews.snapshot(intake, actor)
    if snapshot["status"] != "REVIEWING" or snapshot["version"] != version:
        raise ValueError("최신 검토 화면을 열어 주세요.")
    options = [
        {"text": plain(person["name"]), "value": person["user_id"]}
        for person in snapshot["roster"]
        if person["can_approve"]
    ]
    # 기존 검토 입력창과 별도의 서버 발급 nonce에 연결합니다.
    from uuid import uuid4

    nonce = uuid4().hex
    with reviews.store.connect() as db:
        db.execute(
            "INSERT INTO human_review_views(nonce,view_id,intake,actor,version,mode) VALUES(?,?,?,?,?,'reassign')",
            (nonce, "", intake, actor, version),
        )
    return {
        "type": "modal",
        "callback_id": "review_reassign",
        "private_metadata": nonce,
        "title": plain("승인자 교체"),
        "submit": plain("교체 승인"),
        "close": plain("닫기"),
        "blocks": [
            {
                "type": "section",
                "text": plain(
                    "교체하면 이전 승인자의 입력창과 예약 알림은 무효가 됩니다. 새 승인자 대기 시간은 다시 시작합니다."
                ),
            },
            field("approver", "새 승인자", {"type": "static_select", "options": options}),
        ],
    }
