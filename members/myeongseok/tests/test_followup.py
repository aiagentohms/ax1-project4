"""후속 확인·이의·변경의 권한, 버전, 영속 처리와 보상을 검증합니다."""

import asyncio
import copy
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from members.myeongseok.src.followup_store import Followups
from members.myeongseok.src.followup_ui import board, form
from members.myeongseok.src.followup_worker import FollowupRunner, followup_one
from members.myeongseok.src.registration_worker import register_one
from members.myeongseok.src.service_config import ServiceFailure
from members.myeongseok.src.slack_server import create_app
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_live_extraction import live
from members.myeongseok.tests.test_registration import TARGET, approved, registration


class Service:
    def __init__(self):
        self.trace = []
        self.failure = None

    def apply_task(self, task, previous):
        if self.failure:
            raise self.failure
        self.trace.append(copy.deepcopy(task))

    def remove(self, identity, key):
        self.trace.append((identity, key))


@pytest.fixture
def follow(registration):
    reviews, _, _, registration_runner, *_ = registration
    approval = approved(registration)
    asyncio.run(register_one(registration_runner))
    jobs = Followups(reviews, "U1")
    tasks = jobs.tasks(approval, None, "U1")
    notion, calendar = Service(), Service()
    return jobs, tasks[0]["id"], FollowupRunner(jobs, TARGET, notion, calendar), notion, calendar


def submit(follow, choice, **kwargs):
    jobs, identity, *_ = follow
    task = jobs.get(identity)
    nonce, _ = jobs.open_form(identity, "U1", task["version"])
    jobs.bind(nonce, "V", "U1")
    jobs.submit(nonce, "V", "U1", choice, **kwargs)
    return nonce


def test_acknowledgement_updates_only_after_external_success(follow):
    jobs, identity, runner, *_ = follow
    original = jobs.get(identity)["item"]
    submit(follow, "ack")
    assert jobs.get(identity)["state"] == "REGISTERED"
    assert jobs.get(identity)["busy"]
    assert asyncio.run(followup_one(runner))
    assert jobs.get(identity)["state"] == "ACKNOWLEDGED"
    assert jobs.get(identity)["item"] == original
    assert not asyncio.run(followup_one(runner))


def test_objection_keeps_owner_due_and_requires_approver_resolution(follow):
    jobs, identity, runner, *_ = follow
    original = jobs.get(identity)["item"]
    submit(follow, "object", reason="다른 일정과 겹침", text="바꾸려는 값", owner="U2", due=None)
    asyncio.run(followup_one(runner))
    assert jobs.get(identity)["state"] == "UNDER_REVIEW"
    assert jobs.get(identity)["item"] == original
    with pytest.raises(ValueError):
        submit(follow, "ack")
    submit(follow, "keep")
    asyncio.run(followup_one(runner))
    assert jobs.get(identity)["state"] == "REGISTERED"


def test_reassignment_requires_reason_and_valid_owner_and_due(follow):
    jobs, identity, runner, *_ = follow
    for kwargs in (
        {"reason": "", "owner": "U1", "text": "내용"},
        {"reason": "사유", "owner": "UOUTSIDER", "text": "내용"},
        {"reason": "사유", "owner": "U1", "text": "내용", "due": "2026-12-01"},
    ):
        with pytest.raises(ValueError):
            submit(follow, "change", **kwargs)
    submit(follow, "change", reason="업무 조정", owner="U2", text="수정한 업무", due="2026-12-28")
    asyncio.run(followup_one(runner))
    task = jobs.get(identity)
    assert task["item"]["owner"] == "U2"
    assert task["item"]["due"] == "2026-12-28"


def test_other_actor_and_forged_view_are_blocked(follow):
    jobs, identity, *_ = follow
    with pytest.raises(PermissionError):
        jobs.open_form(identity, "U2", 1)
    nonce, _ = jobs.open_form(identity, "U1", 1)
    jobs.bind(nonce, "V", "U1")
    with pytest.raises(PermissionError):
        jobs.submit(nonce, "OTHER", "U1", "ack")
    with pytest.raises(PermissionError):
        jobs.tasks(jobs.get(identity)["approval"], None, "U2")


