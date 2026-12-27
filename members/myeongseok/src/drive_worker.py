"""사람이 승인한 전사본만 다운로드·검증·보관합니다."""
from __future__ import annotations

import hashlib
from pathlib import PurePath
from typing import Any

from starlette.concurrency import run_in_threadpool

from .archive_store import ArchiveStore
from .drive_api import DriveFailure, MAX_BYTES
from .slack_api import SlackFailure


async def archive_one(archives: ArchiveStore, slack: Any, drive: Any, watcher: Any = None) -> bool:
    job = await run_in_threadpool(archives.claim)
    if job is None:
        return False
    try:
        row = await run_in_threadpool(archives.intakes.get, job["intake"])
        folder = job["folder_id"] or drive.settings.folder_id
        if row["file_id"].startswith("drive:"):
            if watcher is None:
                raise ValueError("Drive 직접 입력 연결이 필요합니다.")
            remote = await run_in_threadpool(watcher.metadata, job["intake"])
            if folder != remote["folder"]:
                raise ValueError("Drive 전용 폴더가 변경됐습니다.")
            if not job["drive_id"]:
                await run_in_threadpool(archives.prepare, job["intake"], remote["id"], folder, remote["digest"])
            elif job["drive_id"] != remote["id"] or job["digest"] != remote["digest"]:
                raise ValueError("승인한 Drive 원본이 변경됐습니다.")
            await run_in_threadpool(archives.complete, job["intake"])
            return True
        await run_in_threadpool(drive.check_folder, folder)
        # 업로드 성공 직후 PC가 종료됐어도 원격 파일을 확인하여 완료 상태를 복구합니다.
        if job["drive_id"]:
            remote = await run_in_threadpool(drive.metadata, job["drive_id"])
            if remote is not None:
                if (remote.get("trashed") or folder not in remote.get("parents", [])
                        or remote.get("md5Checksum") != job["digest"]
                        or remote.get("appProperties", {}).get("dispatch_intake") != job["intake"]):
                    raise DriveFailure()
                await run_in_threadpool(archives.complete, job["intake"])
                return True
        file = (await slack.call("files.info", file=row["file_id"]))["file"]
        name = file.get("name", "")
        if (not isinstance(name, str) or PurePath(name).suffix.lower() not in {".txt", ".md"}
                or file.get("is_external") or file.get("mode") not in {"hosted", "snippet"}
                or not 0 < int(file.get("size", 0)) <= MAX_BYTES):
            raise ValueError("Slack에 직접 올린 5MB 이하 전사본만 보관합니다.")
        data = await slack.download(file.get("url_private_download") or file["url_private"], MAX_BYTES)
        text = data.decode("utf-8-sig")
        if not text.strip() or "\x00" in text:
            raise ValueError("내용이 있는 UTF-8 전사본이 필요합니다.")
        # MD5는 Drive가 제공하는 전송 무결성 값과 비교하는 용도입니다.
        digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
        if job["digest"] and job["digest"] != digest:
            raise ValueError("재시도 중 원본 파일이 바뀌었습니다.")
        if not job["drive_id"]:
            identity = await run_in_threadpool(drive.generate_id)
            await run_in_threadpool(archives.prepare, job["intake"], identity, folder, digest)
            job = await run_in_threadpool(archives.get, job["intake"])
        await run_in_threadpool(drive.upload, job["drive_id"], folder, name, data, job["intake"], digest)
        await run_in_threadpool(archives.complete, job["intake"])
    except (DriveFailure, SlackFailure) as exc:
        await run_in_threadpool(archives.fail, job, type(exc).__name__, exc.retryable)
    except Exception as exc:
        await run_in_threadpool(archives.fail, job, type(exc).__name__, False)
    return True


async def notify_one(archives: ArchiveStore, slack: Any) -> bool:
    job = await run_in_threadpool(archives.claim_notice)
    if job is None:
        return False
    row = await run_in_threadpool(archives.intakes.get, job["intake"])
    try:
        await slack.call("chat.postMessage", channel=row["channel"], thread_ts=row["message_ts"],
                         text="전사본을 Google Drive에 보관했습니다. AI 연결이 준비되면 추출 결과를 이 스레드로 안내합니다. 업무는 등록하지 않았습니다.",
                         unfurl_links=False, unfurl_media=False)
        await run_in_threadpool(archives.notice_done, job["intake"])
    except SlackFailure:
        # 알림 실패는 보관 결과를 되돌리지 않으며, 최대 4회만 안내합니다.
        pass
    return True
