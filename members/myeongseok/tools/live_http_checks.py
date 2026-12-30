"""기존 완료 요청만 재전송하는 로컬 서명 HTTP 중복·권한 검사."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from members.myeongseok.src.slack_config import SlackSettings
from members.myeongseok.src.workflow import MEMBER


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    settings = SlackSettings.load()
    db = sqlite3.connect(MEMBER / "data" / "control.sqlite3")
    db.row_factory = sqlite3.Row
    event = db.execute(
        "SELECT e.event_id,i.* FROM slack_events e JOIN slack_intakes i ON i.id=e.intake WHERE i.status='SUCCEEDED' ORDER BY e.rowid DESC LIMIT 1"
    ).fetchone()
    form = db.execute("""SELECT v.* FROM human_review_views v JOIN human_reviews r ON r.intake=v.intake
        JOIN approvals a ON a.id=r.approval WHERE v.mode='final' AND v.consumed=1
        AND r.status='APPROVED' AND a.status='APPROVED' ORDER BY v.rowid DESC LIMIT 1""").fetchone()
    if event is None or form is None:
        print("기존 완료 이벤트와 소비된 승인창이 없어 검사를 중단했습니다.")
        return 1

    def counts() -> dict[str, int]:
        return {
            table: db.execute("SELECT count(*) FROM " + table).fetchone()[0]
            for table in ("slack_intakes", "slack_events", "approvals", "registration_ops")
        }

    def send(path: str, payload: dict[str, Any], interaction: bool = False) -> httpx.Response:
        body = (
            urlencode({"payload": json.dumps(payload)}) if interaction else json.dumps(payload)
        ).encode()
        timestamp = str(int(time.time()))
        signature = (
            "v0="
            + hmac.new(
                settings.signing_secret.get_secret_value().encode(),
                b"v0:" + timestamp.encode() + b":" + body,
                hashlib.sha256,
            ).hexdigest()
        )
        return httpx.post(
            "http://127.0.0.1:8000" + path,
            content=body,
            headers={"x-slack-request-timestamp": timestamp, "x-slack-signature": signature},
            timeout=5,
        )

    baseline = counts()
    duplicate = {
        "type": "event_callback",
        "team_id": settings.team,
        "event_id": event["event_id"],
        "event": {
            "type": "file_shared",
            "file_id": event["file_id"],
            "channel_id": settings.channel,
            "user_id": event["uploader"],
        },
    }
    t4 = send("/slack/events", duplicate)
    replay = {
        "type": "view_submission",
        "team": {"id": settings.team},
        "user": {"id": form["actor"]},
        "view": {
            "id": form["view_id"],
            "callback_id": "review_final",
            "private_metadata": form["nonce"],
            "state": {"values": {"confirm": {"value": {"selected_option": {"value": "approve"}}}}},
        },
    }
    t5a = send("/slack/interactions", replay, True)
    replay["user"]["id"] = "UTESTUNAUTHORIZED"
    t5b = send("/slack/interactions", replay, True)
    unchanged = counts() == baseline
    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "source": "synthetic signed HTTP to local running server",
        "cases": [
            {"id": "T4", "http": t4.status_code, "passed": t4.status_code == 200 and unchanged},
            {"id": "T5-a", "http": t5a.status_code, "passed": t5a.status_code == 200 and unchanged},
            {"id": "T5-b", "http": t5b.status_code, "passed": t5b.status_code == 403 and unchanged},
        ],
        "business_rows_unchanged": unchanged,
    }
    path = MEMBER / "docs" / "live_http_report.json"
    with path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False))
    return 0 if all(case["passed"] for case in report["cases"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
