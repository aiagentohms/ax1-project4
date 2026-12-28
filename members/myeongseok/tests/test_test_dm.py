"""다른 팀원에게는 전송하지 않는 DM 테스트 경계를 검사합니다."""

import asyncio
import json

import pytest

from members.myeongseok.src.registration_worker import register_one
from members.myeongseok.src.slack_api import SlackFailure
from members.myeongseok.src.test_dm import TestDM, messages, notify_test_dm
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_live_extraction import live
from members.myeongseok.tests.test_registration import approved, registration


class Slack:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    async def call(self, method, **payload):
        self.calls.append((method, payload))
        if self.fail:
            raise SlackFailure(True)
        return {"ok": True, "ts": "123.456"}


def ready(registration):
    reviews, _, _, runner, *_ = registration
    approval = approved(registration)
    asyncio.run(register_one(runner))
    jobs = TestDM(reviews.store, "UTEST")
    return jobs, approval, runner


def test_groups_by_intended_owner_but_never_mentions_them():
    def item(owner):
        return {
            "kind": "action_items",
            "disposition": "REGISTER",
            "edited": {
                "owner": owner,
                "owner_name": owner,
                "text": "<!channel> <@UOTHER>",
                "due": None,
            },
        }

    result = messages(
        {
            "registration_items": [
                item("UA"),
                item("UA"),
                item("UB"),
                {"kind": "decisions", "disposition": "REGISTER", "edited": {"text": "결정"}},
            ]
        }
    )
    assert [owner for owner, _ in result] == ["UA", "UB"]
    assert "2." in result[0][1]
    assert all("실제 담당자에게는 전송하지 않았습니다" in text for _, text in result)


def test_only_admin_is_actual_recipient_and_duplicate_preview_is_ignored(registration):
    jobs, approval, _ = ready(registration)
    assert jobs.enqueue(approval) == 0
    assert jobs.enqueue(approval, explicit_preview=True) == 1
    assert jobs.enqueue(approval, explicit_preview=True) == 0
    slack = Slack()
    assert asyncio.run(notify_test_dm(jobs, slack))
    assert slack.calls[0][1]["channel"] == "UTEST"
    assert slack.calls[0][1]["mrkdwn"] is False
    assert slack.calls[0][1]["parse"] == "none"
    assert not asyncio.run(notify_test_dm(TestDM(jobs.store, "UTEST"), slack))
    assert len(slack.calls) == 1


def test_new_success_is_enqueued_without_retroactive_send(registration):
    reviews, _, _, runner, *_ = registration
    jobs = TestDM(reviews.store, "UTEST")
    approval = approved(registration)
    slack = Slack()
    assert not asyncio.run(notify_test_dm(jobs, slack))
    asyncio.run(register_one(runner))
    assert asyncio.run(notify_test_dm(jobs, slack))
    assert runner.jobs.get(approval)["status"] == "SUCCEEDED"


def test_failure_does_not_rollback_or_blindly_resend(registration):
    jobs, approval, runner = ready(registration)
    jobs.enqueue(approval, explicit_preview=True)
    slack = Slack(fail=True)
    assert asyncio.run(notify_test_dm(jobs, slack))
    assert not asyncio.run(notify_test_dm(jobs, slack))
    assert runner.jobs.get(approval)["status"] == "SUCCEEDED"
    with jobs.store.connect() as db:
        assert db.execute("SELECT status FROM test_dm_outbox").fetchone()[0] == "MANUAL_REQUIRED"
    assert len(slack.calls) == 1


def test_tampered_recipient_is_blocked(registration):
    jobs, approval, _ = ready(registration)
    jobs.enqueue(approval, explicit_preview=True)
    with jobs.store.connect() as db:
        db.execute("UPDATE test_dm_outbox SET recipient='UOTHER'")
    slack = Slack()
    assert not asyncio.run(notify_test_dm(jobs, slack))
    assert not slack.calls


def test_pending_or_failed_registration_cannot_be_previewed(registration):
    reviews, _, _, _, *_ = registration
    approval = approved(registration)
    jobs = TestDM(reviews.store, "UTEST")
    with pytest.raises(ValueError):
        jobs.enqueue(approval, explicit_preview=True)


def test_long_group_is_split_without_exceeding_message_limit():
    entry = {
        "kind": "action_items",
        "disposition": "REGISTER",
        "edited": {"owner": "UA", "owner_name": "담당자", "text": "가" * 1000},
    }
    result = messages({"registration_items": [entry] * 20})
    assert len(result) > 1
    assert all(len(text) <= 3500 for _, text in result)


def test_expired_sending_is_manual_instead_of_duplicate(registration):
    jobs, approval, _ = ready(registration)
    jobs.enqueue(approval, explicit_preview=True)
    assert jobs.claim()
    with jobs.store.connect() as db:
        db.execute("UPDATE test_dm_outbox SET lease=0")
    assert jobs.claim() is None
    with jobs.store.connect() as db:
        assert db.execute("SELECT status FROM test_dm_outbox").fetchone()[0] == "MANUAL_REQUIRED"
