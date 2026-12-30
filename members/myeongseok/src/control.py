"""승인·알림·비용을 로컬 DB에 보존하는 운영 기반."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
MAX_DELIVERY_ATTEMPTS = 4  # 최초 전송 + 재시도 3회


def instant(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        raise ValueError("시간에는 시간대가 있어야 합니다.")
    return value


def micros(value: Decimal | str | float) -> int:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("금액은 유한한 0 이상이어야 합니다.")
    return int((amount * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


class BudgetExceeded(ValueError):
    pass


class Store:
    """개발용 단일 DB. 각 쓰기는 트랜잭션으로 처리합니다."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, admin TEXT NOT NULL,
                    daily_limit INTEGER NOT NULL CHECK(daily_limit >= 0)
                );
                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, request_key TEXT NOT NULL,
                    day TEXT NOT NULL, maximum INTEGER NOT NULL,
                    charged INTEGER, status TEXT NOT NULL,
                    UNIQUE(project, request_key)
                );
                CREATE TABLE IF NOT EXISTS approvers (
                    project TEXT NOT NULL, user_id TEXT NOT NULL,
                    PRIMARY KEY(project, user_id)
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL,
                    approver TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
                    decided_by TEXT, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY, approval TEXT NOT NULL,
                    version INTEGER NOT NULL, kind TEXT NOT NULL,
                    recipient TEXT NOT NULL, due REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'QUEUED', attempts INTEGER NOT NULL DEFAULT 0,
                    lease_until REAL, last_error TEXT,
                    UNIQUE(approval, version, kind)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                    action TEXT NOT NULL, subject TEXT NOT NULL, actor TEXT
                );
            """)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def log(db: sqlite3.Connection, action: str, subject: str, actor: str | None = None) -> None:
        # 원문·키·API 오류 본문은 감사 기록에 넣지 않습니다.
        db.execute(
            "INSERT INTO audit(at, action, subject, actor) VALUES(?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(), action, subject, actor),
        )

    def create_project(self, project: str, admin: str) -> None:
        if not project.strip() or not admin.strip():
            raise ValueError("프로젝트와 관리자 식별자가 필요합니다.")
        with self.connect() as db:
            db.execute("INSERT INTO projects VALUES(?,?,?)", (project, admin, micros("1")))
            db.execute("INSERT INTO approvers VALUES(?,?)", (project, admin))
            self.log(db, "PROJECT_CREATED", project, admin)

    def allow_approver(self, project: str, actor: str, user: str) -> None:
        if not user.strip():
            raise ValueError("승인자 식별자가 필요합니다.")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT admin FROM projects WHERE id=?", (project,)).fetchone()
            if row is None or row["admin"] != actor:
                raise PermissionError("관리자만 승인자를 등록할 수 있습니다.")
            db.execute("INSERT OR IGNORE INTO approvers VALUES(?,?)", (project, user))
            self.log(db, "APPROVER_ALLOWED", project, actor)

    def project(self, project: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM projects WHERE id=?", (project,)).fetchone()
        if row is None:
            raise ValueError("먼저 프로젝트를 등록해 주세요.")
        return dict(row)

    def set_limit(self, project: str, actor: str, usd: Decimal | str) -> None:
        limit = micros(usd)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                "UPDATE projects SET daily_limit=? WHERE id=? AND admin=?", (limit, project, actor)
            )
            if result.rowcount != 1:
                raise PermissionError("관리자만 비용 상한을 변경할 수 있습니다.")
            self.log(db, "LIMIT_CHANGED", project, actor)

    def reserve(
        self,
        project: str,
        request_key: str,
        maximum_usd: Decimal | str,
        now: datetime | None = None,
    ) -> str:
        """동시 요청도 사용액+예약액 합계를 넘지 못하게 선예약합니다."""
        day = instant(now).astimezone(KST).date().isoformat()
        maximum = micros(maximum_usd)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            config = db.execute("SELECT * FROM projects WHERE id=?", (project,)).fetchone()
            if config is None:
                raise ValueError("먼저 프로젝트를 등록해 주세요.")
            if db.execute(
                "SELECT 1 FROM reservations WHERE project=? AND request_key=?",
                (project, request_key),
            ).fetchone():
                raise ValueError("이미 요청한 실행 ID입니다. 자동 재호출하지 않습니다.")
            used = db.execute(
                "SELECT COALESCE(SUM(COALESCE(charged, maximum)),0) FROM reservations WHERE project=? AND day=?",
                (project, day),
            ).fetchone()[0]
            if used + maximum > config["daily_limit"]:
                raise BudgetExceeded(
                    "프로젝트의 한국 날짜 기준 하루 LLM 예산이 부족합니다. 요청하지 않았습니다."
                )
            reservation = uuid4().hex
            db.execute(
                "INSERT INTO reservations VALUES(?,?,?,?,?,?,?)",
                (reservation, project, request_key, day, maximum, None, "RESERVED"),
            )
            self.log(db, "BUDGET_RESERVED", reservation)
        return reservation

    def settle(self, reservation: str, actual_usd: float | Decimal | None) -> None:
        """사용량 미확인·네트워크 오류는 예약액을 해제하지 않습니다."""
        charged = None if actual_usd is None else micros(actual_usd)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM reservations WHERE id=?", (reservation,)).fetchone()
            if row is None or row["status"] != "RESERVED":
                raise ValueError("이미 정산했거나 없는 예약입니다.")
            status = "UNKNOWN" if charged is None else "SETTLED"
            db.execute(
                "UPDATE reservations SET charged=?, status=? WHERE id=?",
                (charged, status, reservation),
            )
            self.log(db, "BUDGET_" + status, reservation)
            if charged is not None and charged > row["maximum"]:
                self.log(db, "BUDGET_ESTIMATE_EXCEEDED", reservation)

    def budget(self, project: str, now: datetime | None = None) -> dict[str, Any]:
        config = self.project(project)
        day = instant(now).astimezone(KST).date().isoformat()
        with self.connect() as db:
            used = db.execute(
                "SELECT COALESCE(SUM(COALESCE(charged, maximum)),0) FROM reservations WHERE project=? AND day=?",
                (project, day),
            ).fetchone()[0]
        return {
            "day": day,
            "limit_usd": config["daily_limit"] / 1_000_000,
            "spent_or_reserved_usd": used / 1_000_000,
        }

    def import_charge(
        self, project: str, actor: str, request_key: str, actual_usd: float, occurred: datetime
    ) -> None:
        """기존 실행 기록을 날짜 그대로 이관합니다. 다시 이관해도 중복 합산하지 않습니다."""
        charged = micros(actual_usd)
        day = instant(occurred).astimezone(KST).date().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            config = db.execute("SELECT * FROM projects WHERE id=?", (project,)).fetchone()
            if config is None or config["admin"] != actor:
                raise PermissionError("관리자만 과거 비용을 이관할 수 있습니다.")
            previous = db.execute(
                "SELECT * FROM reservations WHERE project=? AND request_key=?",
                (project, request_key),
            ).fetchone()
            if previous:
                if previous["charged"] != charged or previous["day"] != day:
                    raise ValueError("기존 비용 기록과 이관 값이 다릅니다.")
                return
            db.execute(
                "INSERT INTO reservations VALUES(?,?,?,?,?,?,?)",
                (uuid4().hex, project, request_key, day, charged, charged, "SETTLED"),
            )
            self.log(db, "HISTORICAL_COST_IMPORTED", request_key, actor)

    @staticmethod
    def schedule(
        db: sqlite3.Connection,
        approval: str,
        version: int,
        approver: str,
        admin: str,
        now: datetime,
    ) -> None:
        for kind, recipient, seconds in [
            ("REMIND_APPROVER", approver, 3600),
            ("ESCALATE_ADMIN", admin, 86400),
        ]:
            db.execute(
                "INSERT INTO notifications(id,approval,version,kind,recipient,due) VALUES(?,?,?,?,?,?)",
                (uuid4().hex, approval, version, kind, recipient, now.timestamp() + seconds),
            )

    def create_approval(
        self, project: str, approver: str, payload: dict[str, Any], now: datetime | None = None
    ) -> str:
        now = instant(now)
        config = self.project(project)
        if not approver.strip():
            raise ValueError("승인자가 필요합니다.")
        approval = uuid4().hex
        with self.connect() as db:
            if not db.execute(
                "SELECT 1 FROM approvers WHERE project=? AND user_id=?", (project, approver)
            ).fetchone():
                raise PermissionError("등록된 승인자만 선택할 수 있습니다.")
            db.execute(
                "INSERT INTO approvals(id,project,approver,payload,created) VALUES(?,?,?,?,?)",
                (
                    approval,
                    project,
                    approver,
                    json.dumps(payload, ensure_ascii=False),
                    now.timestamp(),
                ),
            )
            self.schedule(db, approval, 1, approver, config["admin"], now)
            self.log(db, "APPROVAL_CREATED", approval)
        return approval

    def approval(self, approval: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval,)).fetchone()
        if row is None:
            raise ValueError("없는 승인 요청입니다.")
        result = dict(row)
        result["payload"] = json.loads(result["payload"])
        return result

    def reassign(
        self, approval: str, actor: str, approver: str, now: datetime | None = None
    ) -> None:
        now = instant(now)
        if not approver.strip():
            raise ValueError("승인자가 필요합니다.")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT a.*, p.admin FROM approvals a JOIN projects p ON p.id=a.project WHERE a.id=?",
                (approval,),
            ).fetchone()
            if row is None or row["admin"] != actor:
                raise PermissionError("관리자만 승인자를 바꿀 수 있습니다.")
            if row["status"] != "PENDING":
                raise ValueError("이미 결정된 요청입니다.")
            if not db.execute(
                "SELECT 1 FROM approvers WHERE project=? AND user_id=?", (row["project"], approver)
            ).fetchone():
                raise PermissionError("등록된 승인자만 선택할 수 있습니다.")
            version = row["version"] + 1
            db.execute(
                "UPDATE approvals SET approver=?,version=? WHERE id=?",
                (approver, version, approval),
            )
            db.execute(
                "UPDATE notifications SET status='CANCELLED' WHERE approval=? AND status NOT IN ('SENT','CANCELLED')",
                (approval,),
            )
            self.schedule(db, approval, version, approver, row["admin"], now)
            self.log(db, "APPROVER_CHANGED", approval, actor)

    def decide(
        self, approval: str, actor: str, version: int, decision: Literal["approve", "reject"]
    ) -> str:
        if decision not in {"approve", "reject"}:
            raise ValueError("승인 또는 거절만 가능합니다.")
        status = "APPROVED" if decision == "approve" else "REJECTED"
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval,)).fetchone()
            if row is None or row["approver"] != actor or row["version"] != version:
                raise PermissionError("승인자 또는 요청 버전이 일치하지 않습니다.")
            if row["status"] != "PENDING":
                if row["status"] == status and row["decided_by"] == actor:
                    return status
                raise ValueError("이미 다른 결정으로 처리했습니다.")
            db.execute(
                "UPDATE approvals SET status=?,decided_by=? WHERE id=?", (status, actor, approval)
            )
            db.execute(
                "UPDATE notifications SET status='CANCELLED' WHERE approval=? AND status NOT IN ('SENT','CANCELLED')",
                (approval,),
            )
            self.log(db, "APPROVAL_" + status, approval, actor)
        return status

    def dispatch(
        self, sender: Callable[[dict[str, Any]], None], now: datetime | None = None
    ) -> int:
        """워커가 주기적으로 호출합니다. Slack 전송기는 후속 연동 단계에서 주입합니다."""
        moment = instant(now).timestamp()
        sent = 0
        # 1회 호출의 작업 수를 제한합니다.
        for _ in range(100):
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """UPDATE notifications SET status='DEAD',last_error='LeaseExpired'
                              WHERE status='SENDING' AND attempts>=? AND lease_until<=?""",
                    (MAX_DELIVERY_ATTEMPTS, moment),
                )
                row = db.execute(
                    """
                    SELECT n.* FROM notifications n JOIN approvals a ON a.id=n.approval
                    WHERE n.version=a.version AND a.status='PENDING' AND n.due<=?
                    AND n.attempts<? AND (n.status IN ('QUEUED','RETRY')
                        OR (n.status='SENDING' AND n.lease_until<=?))
                    ORDER BY n.due,n.id LIMIT 1
                """,
                    (moment, MAX_DELIVERY_ATTEMPTS, moment),
                ).fetchone()
                if row is None:
                    break
                job = dict(row)
                job["attempts"] += 1
                db.execute(
                    "UPDATE notifications SET status='SENDING',attempts=?,lease_until=? WHERE id=?",
                    (job["attempts"], moment + 60, job["id"]),
                )
            current = self.approval(job["approval"])
            if current["status"] != "PENDING" or current["version"] != job["version"]:
                continue
            try:
                sender(job)
            except Exception as exc:
                status = "DEAD" if job["attempts"] >= MAX_DELIVERY_ATTEMPTS else "RETRY"
                with self.connect() as db:
                    db.execute(
                        """UPDATE notifications SET status=?,due=?,last_error=?
                                  WHERE id=? AND status='SENDING'""",
                        (
                            status,
                            moment + 30 * 2 ** (job["attempts"] - 1),
                            type(exc).__name__,
                            job["id"],
                        ),
                    )
                    self.log(db, "NOTIFICATION_" + status, job["id"])
            else:
                with self.connect() as db:
                    db.execute(
                        "UPDATE notifications SET status='SENT' WHERE id=? AND status='SENDING'",
                        (job["id"],),
                    )
                    self.log(db, "NOTIFICATION_SENT", job["id"])
                sent += 1
        return sent