def test_old_form_cannot_overwrite_new_submission_and_duplicates_are_idempotent(follow):
    jobs, identity, runner, *_ = follow
    old, _ = jobs.open_form(identity, "U1", 1)
    jobs.bind(old, "OLD", "U1")
    nonce = submit(follow, "ack")
    jobs.submit(nonce, "V", "U1", "ack")
    with pytest.raises(ValueError):
        jobs.submit(old, "OLD", "U1", "object", reason="사유")
    asyncio.run(followup_one(runner))
    assert jobs.get(identity)["state"] == "ACKNOWLEDGED"


def test_removed_approver_cannot_change_task(follow):
    jobs, identity, *_ = follow
    with jobs.store.connect() as db:
        db.execute("DELETE FROM approvers")
    with pytest.raises(PermissionError):
        submit(follow, "cancel", reason="취소")


def test_known_calendar_failure_restores_notion_and_local_state(follow):
    jobs, identity, runner, notion, calendar = follow
    submit(follow, "object", reason="일정 충돌")
    # 첫 Calendar 반영만 확정 실패하고 보상은 성공하도록 합니다.
    previous = calendar.apply_task
    calls = []

    def fail_once(task, old):
        calls.append(1)
        if len(calls) == 1:
            raise ServiceFailure()
        previous(task, old)

    calendar.apply_task = fail_once
    asyncio.run(followup_one(runner))
    assert [entry["state"] for entry in notion.trace] == ["UNDER_REVIEW", "REGISTERED"]
    assert jobs.get(identity)["state"] == "REGISTERED"
    assert not jobs.get(identity)["busy"]
    with jobs.store.connect() as db:
        assert db.execute("SELECT status FROM task_changes").fetchone()[0] == "COMPENSATED"


def test_uncertain_remote_result_is_bounded_and_keeps_task_locked(follow):
    jobs, identity, runner, _, calendar = follow
    submit(follow, "object", reason="확인")
    calendar.failure = ServiceFailure(True, True)
    for _ in range(4):
        with jobs.store.connect() as db:
            db.execute("UPDATE task_changes SET due=0,lease=0")
        assert asyncio.run(followup_one(runner))
    assert not asyncio.run(followup_one(runner))
    with jobs.store.connect() as db:
        assert db.execute("SELECT status FROM task_changes").fetchone()[0] == "MANUAL_REQUIRED"
    assert jobs.get(identity)["busy"]


def test_restart_resumes_queued_change_and_cancel_is_terminal(follow):
    jobs, identity, runner, *_ = follow
    submit(follow, "cancel", reason="프로젝트 취소")
    runner.jobs = Followups(jobs.reviews, "U1")
    asyncio.run(followup_one(runner))
    assert jobs.get(identity)["state"] == "CANCELLED"
    with pytest.raises(ValueError):
        submit(follow, "ack")


def test_test_ui_explicitly_discloses_real_updates_and_actor_roles(follow):
    jobs, identity, *_ = follow
    task = jobs.get(identity)
    modal = board(jobs, task["approval"], "U1")
    assert any(
        element["action_id"] == "task_edit"
        for block in modal["blocks"]
        for element in block.get("elements", [])
    )
    nonce, task = jobs.open_form(identity, "U1", 1)
    modal = form(jobs, task, nonce, "U1")
    assert "실제 테스트 DB" in modal["blocks"][0]["text"]["text"]
    assert modal["submit"]["text"] == "확인·처리 승인"


