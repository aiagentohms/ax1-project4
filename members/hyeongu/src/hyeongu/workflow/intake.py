"""Slack에서 올린 프로젝트와 회의를 받아 워크플로우를 시작한다."""

import logging
from collections.abc import Callable
from datetime import date
from functools import partial
from typing import Any
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.config import settings
from hyeongu.core.db import Pool, open_pool
from hyeongu.core.external_items import get_item, mark_item, plan_item
from hyeongu.core.http import ExternalError
from hyeongu.core.meetings import (
    NewMeeting,
    attendee_roles,
    create_project,
    end_project,
    get_members,
    get_project,
    get_transcript,
    get_upload,
    link_members,
    list_endable_projects,
    list_projects,
    project_of_channel,
    save_meeting,
    save_transcript,
)
from hyeongu.core.runs import change_status, create_run, get_status, run_lock
from hyeongu.core.voices import discard, recognize, save_voices
from hyeongu.extraction.speakers import find_speakers, write_transcript
from hyeongu.integrations import slack, speech
from hyeongu.integrations.slack_forms import (
    MAX_PROJECTS,
    FormError,
    View,
    chosen_project,
    done_view,
    end_view,
    meeting_view,
    members_view,
    project_view,
    read_end,
    read_links,
    read_meeting_form,
    read_project,
)
from hyeongu.integrations.slack_blocks import Block, context, escape, header, section
from hyeongu.transcript import (
    TranscriptError,
    check_file,
    decode,
    is_audio,
    parse_transcript,
)
from hyeongu.workflow.channels import close_channel, ensure_channel, invite, open_channel
from hyeongu.workflow.runner import run_analysis, send_if_waiting

logger = logging.getLogger("uvicorn.error")


def open_form(
    action: str, trigger_id: str, user_id: str, response_url: str, channel_id: str | None
) -> None:
    """명령을 치거나 버튼을 누른 사람에게 입력창을 연다.

    회의 등록과 프로젝트 종료를 프로젝트 채널에서 열면 그 프로젝트를 골라 둔다.
    """
    try:
        with open_pool() as pool:
            if action == "open_project":
                view = project_view()
            elif action == "open_end":
                projects = list_endable_projects(pool, user_id, MAX_PROJECTS)
                current = project_of_channel(pool, channel_id)
                view = end_view(projects, current[0] if current else None)
            else:
                projects = list_projects(pool, MAX_PROJECTS)
                current = project_of_channel(pool, channel_id)
                project_id = current[0] if current else None
                members = get_members(pool, project_id) if project_id else []

                if current and current not in projects:  # 오래된 프로젝트라 목록에서 빠졌다
                    projects = [current, *projects[: MAX_PROJECTS - 1]]

                view = meeting_view(projects, project_id, members, user_id, date.today())
            slack.open_view(pool, trigger_id, view)
    except Exception:
        logger.exception("입력창을 열지 못함")
        slack.reply_privately(response_url, "입력창을 열지 못했습니다. 다시 해 주세요.")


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


def submit(view: View, user_id: str) -> tuple[dict[str, Any] | None, Callable[[], None] | None]:
    """입력창 제출. Slack에 돌려줄 응답과, 응답한 뒤에 할 일. 응답이 None이면 입력창이 닫힌다."""
    try:
        with open_pool() as pool:
            match view["callback_id"]:
                case "project":
                    return submit_project(pool, view, user_id), None
                case "members":
                    project_id = UUID(view["private_metadata"])
                    answer = submit_members(pool, view, project_id, user_id)
                    return answer, partial(open_channel, project_id)
                case "meeting":
                    project_id = chosen_project(view)

                    if project_id and get_project(pool, project_id).ended:  # 입력창을 연 뒤에 종료했다
                        raise FormError({"title": "종료한 프로젝트입니다. 다른 프로젝트를 골라 주세요."})

                    members = get_members(pool, project_id) if project_id else []
                    meeting = read_meeting_form(view, members, user_id)
                    save_meeting(pool, meeting)

                    # 응답한 직후 꺼져도 이어서 할 수 있게, 응답하기 전에 실행을 만든다
                    run_id, created = create_run(
                        pool, meeting.meeting_id, meeting.meeting_id, meeting.approver_id
                    )
                    if not created:  # 같은 입력창이 두 번 오면 여기서 멈춘다 (T4)
                        return None, None

                    return None, partial(process_meeting, run_id, meeting)
                case "end":
                    project_id = read_end(view)

                    if reason := end_project(pool, project_id, user_id):
                        raise FormError({"project": reason})

                    answer = show(done_view("프로젝트를 종료했습니다. 채널도 보관합니다."))
                    return answer, partial(close_channel, project_id, user_id)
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


def submit_members(pool: Pool, view: View, project_id: UUID, user_id: str) -> dict[str, Any]:
    links = read_links(view, get_members(pool, project_id))
    link_members(pool, project_id, links, user_id)

    text = f"{len(links)}명을 연결했습니다. 프로젝트 채널을 만들어 초대합니다. 이제 회의를 등록할 수 있습니다."

    return show(done_view(text))


