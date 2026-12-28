"""상태 캔버스가 본인에게만 공유되고 중복 생성되지 않는지 검사합니다."""

import asyncio

from members.myeongseok.src.followup_store import Followups
from members.myeongseok.src.registration_worker import register_one
from members.myeongseok.src.slack_api import SlackFailure
from members.myeongseok.src.status_canvas import StatusCanvas
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_live_extraction import live
from members.myeongseok.tests.test_registration import approved, registration


class Slack:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    async def call(self, method, **payload):
        self.calls.append((method, payload))
        if method == self.fail:
            raise SlackFailure(True)
        return {"canvas_id": "FCANVAS", "ok": True, "ts": "123"}


def canvas(registration):
    reviews, _, _, runner, *_ = registration
    approved(registration)
    asyncio.run(register_one(runner))
    return StatusCanvas(Followups(reviews, "U1"), "T1")


def test_canvas_is_shared_only_to_admin_and_unchanged_content_is_skipped(registration):
    jobs = canvas(registration)
    slack = Slack()
    assert asyncio.run(jobs.update(slack))
    shared = [payload for method, payload in slack.calls if method == "canvases.access.set"]
    assert shared[0]["user_ids"] == ["U1"]
    assert "channel_ids" not in shared[0]
    posted = [payload for method, payload in slack.calls if method == "chat.postMessage"]
    assert posted[0]["channel"] == "U1"
    assert not asyncio.run(jobs.update(slack))
    assert len([method for method, _ in slack.calls if method == "canvases.create"]) == 1


def test_unknown_create_response_never_blindly_creates_again(registration):
    jobs = canvas(registration)
    slack = Slack("canvases.create")
    assert not asyncio.run(jobs.update(slack))
    assert not asyncio.run(jobs.update(slack))
    assert len(slack.calls) == 1
    with jobs.store.connect() as db:
        assert db.execute("SELECT state FROM status_canvas").fetchone()[0] == "MANUAL_REQUIRED"


def test_edit_failure_preserves_existing_canvas_and_registration(registration):
    jobs = canvas(registration)
    slack = Slack("canvases.edit")
    assert not asyncio.run(jobs.update(slack))
    with jobs.store.connect() as db:
        assert db.execute("SELECT canvas_id FROM status_canvas").fetchone()[0] == "FCANVAS"
        assert db.execute("SELECT status FROM registration_batches").fetchone()[0] == "SUCCEEDED"
