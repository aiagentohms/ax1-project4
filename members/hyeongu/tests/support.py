"""시험이 함께 쓰는 입력과 도우미."""

import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi.testclient import TestClient

from hyeongu import ROOT
from hyeongu.core.config import settings
from hyeongu.core.db import open_pool
from hyeongu.integrations.slack_forms import NO_PROJECT
from hyeongu.models import Extraction, Meeting
from hyeongu.workflow import intake
from shared.schemas.result import UsageItem

# 평가셋 P2(가상 회의)의 대본과, 전에 실제 LLM으로 뽑아 저장해 둔 결과
SCRIPT = (ROOT / "shared/eval-set/P2/script.md").read_text(encoding="utf-8")
SAVED = json.loads(
    (ROOT / "results/hyeongu/practice/P2_transcript_r1.json").read_text(encoding="utf-8")
)
EXTRACTION = Extraction(**{k: SAVED[k] for k in ("action_items", "decisions", "open_items")})
LLM_CALL = UsageItem(**SAVED["run"]["metrics"]["usage"][0])

CONFIRMED = [item for item in EXTRACTION.action_items if item.status == "확정"]
TASKS = len(CONFIRMED)
EVENTS = sum(item.due is not None for item in CONFIRMED)
NOTHING = {"meetings": 0, "tasks": 0, "events": 0}
REGISTERED = {"meetings": 1, "tasks": TASKS, "events": EVENTS}

PEOPLE = "서정우, 팀장\n홍나래, 대리\n구본혁\n안소희, 강사"


class FakeLLM:
    """extract_with_llm 대신 부른다. error가 있으면 부를 때마다 낸다."""

    def __init__(self) -> None:
        self.extraction = EXTRACTION
        self.error: BaseException | None = None
        self.calls = 0

    def __call__(self, meeting: Meeting, attempt: int) -> tuple[Extraction, UsageItem]:
        self.calls += 1

        if self.error:
            raise self.error

        return self.extraction, LLM_CALL


class SlackUser:
    """Slack이 우리 서버에 보내는 것과 같은 모양의 서명한 요청을 보낸다."""

    def __init__(self, web: TestClient, user_id: str) -> None:
        self.web = web
        self.user_id = user_id

    def submit_meeting(self, view_id: str | None = None) -> UUID:
        """회의 등록 입력창을 제출한다. 응답한 뒤의 분석까지 끝나면 돌아온다."""
        view_id = view_id or new_view_id()
        payload = {
            "type": "view_submission",
            "user": {"id": self.user_id},
            "view": meeting_view(view_id, self.user_id),
        }
        response = self.send(payload)

        assert response.status_code == 200 and not response.content  # 본문이 없으면 창이 닫힌다

        return find_run(view_id)

    def press(
        self,
        run_id: UUID,
        action: str,
        user_id: str | None = None,
        names: dict[int, str] | None = None,
        chosen: dict[str, str] | None = None,
    ) -> None:
        """승인 메시지의 버튼을 누른다. names는 고른 화자 이름, chosen은 `칸:번호` → 고른 값."""
        payload = button(run_id, action, user_id or self.user_id)
        payload["state"]["values"] = {
            f"speaker:{number}": {"speaker": {"selected_option": {"value": name}}}
            for number, name in (names or {}).items()
        } | {
            block: {block.partition(":")[0]: {"selected_option": {"value": value}}}
            for block, value in (chosen or {}).items()
        }
        assert self.send(payload).status_code == 200

    def send(self, payload: dict[str, Any], secret: str | None = None) -> Any:
        assert settings.slack_signing_secret
        secret = secret or settings.slack_signing_secret.get_secret_value()
        body = urlencode({"payload": json.dumps(payload)}).encode()
        timestamp = str(int(time.time()))
        base = b"v0:" + timestamp.encode() + b":" + body
        signature = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
        headers = {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": signature}

        return self.web.post("/slack/interactions", content=body, headers=headers)


def button(run_id: UUID, action: str, user_id: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "user": {"id": user_id},
        "response_url": "",
        "actions": [{"action_id": action, "value": str(run_id)}],
        "state": {"values": {}},
    }


def new_view_id() -> str:
    return "V" + uuid.uuid4().hex


def meeting_view(view_id: str, approver_id: str) -> dict[str, Any]:
    """프로젝트 없이 채운 회의 등록 입력창."""
    values: dict[str, dict[str, Any]] = {
        "title": {"value": "[시험] 봄 워크숍"},
        "date": {"selected_date": "2027-02-23"},
        "attendees": {"value": PEOPLE},
        "decider": {"value": "서정우"},
        "approver": {"selected_user": approver_id},
        "file": {"files": [{"id": "F1"}]},
    }

    fields: dict[str, Any] = {name: {"input": value} for name, value in values.items()}
    fields["project"] = {"choose_project": {"selected_option": {"value": NO_PROJECT}}}

    return {
        "id": view_id,
        "callback_id": "meeting",
        "private_metadata": "",
        "state": {"values": fields},
    }


def submit_directly(view_id: str, user_id: str) -> None:
    """서버를 거치지 않고 제출을 처리한다. 동시에 부르는 시험에 쓴다."""
    _, job = intake.submit(meeting_view(view_id, user_id), user_id)

    if job:
        job()


def at_once(times: int, job: Callable[[], object]) -> None:
    """같은 일을 동시에 부른다. 하나라도 예외를 내면 시험이 실패한다."""
    with ThreadPoolExecutor(times) as executor:
        for future in [executor.submit(job) for _ in range(times)]:
            future.result()


# --- DB에 남은 결과 ---


def query(sql: str, *args: object) -> list[dict[str, Any]]:
    with open_pool() as pool, pool.connection() as conn:
        return conn.execute(sql.encode(), args).fetchall()


def runs_of(view_id: str) -> list[dict[str, Any]]:
    return query("SELECT * FROM runs WHERE event_id = %s", f"slack-{view_id}")


def find_run(view_id: str) -> UUID:
    (run,) = runs_of(view_id)

    return run["run_id"]


def status_of(run_id: UUID) -> str:
    return query("SELECT status FROM runs WHERE run_id = %s", run_id)[0]["status"]


def statuses(run_id: UUID) -> list[str]:
    """감사로그에 남은 상태 변화."""
    sql = "SELECT to_status FROM audit_logs WHERE run_id = %s AND to_status IS NOT NULL ORDER BY id"

    return [row["to_status"] for row in query(sql, run_id)]


def logs(run_id: UUID, action: str) -> list[dict[str, Any]]:
    sql = "SELECT * FROM audit_logs WHERE run_id = %s AND action = %s ORDER BY id"

    return query(sql, run_id, action)


def message_ts(run_id: UUID, name: str) -> str:
    sql = "SELECT external_id FROM external_items WHERE item_key = %s"

    return query(sql, f"{run_id}:{name}")[0]["external_id"]
