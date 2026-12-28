"""알림 시각·승인자 교체·보류 재심사의 중복 등록 경계를 검사합니다."""

import asyncio
import json

import pytest

from members.myeongseok.src.registration_worker import register_one
from members.myeongseok.src.review_operations import ReviewOperations
from members.myeongseok.src.review_store import Reviews
from members.myeongseok.src.review_worker import review_one
from members.myeongseok.src.test_dm import TestDM
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_human_review import queue, save
from members.myeongseok.tests.test_live_extraction import live
from members.myeongseok.tests.test_registration import TARGET, registration


def setup_ops(registration):
    reviews, intake, *_ = registration
    reviews.snapshot(intake, "U1")
    TestDM(reviews.store, "U1")
    return ReviewOperations(reviews, "U1")


def test_reminders_once_at_one_hour_and_twenty_four_hours_without_auto_approval(registration):
    ops = setup_ops(registration)
    assert ops.tick(1000) == 0
    assert ops.tick(4599) == 0
    assert ops.tick(4600) == 1
    assert ops.tick(4601) == 0
    assert ops.tick(87400) == 1
    assert ops.tick(90000) == 0
    with ops.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
        assert all(row[0] == "U1" for row in db.execute("SELECT recipient FROM test_dm_outbox"))


def test_approval_cancels_queued_reminders(registration):
    ops = setup_ops(registration)
    reviews, intake, *_ = registration
    ops.tick(0)
    ops.tick(3600)
    queue(reviews, intake)
    ops.tick(3601)
    with ops.store.connect() as db:
        assert db.execute("SELECT status FROM test_dm_outbox").fetchone()[0] == "CANCELLED"


def test_admin_reassign_invalidates_old_actor_and_resets_reminder_clock(registration):
    ops = setup_ops(registration)
    reviews, intake, *_ = registration
    reviews.jobs.archives.intakes.add_member("U2", "새 승인자", "관리", True)
    nonce, _ = reviews.open_form(intake, "U1", 1, "item", "OLD", 0)
    ops.tick(0)
    ops.tick(3600)
    ops.reassign(intake, "U1", 1, "U2")
    with pytest.raises(PermissionError):
        reviews.open_form(intake, "U1", 2, "final", "V")
    assert reviews.open_form(intake, "U2", 2, "final", "V")
    assert ops.tick(4000) == 0
    assert ops.tick(7599) == 0
    assert ops.tick(7600) == 1
    with ops.store.connect() as db:
        assert (
            db.execute("SELECT status FROM test_dm_outbox ORDER BY rowid").fetchone()[0]
            == "CANCELLED"
        )


def test_unregistered_approver_and_nonadmin_reassignment_are_rejected(registration):
    ops = setup_ops(registration)
    _, intake, *_ = registration
    with pytest.raises(PermissionError):
        ops.reassign(intake, "U2", 1, "U1")
    with pytest.raises(PermissionError):
        ops.reassign(intake, "U1", 1, "UUNKNOWN")


def test_reopening_held_items_never_reregisters_prior_success(registration):
    reviews, intake, _, runner, *_ = registration
    job = reviews.jobs.get(intake)
    result = json.loads(job["result"])
    result["extraction"]["action_items"] *= 2
    with reviews.store.connect() as db:
        db.execute(
            "UPDATE live_extractions SET result=? WHERE intake=?", (json.dumps(result), intake)
        )
    save(reviews, intake, position=1, disposition="HOLD")
    queue(reviews, intake)
    asyncio.run(review_one(reviews))
    asyncio.run(register_one(runner))
    snapshot = reviews.snapshot(intake, "U1")
    original_approval = snapshot["approval"]
    reviews.reopen_held(intake, "U1", snapshot["version"])
    reopened = reviews.snapshot(intake, "U1")
    assert reopened["items"][0]["locked"]
    with pytest.raises(ValueError):
        reviews.open_form(intake, "U1", reopened["version"], "item", "V", 0)
    save(reviews, intake, position=1, disposition="REGISTER")
    queue(reviews, intake)
    second = reviews.snapshot(intake, "U1")["approval"]
    assert second != original_approval
    payload = reviews.store.approval(second)["payload"]
    assert [item["position"] for item in payload["registration_items"]] == [1]
    assert runner.jobs.get(original_approval)["status"] == "SUCCEEDED"
