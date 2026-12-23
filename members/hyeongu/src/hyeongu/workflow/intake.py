"""Slack에서 올린 프로젝트와 회의를 받아 워크플로우를 시작한다."""

import logging
from datetime import date
from typing import Any
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool, open_pool
from hyeongu.core.external_items import mark_item, plan_item
from hyeongu.core.http import ExternalError
from hyeongu.core.meetings import (
    NewMeeting,
    create_project,
    get_members,
    link_members,
    list_projects,
    save_meeting,
    save_transcript,
)
from hyeongu.core.runs import change_status, create_run, get_status
from hyeongu.integrations import slack
from hyeongu.integrations.slack_forms import (
    MAX_PROJECTS,
    FormError,
    View,
    chosen_project,
    done_view,
    meeting_view,
    members_view,
    project_view,
    read_links,
    read_meeting_form,
    read_project,
)
from hyeongu.integrations.slack_views import escape, section
from hyeongu.transcript import TranscriptError, decode, parse_transcript
from hyeongu.workflow.runner import run_until_approval

logger = logging.getLogger("uvicorn.error")


def open_form(action: str, trigger_id: str, user_id: str, response_url: str) -> None:
    """버튼을 누른 사람에게 입력창을 연다."""
    try:
        with open_pool() as pool:
            if action == "open_project":
                view = project_view()
            else:
                projects = list_projects(pool, MAX_PROJECTS)
                view = meeting_view(projects, None, [], user_id, date.today())
            slack.open_view(pool, trigger_id, view)
    except Exception:
        logger.exception("입력창을 열지 못함")
        slack.reply_privately(response_url, "입력창을 열지 못했습니다. 다시 눌러 주세요.")


def switch_project(view: View, user_id: str) -> None:
    """고른 프로젝트에 맞게 참석자와 결정권자 칸을 바꾼다."""
    project_id = chosen_project(view)

    try:
        with open_pool() as pool:
            projects = list_projects(pool, MAX_PROJECTS)
            members = get_members(pool, project_id) if project_id else []
            new_view = meeting_view(projects, project_id, members, user_id, date.today())
            slack.update_view(pool, view["id"], new_view)
    except Exception:
        # 화면이 그대로면 제출할 때 다시 고르라고 알려 준다
        logger.exception("입력창을 바꾸지 못함")


def submit(view: View, user_id: str) -> tuple[dict[str, Any] | None, NewMeeting | None]:
    """입력창 제출. Slack에 돌려줄 응답과, 새로 처리할 회의. 응답이 None이면 입력창이 닫힌다."""
    try:
        with open_pool() as pool:
            match view["callback_id"]:
                case "project":
                    return submit_project(pool, view, user_id), None
                case "members":
                    return submit_members(pool, view, user_id), None
                case "meeting":
                    project_id = chosen_project(view)
                    members = get_members(pool, project_id) if project_id else []
                    meeting = read_meeting_form(view, members, user_id)
                    save_meeting(pool, meeting)
                    return None, meeting
                case other:
                    raise ValueError(f"모르는 입력창: {other}")
    except FormError as e:
        return {"response_action": "errors", "errors": e.errors}, None


def submit_project(pool: Pool, view: View, user_id: str) -> dict[str, Any]:
    name, members = read_project(view)
    project_id = create_project(pool, name, members, user_id)

    if project_id is None:
        raise FormError({"name": "같은 이름의 프로젝트가 있습니다."})

    return show(members_view(project_id, escape(name), members))


def submit_members(pool: Pool, view: View, user_id: str) -> dict[str, Any]:
    project_id = UUID(view["private_metadata"])
    links = read_links(view, get_members(pool, project_id))
    link_members(pool, project_id, links, user_id)

    return show(done_view(f"{len(links)}명을 연결했습니다. `/dispatch`에서 회의를 등록하세요."))


def show(view: View) -> dict[str, Any]:
    return {"response_action": "update", "view": view}


def process_meeting(meeting: NewMeeting) -> None:
    """대본을 내려받아 승인 대기까지 실행한다. 진행 상황은 채널 메시지 하나로 알린다."""
    with open_pool() as pool:
        # 같은 입력창이 두 번 오면 여기서 멈춘다 (T4)
        run_id, created = create_run(
            pool, meeting.meeting_id, meeting.meeting_id, meeting.approver_id
        )
        if not created:
            return

        ts = send_receipt(pool, run_id, meeting)

        try:
            name, data = slack.download_file(pool, run_id, meeting.file_id)
            text = decode(name, data)
            parse_transcript(text, {person.name for person in meeting.attendees})
            save_transcript(pool, meeting.meeting_id, text)
            sent = run_until_approval(pool, run_id, meeting.meeting_id)
            result = "✅ 분석했습니다. 승인 메시지를 확인해 주세요."

            if get_status(pool, run_id) == "FAILED":
                result = "❌ 할 일을 뽑지 못했습니다. 다시 올려 주세요."
            elif not sent:
                result = "⚠️ 분석했지만 승인 메시지를 보내지 못했습니다."
        except TranscriptError as e:
            change_status(pool, run_id, "FAILED", "error", error=str(e))
            result = f"❌ {escape(str(e))}"
        except Exception as e:
            logger.exception("회의 처리 실패: %s", run_id)
            if get_status(pool, run_id) != "FAILED":
                change_status(pool, run_id, "FAILED", "error", error=f"{type(e).__name__}: {e}")
            result = "❌ 처리하다가 오류가 났습니다. 다시 올려 주세요."

        update_receipt(pool, run_id, meeting, ts, result)


def send_receipt(pool: Pool, run_id: UUID, meeting: NewMeeting) -> str | None:
    """"분석하는 중" 메시지. 보내지 못해도 회의는 계속 처리한다."""
    _, _, channel = slack.require_settings()
    payload = {"channel": channel}
    item, _ = plan_item(pool, run_id, slack.SERVICE, f"{run_id}:receipt", payload)

    try:
        text, blocks = receipt(meeting, "⏳ 분석하는 중입니다.")
        ts = slack.post_message(pool, run_id, channel, text, blocks)
    except ExternalError as e:
        log_receipt_failure(pool, run_id, e)
        return None

    mark_item(pool, item, "생성됨", ts)

    return ts


def update_receipt(
    pool: Pool, run_id: UUID, meeting: NewMeeting, ts: str | None, result: str
) -> None:
    if ts is None:
        return

    _, _, channel = slack.require_settings()
    text, blocks = receipt(meeting, result)

    try:
        slack.update_message(pool, run_id, channel, ts, text, blocks)
    except ExternalError as e:
        log_receipt_failure(pool, run_id, e)


def receipt(meeting: NewMeeting, result: str) -> tuple[str, list[dict[str, Any]]]:
    text = f"*{escape(meeting.title)}* · {meeting.date} · 올린 사람 <@{meeting.uploaded_by}>\n{result}"

    return f"회의 등록: {meeting.title}", [section(text)]


def log_receipt_failure(pool: Pool, run_id: UUID, error: ExternalError) -> None:
    with pool.connection() as conn:
        write_log(conn, "receipt_message_failed", run_id=run_id, error=str(error))
