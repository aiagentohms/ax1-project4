"""새 사람 승인에 포함된 외부 반영만 실행하고 실패하면 역순 보상합니다."""

from __future__ import annotations

import json
from typing import Any

from starlette.concurrency import run_in_threadpool

from .registration_store import Registrations
from .service_config import ServiceFailure
from .slack_api import SlackFailure


class RegistrationRunner:
    def __init__(self, jobs: Registrations, target: dict[str, str], notion: Any, calendar: Any):
        self.jobs, self.target, self.services = (
            jobs,
            target,
            {"notion": notion, "calendar": calendar},
        )

    def run(self, row: dict[str, Any]) -> None:
        approval = row["approval"]
        if json.loads(row["target"]) != self.target:
            self.jobs.finish(approval, "MANUAL_REQUIRED", "TargetChanged")
            return
        if row["status"] == "COMPENSATING":
            self.compensate(row)
            return
        active = None
        try:
            if not self.jobs.operations(approval):
                self.jobs.finish(approval, "SUCCEEDED")
                return
            # 두 서비스 준비 상태를 먼저 확인합니다. 이 단계는 외부 데이터를 변경하지 않습니다.
            for service in self.services.values():
                service.check()
            for operation in self.jobs.operations(approval):
                if operation["status"] == "DONE":
                    continue
                self.jobs.touch(approval)
                active = operation
                may_create = operation["status"] == "PENDING"
                self.jobs.op_state(approval, operation["sequence"], "INFLIGHT")
                remote = self.services[operation["service"]].ensure(operation["item"], may_create)
                self.jobs.op_state(approval, operation["sequence"], "DONE", remote)
                active = None
            self.jobs.finish(approval, "SUCCEEDED")
        except ServiceFailure as exc:
            unresolved = any(
                op["status"] == "INFLIGHT"
                and (
                    active is None
                    or op["sequence"] != active["sequence"]
                    or active["status"] == "INFLIGHT"
                )
                for op in self.jobs.operations(approval)
            )
            uncertain = exc.uncertain or unresolved
            if exc.manual:
                self.jobs.finish(approval, "MANUAL_REQUIRED", "ServiceStateUnclear")
            elif exc.retryable and row["attempts"] < 4:
                if not uncertain and active:
                    self.jobs.op_state(approval, active["sequence"], "PENDING")
                self.jobs.retry(approval, "RETRY", "ServiceFailure", row["attempts"])
            elif uncertain:
                # 원격 생성 여부가 불명확하면 새로 만들거나 앞선 결과를 무작정 삭제하지 않습니다.
                self.jobs.finish(approval, "MANUAL_REQUIRED", "RemoteOutcomeUnknown")
            else:
                if active:
                    self.jobs.op_state(approval, active["sequence"], "FAILED")
                self.jobs.finish(approval, "COMPENSATING", "ServiceFailure")
        except Exception:
            self.jobs.finish(approval, "MANUAL_REQUIRED", "LocalExecutionError")

    def compensate(self, row: dict[str, Any]) -> None:
        try:
            for operation in self.jobs.operations(row["approval"], reverse=True):
                self.jobs.touch(row["approval"])
                if operation["status"] == "INFLIGHT":
                    raise ServiceFailure(manual=True)
                if operation["status"] != "DONE":
                    continue
                self.services[operation["service"]].remove(
                    operation["remote_id"], operation["item"]["key"]
                )
                self.jobs.op_state(row["approval"], operation["sequence"], "UNDONE")
            self.jobs.finish(row["approval"], "COMPENSATED")
        except Exception:
            if row["undo_attempts"] < 4:
                self.jobs.retry(
                    row["approval"], "COMPENSATING", "CompensationFailure", row["undo_attempts"]
                )
            else:
                self.jobs.finish(row["approval"], "MANUAL_REQUIRED", "CompensationFailure")


async def register_one(runner: RegistrationRunner) -> bool:
    row = await run_in_threadpool(runner.jobs.claim)
    if row is None:
        return False
    await run_in_threadpool(runner.run, row)
    return True


async def notify_registration(jobs: Registrations, intakes: Any, slack: Any) -> bool:
    row = await run_in_threadpool(jobs.claim_notice)
    if row is None:
        return False
    intake = await run_in_threadpool(intakes.get, row["intake"])
    messages = {
        "SUCCEEDED": "승인된 항목을 Notion·Calendar에 반영했습니다. 기한 없는 업무와 결정·미결은 Calendar에서 제외했습니다.",
        "COMPENSATED": "외부 등록 도중 오류가 발생해 이번 실행에서 반영한 내용을 되돌렸습니다. 원본과 승인 기록은 보존했습니다.",
        "MANUAL_REQUIRED": "외부 반영 상태를 확인해야 합니다. 중복 생성·불확실한 삭제를 중단했으며 관리자의 확인이 필요합니다.",
    }
    if row["status"] == "SUCCEEDED" and not await run_in_threadpool(
        jobs.operations, row["approval"]
    ):
        messages["SUCCEEDED"] = (
            "등록 대상 항목이 0개라 Notion·Calendar 업무 변경 없이 완료했습니다. 원본과 승인 기록은 보존했습니다."
        )
    try:
        await slack.call(
            "chat.postMessage",
            channel=intake["channel"],
            thread_ts=intake["message_ts"],
            text=messages[row["status"]],
        )
        await run_in_threadpool(jobs.notice_done, row["approval"])
    except SlackFailure:
        pass
    return True