def show(view: View) -> dict[str, Any]:
    return {"response_action": "update", "view": view}


def process_meeting(run_id: UUID, meeting: NewMeeting) -> None:
    """대본을 내려받아 승인 대기까지 실행한다. 진행 상황은 올린 사람에게 DM 하나로 알린다."""
    with open_pool() as pool:
        with run_lock(pool, run_id) as locked:  # 처리하는 동안 continue_run이 끼어들지 못한다
            # 잠금을 잡기 전에 continue_run이 먼저 처리했을 수 있다
            if not locked or get_status(pool, run_id) != "RECEIVED":
                return

            prepare_channel(pool, run_id, meeting)
            send_receipt(pool, run_id, meeting)
            failure = analyze(pool, run_id, meeting)

        report(pool, run_id, meeting, failure)


def continue_analysis(pool: Pool, run_id: UUID) -> Callable[[], object]:
    """분석하다가 꺼진 실행을 이어서 한다. 돌려준 함수는 run_lock을 푼 뒤에 부른다."""
    meeting = get_upload(pool, run_id)

    if meeting is None:
        run_analysis(pool, run_id)
        return partial(send_if_waiting, pool, run_id)

    prepare_channel(pool, run_id, meeting)
    if get_item(pool, slack.SERVICE, f"{run_id}:receipt") is None:  # 접수 DM을 보내기 전에 꺼졌다
        send_receipt(pool, run_id, meeting)
    failure = analyze(pool, run_id, meeting)

    return partial(report, pool, run_id, meeting, failure)


def analyze(pool: Pool, run_id: UUID, meeting: NewMeeting) -> str | None:
    """대본을 내려받아 승인 대기까지 실행한다. 실패하면 올린 사람에게 보여 줄 이유."""
    progress = Progress(pool, run_id, meeting)

    try:
        # 이어서 하거나 화자 이름을 고쳐 다시 분석할 때는 대본이 이미 있다
        if get_transcript(pool, meeting.meeting_id) is None:
            check = partial(check_upload, progress)
            name, data = slack.download_file(pool, run_id, meeting.file_id, check)
            if is_audio(name):
                read_recording(pool, run_id, meeting, data, progress)
            else:
                text = decode(data)
                parse_transcript(text, {person.name for person in meeting.attendees})
                save_transcript(pool, meeting.meeting_id, text)

        run_analysis(pool, run_id)
    except TranscriptError as e:
        change_status(pool, run_id, "FAILED", "error", error=str(e))
        return progress.stopped() + escape(str(e))
    except Exception as e:
        logger.exception("회의 처리 실패: %s", run_id)
        if get_status(pool, run_id) != "FAILED":
            change_status(pool, run_id, "FAILED", "error", error=f"{type(e).__name__}: {e}")
        return progress.stopped() + "처리하다가 오류가 났습니다."

    if get_status(pool, run_id) == "FAILED":
        return progress.stopped() + "업무를 뽑지 못했습니다."

    return None


class Progress:
    """접수 DM에 보여 줄 분석 단계. 단계가 바뀔 때만 DM을 고친다.

    녹음만 단계가 여럿이다. 대본이면 시작하지 않으므로 DM은 처음 모양 그대로다.
    """

    STEPS = ("녹음 보내기", "글로 옮기기", "화자 이름 붙이기", "업무 뽑기")

    def __init__(self, pool: Pool, run_id: UUID, meeting: NewMeeting) -> None:
        self.pool, self.run_id, self.meeting = pool, run_id, meeting
        self.step: int | None = None

    def start(self) -> None:
        if self.step is None:
            self.step = 0
            self.show()

    def next(self) -> None:
        if self.step is not None:
            self.step += 1
            self.show()

    def show(self) -> None:
        assert self.step is not None
        marks = ["✅"] * self.step + ["⏳"] + ["▫️"] * len(self.STEPS)
        steps = "\n".join(f"{mark} {name}" for mark, name in zip(marks, self.STEPS))
        update_receipt(self.pool, self.run_id, self.meeting, [ANALYZING[0], section(steps)])

    def stopped(self) -> str:
        """실패한 이유 앞에 붙일 말."""
        return "" if self.step is None else f"*{self.STEPS[self.step]}* 단계에서 멈췄습니다.\n"


def check_upload(progress: Progress, name: str, size: int) -> None:
    """내려받기 전에 형식과 크기, 전사 서버 설정을 본다."""
    check_file(name, size)

    if is_audio(name):
        speech.require_settings()
        progress.start()


