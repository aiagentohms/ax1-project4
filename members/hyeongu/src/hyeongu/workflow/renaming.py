"""승인자가 화자 이름을 고치면 대본을 고쳐 다시 분석한다. 전사는 다시 하지 않는다."""

from dataclasses import replace
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool, open_pool
from hyeongu.core.meetings import get_speakers, get_transcript, get_upload, save_transcript
from hyeongu.core.runs import create_run, get_run, get_status, run_lock
from hyeongu.extraction.speakers import rename
from hyeongu.integrations.slack_views import NO_NAME
from hyeongu.models import Speaker
from hyeongu.workflow.intake import process_meeting
from hyeongu.workflow.runner import refuse, resume


def blocks_approval(run_id: UUID, actor: str, chosen: dict[str, str]) -> bool:
    """이름을 바꿔 두었거나 전에 고치다가 꺼진 실행이면, 승인을 막고 기록한다."""
    if not chosen:
        return False

    with open_pool() as pool:
        if get_status(pool, run_id) != "WAITING_APPROVAL":
            return False

        speakers = read_speakers(pool, run_id)

        if apply_names(speakers, chosen) == speakers and find_next(pool, run_id) is None:
            return False

        refuse(pool, run_id, "approval", actor, "화자 이름을 바꾸고 다시 분석하지 않았습니다.")

        return True


def reanalyze(run_id: UUID, actor: str, chosen: dict[str, str]) -> str | None:
    """이 분석은 거절로 끝내고, 이름을 고친 대본으로 새 실행을 만든다. 할 수 없으면 그 이유.

    chosen은 화자 번호(1부터) → 이름. 새 실행을 먼저 만들므로 도중에 꺼져도 다시 누를 수 있고,
    이벤트 ID가 같아 여러 번 눌러도 새 실행은 하나다 (T4, T5).
    """
    with open_pool() as pool:
        with run_lock(pool, run_id) as locked:
            reason = "다른 곳에서 처리 중입니다."
            new_id = None

            if locked:
                reason = problem(pool, run_id, actor, chosen)
            if reason is None:
                new_id = prepare(pool, run_id, actor, chosen)
            else:
                refuse(pool, run_id, "rename", actor, reason)

        if new_id is None:
            return reason

        meeting = get_upload(pool, new_id)

    assert meeting is not None
    accepted, _ = resume(run_id, "reject", actor, renamed=True)

    if not accepted:  # 잠금을 푼 사이에 다른 버튼이 먼저 처리됐다
        return "이미 처리한 회의입니다."

    process_meeting(new_id, meeting)

    return None


def problem(pool: Pool, run_id: UUID, actor: str, chosen: dict[str, str]) -> str | None:
    run = get_run(pool, run_id)

    if run is None:
        return "없는 회의입니다."
    if run["approver_id"] != actor:
        return "승인자가 아닙니다."
    if run["status"] != "WAITING_APPROVAL":
        return "이미 처리한 회의입니다."

    meeting = get_upload(pool, run_id)
    speakers = read_speakers(pool, run_id)

    if meeting is None or not speakers:
        return "녹음으로 올린 회의가 아닙니다."

    names = {NO_NAME, *(person.name for person in meeting.attendees)}

    if not chosen.keys() <= {str(n) for n in range(1, len(speakers) + 1)}:
        return "없는 화자입니다."
    if not names.issuperset(chosen.values()):
        return "참석자가 아닌 이름입니다."

    # 전에 누르다가 꺼졌으면 이름은 이미 고쳐졌고 새 실행만 남아 있다
    if apply_names(speakers, chosen) == speakers and find_next(pool, run_id) is None:
        return "바꾼 이름이 없습니다. 이름을 고른 뒤 눌러 주세요."

    return None


def prepare(pool: Pool, run_id: UUID, actor: str, chosen: dict[str, str]) -> UUID:
    """대본의 이름을 고치고 새 실행을 만든다."""
    run = get_run(pool, run_id)
    assert run is not None
    meeting_id = run["meeting_id"]
    before = read_speakers(pool, run_id)
    after = apply_names(before, chosen)
    transcript = get_transcript(pool, meeting_id)
    assert transcript is not None

    # 이름을 고친 뒤 꺼져도 다시 누를 수 있게, 새 실행부터 만든다
    new_id, _ = create_run(pool, event_id(run_id), meeting_id, run["approver_id"])
    save_transcript(pool, meeting_id, rename(transcript, after), after)

    detail = {
        "new_run_id": str(new_id),
        "names": {old.label: [old.name, new.name] for old, new in zip(before, after) if old != new},
    }
    with pool.connection() as conn:
        write_log(conn, "rename", run_id=run_id, actor=actor, detail=detail)

    return new_id


def event_id(run_id: UUID) -> str:
    return f"rename-{run_id}"


def find_next(pool: Pool, run_id: UUID) -> UUID | None:
    """이 실행의 이름을 고쳐 만든 새 실행."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT run_id FROM runs WHERE event_id = %s", (event_id(run_id),)
        ).fetchone()

    return row["run_id"] if row else None


def read_speakers(pool: Pool, run_id: UUID) -> list[Speaker]:
    run = get_run(pool, run_id)

    return get_speakers(pool, run["meeting_id"]) if run else []


def new_name(speaker: Speaker, choice: str | None) -> str | None:
    if choice is None:
        return speaker.name

    return None if choice == NO_NAME else choice


def apply_names(speakers: list[Speaker], chosen: dict[str, str]) -> list[Speaker]:
    """고른 이름으로 바꾼 사본. 고르지 않은 화자는 그대로 둔다."""
    return [
        replace(speaker, name=name, source="승인자")
        if (name := new_name(speaker, chosen.get(str(order)))) != speaker.name
        else speaker
        for order, speaker in enumerate(speakers, start=1)
    ]