def signed(client, payload):
    body = urlencode({"payload": json.dumps(payload)}).encode()
    timestamp = str(int(time.time()))
    signature = (
        "v0="
        + hmac.new(b"test", b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    )
    return client.post(
        "/slack/interactions",
        content=body,
        headers={"x-slack-request-timestamp": timestamp, "x-slack-signature": signature},
    )


def test_signed_dm_board_opens_for_admin_only(follow):
    jobs, identity, runner, *_ = follow

    class API:
        async def call(self, method, **kwargs):
            assert method == "views.open"
            assert kwargs["view"]["callback_id"] == "task_board"
            return {"view": {"id": "V"}}

    app = create_app(
        jobs.reviews.jobs.archives.intakes.settings,
        API(),
        jobs.store,
        worker_enabled=False,
        followup_service=runner,
    )
    payload = {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": "U1"},
        "channel": {"id": "DPRIVATE"},
        "trigger_id": "trigger",
        "actions": [
            {
                "action_id": "task_board",
                "value": json.dumps({"approval": jobs.get(identity)["approval"]}),
            }
        ],
    }
    client = TestClient(app)
    assert signed(client, payload).status_code == 200
    payload["user"]["id"] = "U2"
    assert signed(client, payload).status_code == 403
    payload["user"]["id"] = "U1"
    payload["channel"]["id"] = "CPUBLIC"
    assert signed(client, payload).status_code == 403


def test_signed_objection_form_is_bound_and_durable(follow):
    jobs, identity, runner, *_ = follow
    nonce, _ = jobs.open_form(identity, "U1", 1)
    jobs.bind(nonce, "V", "U1")
    app = create_app(
        jobs.reviews.jobs.archives.intakes.settings,
        None,
        jobs.store,
        worker_enabled=False,
        followup_service=runner,
    )
    payload = {
        "type": "view_submission",
        "team": {"id": "T1"},
        "user": {"id": "U1"},
        "view": {
            "id": "V",
            "callback_id": "task_submit",
            "private_metadata": nonce,
            "state": {
                "values": {
                    "choice": {"value": {"selected_option": {"value": "object"}}},
                    "reason": {"value": {"value": "일정 충돌"}},
                }
            },
        },
    }
    response = signed(TestClient(app), payload)
    assert response.status_code == 200
    assert response.json()["response_action"] == "update"
    assert jobs.get(identity)["busy"]
    assert asyncio.run(followup_one(runner))
    assert jobs.get(identity)["state"] == "UNDER_REVIEW"


def test_notion_objection_patch_preserves_owner_and_due(follow):
    from members.myeongseok.src.notion_api import NotionAPI, rich

    jobs, identity, _, *_ = follow
    old = jobs.get(identity)
    old["notion_id"] = "22222222-2222-4222-8222-222222222222"
    new = copy.deepcopy(old) | {"state": "UNDER_REVIEW"}
    api = NotionAPI("test", TARGET["notion_source"])
    captured = []
    item = old["item"]

    def request(method, path, **kwargs):
        if method == "GET":
            return {
                "parent": {"data_source_id": TARGET["notion_source"]},
                "properties": {
                    "항목 ID": {"rich_text": rich(identity)},
                    "항목명": {"title": rich(item["text"])},
                    "Slack ID": {"rich_text": rich(item["owner"])},
                    "기한": {"date": {"start": item["due"]}},
                    "상태": {"select": {"name": "등록됨"}},
                },
            }
        captured.append(kwargs["json"])
        return {}

    api.request = request
    api.apply_task(new, old)
    props = captured[0]["properties"]
    assert props["상태"]["select"]["name"] == "검토 중"
    assert props["Slack ID"]["rich_text"] == rich(item["owner"])
    assert props["기한"]["date"]["start"] == item["due"]


def test_calendar_change_uses_etag_and_never_invites_people(follow):
    from members.myeongseok.src.calendar_api import CalendarAPI

    jobs, identity, *_ = follow
    old = jobs.get(identity)
    new = copy.deepcopy(old)
    new["item"]["due"] = "2026-12-28"
    api = CalendarAPI("id", "secret", "refresh", TARGET["calendar_id"])
    captured = []

    def request(method, path, **kwargs):
        if method == "GET":
            item = old["item"]
            return {
                "extendedProperties": {"private": {"dispatch_item": old["calendar_id"]}},
                "summary": f"[{item['owner_name']}] {item['text']}",
                "status": "confirmed",
                "start": {"date": item["due"]},
                "etag": "original-etag",
            }
        captured.append(kwargs)
        return {}

    api.request = request
    api.apply_task(new, old)
    assert captured[0]["headers"] == {"If-Match": "original-etag"}
    assert captured[0]["json"]["start"]["date"] == "2026-12-28"
    assert "attendees" not in captured[0]["json"]
    assert captured[0]["params"]["sendUpdates"] == "none"
