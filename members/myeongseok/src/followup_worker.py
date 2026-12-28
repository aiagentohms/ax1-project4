"""사람이 요청한 업무 상태·배정 변경과 제한 재시도 및 역순 보상."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from starlette.concurrency import run_in_threadpool

from .followup_store import Followups
from .service_config import ServiceFailure


class FollowupRunner:
    def __init__(self, jobs: Followups, target: dict[str, str], notion: Any, calendar: Any):
        self.jobs, self.target, self.notion, self.calendar = jobs, target, notion, calendar

    def run(self, row: dict[str, Any]) -> None:
        if json.loads(row["target"]) != self.target:
            self.jobs.finish(row, "MANUAL_REQUIRED", "TargetChanged")
            return
        before, after = row["before"], row["after"]
        # 새 기한이 생긴 업무에는 결정적인 새 일정 ID를 먼저 저장합니다.
        if after["item"].get("due") and not after["calendar_id"] and after["state"] != "CANCELLED":
            after["calendar_id"] = hashlib.sha256((row["id"] + ":calendar").encode()).hexdigest()
            row["new_calendar"] = after["calendar_id"]
            with self.jobs.store.connect() as db:
                db.execute(
                    "UPDATE task_changes SET after=?,new_calendar=? WHERE id=?",
                    (json.dumps(after, ensure_ascii=False), after["calendar_id"], row["id"]),
                )
        try:
            # 복구 중에는 이 실행에서 이미 성공했을 수 있는 단계를 다시 조회합니다.
            self.notion.apply_task(after, before)
            self.calendar.apply_task(after, before)
            self.jobs.finish(row, "SUCCEEDED")
        except ServiceFailure as exc:
            if exc.manual:
                self.jobs.finish(row, "MANUAL_REQUIRED", "RemoteConflict")
            elif exc.retryable and row["attempts"] < 4:
                with self.jobs.store.connect() as db:
                    db.execute(
                        "UPDATE task_changes SET status='RETRY',lease=0,due=? WHERE id=?",
                        (time.time() + 30 * 2 ** (row["attempts"] - 1), row["id"]),
                    )
            elif exc.uncertain:
                self.jobs.finish(row, "MANUAL_REQUIRED", "RemoteOutcomeUnknown")
            else:
                try:
                    # 이전 시도의 부분 성공도 포함해 양쪽을 원래 상태로 복구합니다.
                    if after["calendar_id"] != before["calendar_id"]:
                        self.calendar.remove(after["calendar_id"], after["calendar_id"])
                    else:
                        self.calendar.apply_task(before, after)
                    self.notion.apply_task(before, after)
                    self.jobs.finish(row, "COMPENSATED", "ServiceFailure")
                except Exception:
                    self.jobs.finish(row, "MANUAL_REQUIRED", "CompensationFailure")
        except Exception:
            self.jobs.finish(row, "MANUAL_REQUIRED", "LocalExecutionError")


async def followup_one(runner: FollowupRunner) -> bool:
    await run_in_threadpool(runner.jobs.seed)
    row = await run_in_threadpool(runner.jobs.claim)
    if row is None:
        return False
    await run_in_threadpool(runner.run, row)
    return True
