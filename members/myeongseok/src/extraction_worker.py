"""추출 작업과 결과 안내를 분리한 단일 PC 워커."""

from __future__ import annotations

import sqlite3
from typing import Any

from starlette.concurrency import run_in_threadpool

from .drive_api import DriveFailure
from .extraction_store import ExtractionStore
from .extraction_ui import result_notice
from .live_extraction import LiveExtraction
from .slack_api import SlackFailure


async def extract_one(jobs: ExtractionStore, pipeline: LiveExtraction) -> bool:
    job = await run_in_threadpool(jobs.claim)
    if job is None:
        return False
    try:
        await run_in_threadpool(pipeline.run, job["intake"])
    except DriveFailure as exc:
        await run_in_threadpool(jobs.fail, job["intake"], "DriveFailure", exc.retryable)
    except (OSError, sqlite3.Error) as exc:
        await run_in_threadpool(jobs.fail, job["intake"], type(exc).__name__, True)
    except Exception as exc:
        # API·검증 오류 원문에는 전사본이나 키가 있을 수 있어 클래스명만 기록합니다.
        await run_in_threadpool(jobs.fail, job["intake"], type(exc).__name__, False)
    return True


async def notify_extraction(jobs: ExtractionStore, slack: Any) -> bool:
    job = await run_in_threadpool(jobs.claim_notice)
    if job is None:
        return False
    row = await run_in_threadpool(jobs.archives.intakes.get, job["intake"])
    try:
        await slack.call(
            "chat.postMessage",
            **result_notice(job, row["channel"], row["message_ts"]),
            unfurl_links=False,
            unfurl_media=False,
        )
        await run_in_threadpool(jobs.notice_done, job["intake"])
    except SlackFailure:
        pass
    return True
