"""서명 검증된 사람의 최종 승인만 영속 승인 그래프로 전달합니다."""

from __future__ import annotations

import time
from typing import Any

from starlette.concurrency import run_in_threadpool

from .approval import Approvals
from .review_store import Reviews
from .slack_api import SlackFailure


def apply_approval(reviews: Reviews, row: dict[str, Any]) -> None:
    reviews.require_approver(row["intake"], row["approved_by"])
    approvals = Approvals(reviews.store, reviews.store.path.with_name("review_checkpoints.sqlite3"))
    saved = reviews.store.approval(row["approval"])
    if saved["approver"] != row["approved_by"] or saved["version"] != 1:
        raise PermissionError("저장 이후 승인자가 바뀐 요청입니다. 관리자 확인이 필요합니다.")
    if saved["status"] == "PENDING":
        # https://docs.langchain.com/oss/python/langgraph/interrupts
        approvals.start(row["approval"])
        approvals.resume(
            row["approval"], row["approved_by"], 1, saved["payload"].get("decision", "approve")
        )
    reviews.mark_approved(row["intake"])


async def review_one(reviews: Reviews) -> bool:
    row = await run_in_threadpool(reviews.claim)
    if row is None:
        return False
    try:
        await run_in_threadpool(apply_approval, reviews, row)
    except Exception as exc:
        await run_in_threadpool(reviews.fail, row, type(exc).__name__)
    return True


async def notify_review(reviews: Reviews, slack: Any) -> bool:
    with reviews.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM human_reviews WHERE status IN ('APPROVED','REJECTED','APPROVAL_FAILED') AND notified=0 AND notice_attempts<4 AND notice_due<=? LIMIT 1",
            (time.time(),),
        ).fetchone()
        if row is None:
            return False
        db.execute(
            "UPDATE human_reviews SET notice_attempts=notice_attempts+1,notice_due=? WHERE intake=?",
            (time.time() + 30 * 2 ** row["notice_attempts"], row["intake"]),
        )
    intake = await run_in_threadpool(reviews.jobs.archives.intakes.get, row["intake"])
    text = (
        "최종 승인을 기록했습니다. 등록 대상만 후속 등록 단계로 넘길 준비가 됐으며 보류·제외 항목은 등록하지 않습니다. 현재 Notion·Calendar는 미연결 상태로 실제 업무 등록은 실행하지 않았습니다."
        if row["status"] == "APPROVED"
        else "최종 승인 처리 확인이 필요합니다. 관리자가 실행 상태를 확인해 주세요. 실제 업무는 등록하지 않았습니다."
    )
    if row["status"] == "APPROVED" and row["approval"]:
        approval = await run_in_threadpool(reviews.store.approval, row["approval"])
        if approval["payload"].get("registration_target"):
            text = "최종 승인을 기록했습니다. 승인 화면에서 동의한 Notion·Calendar 등록을 처리하고 별도로 결과를 안내합니다."
    if row["status"] == "REJECTED":
        text = "전체 등록 거절을 기록했습니다. 이번 요청으로 Notion·Calendar 업무를 등록하지 않았습니다."
    try:
        await slack.call(
            "chat.postMessage", channel=intake["channel"], thread_ts=intake["message_ts"], text=text
        )
        with reviews.store.connect() as db:
            db.execute("UPDATE human_reviews SET notified=1 WHERE intake=?", (row["intake"],))
    except SlackFailure:
        pass
    return True
