"""Slack 명령, 버튼, 입력창을 받는 서버.

    uvicorn hyeongu.server:app --port 8000
"""

import json
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from hyeongu.integrations import slack
from hyeongu.integrations.slack_forms import COMMANDS, menu_blocks
from hyeongu.integrations.slack_tasks import read_choice
from hyeongu.integrations.slack_views import (
    chosen_excluded,
    chosen_owners,
    chosen_skipped_changes,
    chosen_speakers,
)
from hyeongu.workflow.intake import open_form, submit, switch_project
from hyeongu.workflow.renaming import blocks_approval, reanalyze
from hyeongu.workflow.runner import refusal_reason, require_settings, resume
from hyeongu.workflow.todo import choose_status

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


async def signed_form(request: Request) -> dict[str, str]:
    """서명을 확인하고 폼 값을 읽는다."""
    body = await request.body()
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    signature = request.headers.get("X-Slack-Signature", "")

    if not slack.is_signed(body, timestamp, signature):
        raise HTTPException(401, "서명이 맞지 않습니다.")

    try:
        return dict(parse_qsl(body.decode()))
    except ValueError as e:
        raise HTTPException(400, "요청 형식이 맞지 않습니다.") from e


type SignedForm = Annotated[dict[str, str], Depends(signed_form)]


@app.post("/slack/commands")
async def commands(form: SignedForm, tasks: BackgroundTasks) -> Response:
    """COMMANDS에 있는 명령은 입력창을 바로 연다. 다른 명령이면 버튼을 보여 준다."""
    action = COMMANDS.get(form.get("command", ""))

    if action is None:
        menu = {"response_type": "ephemeral", "text": "무엇을 할까요?", "blocks": menu_blocks()}
        return JSONResponse(menu)

    try:
        trigger_id, user_id = form["trigger_id"], form["user_id"]
    except KeyError as e:
        raise HTTPException(400, "요청 형식이 맞지 않습니다.") from e

    url, channel_id = form.get("response_url", ""), form.get("channel_id")
    tasks.add_task(open_form, action, trigger_id, user_id, url, channel_id)

    return Response()


@app.post("/slack/interactions")
async def interactions(form: SignedForm, tasks: BackgroundTasks) -> Response:
    """버튼과 입력창. Slack 제한이 3초라, 오래 걸리는 일은 응답한 뒤에 한다."""
    try:
        payload = json.loads(form["payload"])
        user_id = payload["user"]["id"]

        if payload["type"] == "view_submission":
            answer, job = await run_in_threadpool(submit, payload["view"], user_id)
            if job:
                tasks.add_task(job)
            # 본문이 비어 있으면 입력창이 닫힌다
            return JSONResponse(answer) if answer else Response()

        action = payload["actions"][0] if payload["type"] == "block_actions" else {}

        match action.get("action_id"):  # 선택 칸의 값은 승인할 때 함께 온다
            case "approve" | "reject" as decision:
                run_id = UUID(action["value"])
                tasks.add_task(decide, run_id, decision, user_id, payload)
            case "rename":
                tasks.add_task(change_names, UUID(action["value"]), user_id, payload)
            case "task_status":
                choice = read_choice(action)
                url = payload.get("response_url", "")
                tasks.add_task(choose_status, *choice, user_id, url)
            case "open_meeting" | "open_project" as name:
                url = payload.get("response_url", "")
                channel_id = payload.get("channel", {}).get("id")
                tasks.add_task(open_form, name, payload["trigger_id"], user_id, url, channel_id)
            case "choose_project":
                tasks.add_task(switch_project, payload["view"], user_id)
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise HTTPException(400, "요청 형식이 맞지 않습니다.") from e

    return Response()


def decide(run_id: UUID, decision: str, user_id: str, payload: dict[str, Any]) -> None:
    approved = decision == "approve"

    if approved and blocks_approval(run_id, user_id, chosen_speakers(payload)):
        # 이대로 승인하면 고친 이름이 담당자에 반영되지 않는다
        reason = "화자 이름을 바꿨습니다. `이름 고쳐서 다시 분석`을 누르거나 원래 이름으로 되돌려 주세요."
        slack.reply_privately(payload.get("response_url", ""), reason)
        return

    owners = chosen_owners(payload) if approved else {}
    excluded = chosen_excluded(payload) if approved else []
    skipped = chosen_skipped_changes(payload) if approved else []

    try:
        accepted, _ = resume(run_id, decision, user_id, owners, excluded, skipped)
    except Exception:
        # 상태와 원인은 runner가 이미 남겼고, 승인 메시지도 바뀌었다
        logger.exception("승인 처리 실패: %s", run_id)
        return

    if not accepted:
        slack.reply_privately(payload.get("response_url", ""), refusal_reason(run_id, user_id))


def change_names(run_id: UUID, user_id: str, payload: dict[str, Any]) -> None:
    """화자 이름을 고쳐 다시 분석한다."""
    try:
        reason = reanalyze(run_id, user_id, chosen_speakers(payload))
    except Exception:
        logger.exception("이름을 고쳐 다시 분석하지 못함: %s", run_id)
        reason = "처리하다가 오류가 났습니다. 다시 눌러 주세요."

    if reason:
        slack.reply_privately(payload.get("response_url", ""), reason)