def read_recording(
    pool: Pool, run_id: UUID, meeting: NewMeeting, data: bytes, progress: Progress
) -> None:
    """녹음을 글로 옮기고 화자에 이름을 붙여 대본으로 저장한다.

    작업 ID로 실행 ID를 쓰므로, 도중에 꺼졌다가 이어서 해도 전사는 한 번만 한다 (T4, T6).
    """
    project = meeting.project_id if settings.voice_memory else None
    recording = speech.transcribe(
        pool, run_id, run_id, data, on_sent=progress.next, voices=project is not None
    )
    progress.next()
    attendees = attendee_roles(meeting.attendees, meeting.decider)
    known: dict[str, str] = {}
    if project and recording.voices:
        known = recognize(pool, project, attendees, recording.voices)
        save_voices(pool, project, meeting.meeting_id, recording.voices)
    speakers, attempts = find_speakers(attendees, recording.segments, known)

    with pool.connection() as conn:
        if known:
            write_log(conn, "voices_recognized", run_id=run_id, detail={"names": known})
        for number, attempt in enumerate(attempts, start=1):
            detail = {"llm": attempt.call.model_dump(mode="json"), "dropped": attempt.dropped}
            write_log(
                conn,
                "speaker_mapping",
                run_id=run_id,
                attempt=number,
                error=attempt.error,
                detail=detail,
            )

    save_transcript(
        pool, meeting.meeting_id, write_transcript(recording.segments, speakers), speakers
    )
    speech.forget(pool, run_id, run_id)
    progress.next()


def report(pool: Pool, run_id: UUID, meeting: NewMeeting, failure: str | None) -> None:
    """분석했으면 승인 메시지를 보내고, 올린 사람의 DM을 결과로 바꾼다."""
    if failure:
        discard(pool, run_id)
        guide = context("고친 뒤 회의를 다시 올려 주세요.")
        result = [header("❌ 회의 분석 실패"), section(failure), guide]
    elif send_if_waiting(pool, run_id):
        if meeting.approver_id == meeting.uploaded_by and delete_receipt(pool, run_id):
            return  # 바로 아래에 승인 메시지가 있다
        sent = f"승인자 <@{meeting.approver_id}>에게 승인 메시지를 보냈습니다."
        result = [header("📨 회의 분석 완료"), section(sent)]
    else:
        reason = "분석은 끝났지만 승인자에게 메시지를 보내지 못했습니다."
        result = [header("⚠️ 승인 메시지 전송 실패"), section(reason)]

    update_receipt(pool, run_id, meeting, result)


def prepare_channel(pool: Pool, run_id: UUID, meeting: NewMeeting) -> None:
    """프로젝트 회의면 채널이 있게 하고, 올린 사람과 승인자를 초대한다."""
    if meeting.project_id is None:
        return

    try:
        if channel := ensure_channel(pool, meeting.project_id):
            invite(pool, run_id, channel, [meeting.uploaded_by, meeting.approver_id])
    except Exception:
        # 채널이 없어도 접수와 승인은 DM으로 간다
        logger.exception("프로젝트 채널을 준비하지 못함: %s", meeting.project_id)


ANALYZING = [header("⏳ 회의 분석 중"), section("끝나면 이 메시지가 바뀝니다.")]


def send_receipt(pool: Pool, run_id: UUID, meeting: NewMeeting) -> None:
    """"분석하는 중" 메시지. 보내지 못해도 회의는 계속 처리한다."""
    payload = {"channel": meeting.uploaded_by}
    item, _ = plan_item(pool, run_id, slack.SERVICE, f"{run_id}:receipt", payload)

    try:
        text, blocks = receipt(meeting, ANALYZING)
        channel, ts = slack.post_message(pool, run_id, meeting.uploaded_by, text, blocks)
    except ExternalError as e:
        log_receipt_failure(pool, run_id, e)
        return

    mark_item(pool, item, "생성됨", ts, {"channel": channel})


def update_receipt(pool: Pool, run_id: UUID, meeting: NewMeeting, result: list[Block]) -> None:
    item = get_item(pool, slack.SERVICE, f"{run_id}:receipt")

    if item is None or item.external_id is None:
        return

    text, blocks = receipt(meeting, result)

    try:
        slack.update_message(
            pool, run_id, item.payload["channel"], item.external_id, text, blocks
        )
    except ExternalError as e:
        log_receipt_failure(pool, run_id, e)


def delete_receipt(pool: Pool, run_id: UUID) -> bool:
    item = get_item(pool, slack.SERVICE, f"{run_id}:receipt")

    if item is None or item.external_id is None:
        return True

    try:
        slack.delete_message(pool, run_id, item.payload["channel"], item.external_id)
    except ExternalError as e:
        log_receipt_failure(pool, run_id, e)
        return False

    mark_item(pool, item, "되돌림", item.external_id)

    return True


def receipt(meeting: NewMeeting, result: list[Block]) -> tuple[str, list[Block]]:
    """접수 메시지. result의 제목 바로 아래에 회의 정보를 넣는다."""
    title, *body = result
    about = f"*{escape(meeting.title)}* · {meeting.date} · 올린 사람 <@{meeting.uploaded_by}>"

    return f"회의 등록: {meeting.title}", [title, context(about), *body]


def log_receipt_failure(pool: Pool, run_id: UUID, error: ExternalError) -> None:
    with pool.connection() as conn:
        write_log(conn, "receipt_message_failed", run_id=run_id, error=str(error))
