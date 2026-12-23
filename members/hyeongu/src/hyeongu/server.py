"""Slack 버튼 클릭을 받는 서버.

    uvicorn hyeongu.server:app --port 8000
"""

import json
import logging
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

from hyeongu.integrations import slack
from hyeongu.integrations.slack_views import chosen_owners
from hyeongu.workflow.runner import refusal_reason, require_settings, resume

logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(_: FastAPI):
    require_settings()  # 설정이 없으면 켜지지 않는다
    yield


# 인터넷에 열리므로 API 문서 화면은 끈다
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/slack/interactions")
async def interactions(request: Request, tasks: BackgroundTasks) -> dict[str, str]:
    """서명을 확인하고 바로 200을 보낸다. 실제 처리는 응답한 뒤에 한다(Slack 제한 3초)."""
    body = await request.body()
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    signature = request.headers.get("X-Slack-Signature", "")

    if not slack.is_signed(body, timestamp, signature):
        raise HTTPException(401, "서명이 맞지 않습니다.")

    try:
        payload = json.loads(parse_qs(body.decode())["payload"][0])
        action = payload["actions"][0] if payload["type"] == "block_actions" else {}
        decision = action.get("action_id")

        if decision in ("approve", "reject"):  # 담당자 선택은 승인할 때 함께 온다
            run_id, user_id = UUID(action["value"]), payload["user"]["id"]
            tasks.add_task(decide, run_id, decision, user_id, payload)
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise HTTPException(400, "요청 형식이 맞지 않습니다.") from e

    return {}


def decide(run_id: UUID, decision: str, user_id: str, payload: dict[str, Any]) -> None:
    owners = chosen_owners(payload) if decision == "approve" else {}

    try:
        accepted, _ = resume(run_id, decision, user_id, owners)
    except Exception:
        # 상태와 원인은 runner가 이미 남겼고, 승인 메시지도 바뀌었다
        logger.exception("승인 처리 실패: %s", run_id)
        return

    if not accepted:
        slack.reply_privately(payload.get("response_url", ""), refusal_reason(run_id, user_id))
