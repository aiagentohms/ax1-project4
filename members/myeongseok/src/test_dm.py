"""담당자별 알림을 관리자 본인에게만 전달하는 테스트 전용 발송함."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from typing import Any

from starlette.concurrency import run_in_threadpool

from .control import Store
from .slack_api import SlackFailure


def messages(payload: dict[str, Any]) -> list[tuple[str, str]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in payload["registration_items"]:
        if entry["kind"] == "action_items" and entry["disposition"] == "REGISTER":
            item = entry["edited"]
            if not item.get("owner"):
                raise ValueError("담당자가 없는 업무입니다.")
            groups.setdefault(item["owner"], []).append(item)
    result = []
    for owner, items in groups.items():
        header = (
            "[Dispatch DM 테스트 · 본인에게만 전송]\n원래 수신 담당자: "
            + (items[0].get("owner_name") or "담당자")
            + "\n실제 담당자에게는 전송하지 않았습니다.\n승인 후 등록 완료된 업무입니다.\n"
        )
        text = header
        for number, item in enumerate(items, 1):
            line = f"\n{number}. {item['text']}\n기한: {item.get('due') or '미정'}\n"
            if len(text) + len(line) > 3500:
                result.append((owner, text))
                text = header
            text += line
        result.append((owner, text))
    return result


class TestDM:
    __test__ = False

    def __init__(self, store: Store, admin: str):
        if not re.fullmatch(r"U[A-Z0-9]+", admin):
            raise ValueError("테스트 수신자는 설정된 관리자 Slack 사용자여야 합니다.")
        self.store, self.admin = store, admin
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS test_dm_seen(approval TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS test_dm_outbox(
                    approval TEXT NOT NULL, part INTEGER NOT NULL, owner TEXT NOT NULL,
                    recipient TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
                    attempts INTEGER NOT NULL DEFAULT 0, lease REAL NOT NULL DEFAULT 0,
                    remote_ts TEXT, PRIMARY KEY(approval,part));
                CREATE TABLE IF NOT EXISTS test_dm_bootstrap(id INTEGER PRIMARY KEY CHECK(id=1));
            """)
            db.execute("BEGIN IMMEDIATE")
            first = db.execute("INSERT OR IGNORE INTO test_dm_bootstrap VALUES(1)").rowcount
            if first:
                # 기능 도입 전에 완료된 업무는 자동으로 소급 알림하지 않습니다.
                db.execute(
                    "INSERT OR IGNORE INTO test_dm_seen SELECT approval FROM registration_batches WHERE status='SUCCEEDED'"
                )

    def enqueue(self, approval: str, explicit_preview: bool = False) -> int:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT a.payload FROM registration_batches b JOIN approvals a ON a.id=b.approval
                WHERE b.approval=? AND b.status='SUCCEEDED' AND a.status='APPROVED'""",
                (approval,),
            ).fetchone()
            if row is None:
                raise ValueError("실제 등록이 완료된 승인 건만 알릴 수 있습니다.")
            seen = db.execute("SELECT 1 FROM test_dm_seen WHERE approval=?", (approval,)).fetchone()
            if seen and not explicit_preview:
                return 0
            db.execute("INSERT OR IGNORE INTO test_dm_seen VALUES(?)", (approval,))
            count = 0
            for part, (owner, text) in enumerate(messages(json.loads(row["payload"]))):
                count += db.execute(
                    """INSERT OR IGNORE INTO test_dm_outbox
                    (approval,part,owner,recipient,text) VALUES(?,?,?,?,?)""",
                    (approval, part, owner, self.admin, text),
                ).rowcount
            return count

    def enqueue_new(self) -> None:
        with self.store.connect() as db:
            rows = db.execute("""SELECT approval FROM registration_batches WHERE status='SUCCEEDED'
                AND approval NOT IN (SELECT approval FROM test_dm_seen)""").fetchall()
        for row in rows:
            self.enqueue(row["approval"])

    def claim(self) -> dict[str, Any] | None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # 전송 결과가 불명확한 요청은 자동 재전송하지 않습니다.
            db.execute(
                "UPDATE test_dm_outbox SET status='MANUAL_REQUIRED' WHERE status='SENDING' AND lease<=?",
                (time.time(),),
            )
            row = db.execute(
                "SELECT * FROM test_dm_outbox WHERE status='PENDING' ORDER BY rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            if row["recipient"] != self.admin:
                db.execute(
                    "UPDATE test_dm_outbox SET status='BLOCKED' WHERE approval=? AND part=?",
                    (row["approval"], row["part"]),
                )
                return None
            # 같은 수신자에게 메시지를 연속으로 보내지 않도록 간격을 둡니다.
            busy = db.execute(
                "SELECT 1 FROM test_dm_outbox WHERE attempts>0 AND lease>? LIMIT 1", (time.time(),)
            ).fetchone()
            if busy:
                return None
            db.execute(
                "UPDATE test_dm_outbox SET status='SENDING',attempts=attempts+1,lease=? WHERE approval=? AND part=?",
                (time.time() + 30, row["approval"], row["part"]),
            )
            return dict(row)

    def done(self, row: dict[str, Any], status: str, timestamp: str | None = None) -> None:
        with self.store.connect() as db:
            db.execute(
                "UPDATE test_dm_outbox SET status=?,remote_ts=?,lease=? WHERE approval=? AND part=?",
                (status, timestamp, time.time() + 1.2, row["approval"], row["part"]),
            )


async def notify_test_dm(jobs: TestDM, slack: Any) -> bool:
    await run_in_threadpool(jobs.enqueue_new)
    row = await run_in_threadpool(jobs.claim)
    if row is None:
        return False
    # 실제 전송 대상은 담당자가 아니라 설정된 관리자 본인으로 고정합니다.
    if row["recipient"] != jobs.admin:
        await run_in_threadpool(jobs.done, row, "BLOCKED")
        return True
    try:
        # https://docs.slack.dev/reference/methods/chat.postMessage/
        extra: dict[str, Any] = {}
        approval = row["approval"].removeprefix("board:")
        with jobs.store.connect() as db:
            registered = db.execute(
                "SELECT 1 FROM registration_batches WHERE approval=? AND status='SUCCEEDED'",
                (approval,),
            ).fetchone()
        if registered:
            from .slack_ui import plain

            extra["blocks"] = [
                {"type": "section", "text": plain(row["text"][offset : offset + 2800])}
                for offset in range(0, len(row["text"]), 2800)
            ]
            extra["blocks"].append(
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button",
                            "action_id": "task_board",
                            "text": plain("업무 확인·이의·현황"),
                            "value": json.dumps({"approval": approval}),
                        }
                    ],
                }
            )
        response = await slack.call(
            "chat.postMessage",
            channel=jobs.admin,
            text=row["text"],
            mrkdwn=False,
            parse="none",
            unfurl_links=False,
            unfurl_media=False,
            **extra,
        )
        if not response.get("ts"):
            raise SlackFailure()
        await run_in_threadpool(jobs.done, row, "SENT", response["ts"])
    except Exception:
        # 응답 유실로 인한 중복 DM을 피하고 등록된 업무는 되돌리지 않습니다.
        await run_in_threadpool(jobs.done, row, "MANUAL_REQUIRED")
    return True


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", line_buffering=True)
    from .registration_store import Registrations
    from .slack_api import SlackAPI
    from .slack_config import SlackSettings
    from .workflow import MEMBER

    parser = argparse.ArgumentParser(
        description="관리자 본인에게만 최근 등록 완료 건의 DM 미리보기를 전송합니다."
    )
    parser.add_argument("--preview-latest", action="store_true", required=True)
    parser.parse_args()
    settings = SlackSettings.load()
    store = Store(MEMBER / "data" / "control.sqlite3")
    Registrations(store)
    jobs = TestDM(store, settings.admin)
    with store.connect() as db:
        latest = db.execute(
            "SELECT approval FROM registration_batches WHERE status='SUCCEEDED' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    if latest is None:
        print("등록 완료된 회의가 없습니다.")
        return
    added = jobs.enqueue(latest["approval"], explicit_preview=True)

    async def deliver() -> None:
        api = SlackAPI(settings.bot_token.get_secret_value())
        for _ in range(100):
            if not await notify_test_dm(jobs, api):
                break
            await asyncio.sleep(1.3)

    asyncio.run(deliver())
    with store.connect() as db:
        counts = [
            dict(row)
            for row in db.execute(
                "SELECT status,count(*) AS count FROM test_dm_outbox WHERE approval=? GROUP BY status",
                (latest["approval"],),
            )
        ]
    print("새 테스트 메시지 수:", added)
    print("본인 DM 전송 상태:", counts)


if __name__ == "__main__":
    main()
