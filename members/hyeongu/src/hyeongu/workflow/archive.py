"""등록을 끝낸 회의의 대본과 녹음을 Google Drive에 저장한다 (D12).

등록 결과에는 영향을 주지 않는다. 실패하면 기록만 남기고 `runner archive`로 다시 한다.
"""

import logging
import mimetypes
from pathlib import Path
from uuid import UUID

from hyeongu.core.audit import write_log
from hyeongu.core.db import Pool
from hyeongu.core.external_items import get_item
from hyeongu.core.meetings import NewMeeting, get_project, get_speakers, get_transcript, get_upload
from hyeongu.integrations import drive, slack
from hyeongu.transcript import check_file

logger = logging.getLogger(__name__)
ROOT_FOLDER = "Dispatch"


def archive(pool: Pool, run_id: UUID) -> bool:
    """저장했으면 True. 연결한 계정이 없거나 Slack에서 올린 회의가 아니면 아무것도 하지 않는다."""
    meeting = get_upload(pool, run_id)

    if meeting is None or not drive.is_connected():
        return False

    try:
        save_files(pool, run_id, meeting)
    except Exception as e:  # 등록은 이미 끝났으므로 어떤 오류도 밖으로 내보내지 않는다
        logger.exception("Drive 저장 실패: %s", run_id)
        log(pool, run_id, "archive_failed", f"{type(e).__name__}: {e}")
        return False

    log(pool, run_id, "archived")

    return True


def save_files(pool: Pool, run_id: UUID, meeting: NewMeeting) -> None:
    """Dispatch/프로젝트/날짜 회의 이름/ 아래에 저장한다. 프로젝트가 없으면 Dispatch 바로 아래."""
    parent = drive.ensure_folder(pool, run_id, "root", ROOT_FOLDER, None)

    if meeting.project_id:
        name = get_project(pool, meeting.project_id).name
        parent = drive.ensure_folder(pool, run_id, f"project:{meeting.project_id}", name, parent)

    title = f"{meeting.date} {meeting.title}"
    folder = drive.ensure_folder(pool, run_id, f"{run_id}:folder", title, parent)

    transcript = get_transcript(pool, meeting.meeting_id)
    assert transcript is not None  # 승인까지 했으면 대본이 있다
    text = transcript.encode()
    drive.upload_file(pool, run_id, f"{run_id}:transcript", "대본.txt", folder, text, "text/plain")

    if get_speakers(pool, meeting.meeting_id):  # 녹음으로 만든 대본이다
        save_recording(pool, run_id, meeting, folder)


def save_recording(pool: Pool, run_id: UUID, meeting: NewMeeting, folder: str) -> None:
    key = f"{run_id}:recording"
    item = get_item(pool, drive.SERVICE, key)

    if item and item.status == "생성됨":  # Slack에서 다시 내려받지 않는다
        return

    name, data = slack.download_file(pool, run_id, meeting.file_id, check_file)
    mime_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    file_name = "녹음" + Path(name).suffix.lower()
    drive.upload_file(pool, run_id, key, file_name, folder, data, mime_type)


def archive_note(pool: Pool, run_id: UUID) -> str | None:
    """등록 완료 메시지에 적을 저장 결과. 아직 저장하지 않았으면 None."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT action FROM audit_logs
            WHERE run_id = %s AND action IN ('archived', 'archive_failed')
            ORDER BY id DESC LIMIT 1
            """,
            (run_id,),
        ).fetchone()

    if row is None:
        return None
    if row["action"] == "archive_failed":
        return "⚠️ Google Drive에 저장하지 못했습니다. 업무 등록은 끝났습니다."

    item = get_item(pool, drive.SERVICE, f"{run_id}:folder")
    assert item is not None

    return f"📁 <{drive.folder_url(item.payload['id'])}|Google Drive에서 회의 파일 보기>"


def log(pool: Pool, run_id: UUID, action: str, error: str | None = None) -> None:
    with pool.connection() as conn:
        write_log(conn, action, run_id=run_id, error=error)
