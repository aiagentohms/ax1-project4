"""관리자 본인에게만 공유하는 승인 업무 현황 캔버스."""

from __future__ import annotations

import hashlib
import html
import json
import time
from typing import Any

from .followup_store import Followups
from .followup_ui import STATES
from .slack_api import SlackFailure


class StatusCanvas:
    def __init__(self, jobs: Followups, team: str):
        self.jobs, self.store, self.team = jobs, jobs.store, team
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS status_canvas(
                id INTEGER PRIMARY KEY CHECK(id=1), canvas_id TEXT,
                state TEXT NOT NULL DEFAULT 'NEW', digest TEXT, failures INTEGER NOT NULL DEFAULT 0,
                due REAL NOT NULL DEFAULT 0, error TEXT)""")
            db.execute("INSERT OR IGNORE INTO status_canvas(id) VALUES(1)")

    def content(self) -> str:
        self.jobs.seed()
        with self.store.connect() as db:
            total = db.execute("SELECT count(*) FROM tracked_tasks").fetchone()[0]
            rows = db.execute(
                "SELECT * FROM tracked_tasks ORDER BY rowid DESC LIMIT 100"
            ).fetchall()

        def clean(value: str) -> str:
            text = html.escape(value).replace("\n", " ")
            for character in ("\\", "*", "_", "[", "]", "`", "|", "#", "~"):
                text = text.replace(character, "\\" + character)
            return text[:1000]

        lines = [
            "# Dispatch 업무 현황 · 본인 테스트",
            "",
            "실제 팀원에게 공유하지 않는 테스트 캔버스입니다.",
            f"최근 {len(rows)}개 / 전체 {total}개",
            "",
        ]
        for row in rows:
            item = json.loads(row["item"])
            lines.append(
                "- "
                + clean(item["text"])
                + " — "
                + clean(item.get("owner_name") or "미정")
                + " / "
                + (item.get("due") or "기한 없음")
                + " / "
                + STATES[row["state"]]
                + (" (반영 중 또는 수동 확인 필요)" if row["busy"] else "")
            )
        return "\n".join(lines)

    async def update(self, slack: Any) -> bool:
        with self.store.connect() as db:
            row = dict(db.execute("SELECT * FROM status_canvas WHERE id=1").fetchone())
        if (
            row["state"] in {"CREATING", "SHARING", "MANUAL_REQUIRED"}
            or row["failures"] >= 4
            or row["due"] > time.time()
        ):
            return False
        content = self.content()
        digest = hashlib.sha256(content.encode()).hexdigest()
        if row["state"] == "READY" and row["digest"] == digest:
            return False
        try:
            if row["state"] == "NEW":
                with self.store.connect() as db:
                    db.execute("UPDATE status_canvas SET state='CREATING' WHERE id=1")
                # 채널 탭에 추가하지 않아 워크스페이스 전체에 공유하지 않습니다.
                # https://docs.slack.dev/reference/methods/canvases.create/
                result = await slack.call(
                    "canvases.create",
                    title="Dispatch 업무 현황 · 본인 테스트",
                    document_content={"type": "markdown", "markdown": content},
                )
                identity = result.get("canvas_id")
                if not isinstance(identity, str) or not identity.startswith("F"):
                    raise SlackFailure()
                row.update(canvas_id=identity, state="NEEDS_SHARE")
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE status_canvas SET canvas_id=?,state='NEEDS_SHARE' WHERE id=1",
                        (identity,),
                    )
            if row["state"] == "NEEDS_SHARE":
                with self.store.connect() as db:
                    db.execute("UPDATE status_canvas SET state='SHARING' WHERE id=1")
                # https://docs.slack.dev/reference/methods/canvases.access.set/
                # 접근 권한을 설정하기 전에 대상 사용자에게 링크를 직접 공유해야 합니다.
                await slack.call(
                    "chat.postMessage",
                    channel=self.jobs.admin,
                    text="본인 전용 업무 현황 캔버스: https://app.slack.com/docs/"
                    + self.team
                    + "/"
                    + row["canvas_id"],
                    unfurl_links=False,
                    unfurl_media=False,
                )
                with self.store.connect() as db:
                    db.execute("UPDATE status_canvas SET state='ACCESS_PENDING' WHERE id=1")
                row["state"] = "ACCESS_PENDING"
            if row["state"] == "ACCESS_PENDING":
                await slack.call(
                    "canvases.access.set",
                    canvas_id=row["canvas_id"],
                    access_level="read",
                    user_ids=[self.jobs.admin],
                )
            # https://docs.slack.dev/reference/methods/canvases.edit/
            await slack.call(
                "canvases.edit",
                canvas_id=row["canvas_id"],
                changes=[
                    {
                        "operation": "replace",
                        "document_content": {"type": "markdown", "markdown": content},
                    }
                ],
            )
            with self.store.connect() as db:
                db.execute(
                    "UPDATE status_canvas SET state='READY',digest=?,failures=0,due=?,error=NULL WHERE id=1",
                    (digest, time.time() + 30),
                )
            return True
        except SlackFailure as exc:
            with self.store.connect() as db:
                current = db.execute("SELECT state FROM status_canvas WHERE id=1").fetchone()[0]
                state = (
                    "MANUAL_REQUIRED"
                    if current in {"CREATING", "SHARING"} or not exc.retryable
                    else current
                )
                db.execute(
                    "UPDATE status_canvas SET state=?,failures=failures+1,due=?,error=? WHERE id=1",
                    (state, time.time() + 30 * 2 ** row["failures"], exc.code),
                )
            return False
