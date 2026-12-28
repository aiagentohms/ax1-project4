"""새 승인만 외부 반영하고 부분 실패를 역순 복구하는 경계를 검사합니다."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from members.myeongseok.src.calendar_api import CalendarAPI
from members.myeongseok.src.extraction_worker import extract_one
from members.myeongseok.src.notion_api import NotionAPI
from members.myeongseok.src.registration_worker import (
    RegistrationRunner,
    notify_registration,
    register_one,
)
from members.myeongseok.src.review_store import Reviews
from members.myeongseok.src.review_ui import final_modal
from members.myeongseok.src.review_worker import review_one
from members.myeongseok.src.service_config import ServiceFailure, ServiceSettings
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_human_review import queue, save
from members.myeongseok.tests.test_live_extraction import live

SOURCE = "11111111-1111-4111-8111-111111111111"
PAGE = "22222222-2222-4222-8222-222222222222"
TARGET = {"notion_source": SOURCE, "calendar_id": "dispatch@test.calendar.google.com"}


class Service:
    def __init__(self, name, trace):
        self.name, self.trace, self.data = name, trace, {}
        self.failure = None
        self.lose_response = False
        self.undo_fails = False
        self.creations = 0

    def check(self):
        pass

    def ensure(self, item, may_create):
        if item["key"] in self.data:
            return self.data[item["key"]]
        if self.name == "notion" and not may_create:
            raise ServiceFailure(True, True)
        if self.failure:
            raise self.failure
        self.creations += 1
        remote = self.name + str(self.creations)
        self.data[item["key"]] = remote
        self.trace.append(("create", self.name, remote))
        if self.lose_response:
            raise ServiceFailure(True, True)
        return remote

    def remove(self, remote, key):
        self.trace.append(("undo", self.name, remote))
        if self.undo_fails:
            raise ServiceFailure(True)
        self.data.pop(key, None)


@pytest.fixture
def registration(live):
    jobs, intake, slack, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    reviews = Reviews(jobs, TARGET)
    trace = []
    notion, calendar = Service("notion", trace), Service("calendar", trace)
    runner = RegistrationRunner(reviews.registrations, TARGET, notion, calendar)
    return reviews, intake, slack, runner, notion, calendar, trace


def approved(registration, due="2026-12-24"):
    reviews, intake, *_ = registration
    save(reviews, intake, due=due)
    queue(reviews, intake)
    asyncio.run(review_one(reviews))
    return reviews.snapshot(intake, "U1")["approval"]


def due_now(jobs):
    with jobs.store.connect() as db:
        db.execute("UPDATE registration_batches SET due=0,lease=0,notice_due=0")


def test_whole_review_rejection_resumes_graph_without_external_registration(registration):
    reviews, intake, _, runner, notion, calendar, _ = registration
    snapshot = reviews.snapshot(intake, "U1")
    nonce, _ = reviews.open_form(intake, "U1", snapshot["version"], "final", "VREJECT")
    reviews.queue_approval(nonce, "VREJECT", "U1", "reject")
    reviews.queue_approval(nonce, "VREJECT", "U1", "reject")
    assert asyncio.run(review_one(reviews))
    assert reviews.snapshot(intake, "U1")["status"] == "REJECTED"
    assert not asyncio.run(register_one(runner))
    assert notion.creations == calendar.creations == 0
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM registration_batches").fetchone()[0] == 0


def test_old_approval_is_not_retroactively_enqueued(live):
    jobs, intake, _, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    reviews = Reviews(jobs)
    save(reviews, intake)
    queue(reviews, intake)
    asyncio.run(review_one(reviews))
    assert reviews.registrations.claim() is None
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM registration_batches").fetchone()[0] == 0


def test_new_submission_cannot_execute_until_durable_approval_completes(registration):
    reviews, intake, _, runner, notion, calendar, _ = registration
    save(reviews, intake)
    queue(reviews, intake)
    assert not asyncio.run(register_one(runner))
    assert notion.creations == calendar.creations == 0


def test_all_services_succeed_once_and_terminal_state_is_saved(registration):
    reviews, intake, _, runner, notion, calendar, _ = registration
    approval = approved(registration)
    assert asyncio.run(register_one(runner))
    assert reviews.registrations.get(approval)["status"] == "SUCCEEDED"
    assert reviews.jobs.archives.intakes.get(intake)["status"] == "SUCCEEDED"
    assert reviews.snapshot(intake, "U1")["execution_status"] == "SUCCEEDED"
    assert not asyncio.run(register_one(runner))
    assert notion.creations == calendar.creations == 1


def test_undated_task_skips_calendar(registration):
    _, _, _, runner, notion, calendar, _ = registration
    approved(registration, due=None)
    asyncio.run(register_one(runner))
    assert notion.creations == 1 and calendar.creations == 0


def test_hold_and_exclude_never_become_registration_operations(registration):
    reviews, intake, _, runner, notion, calendar, _ = registration
    save(reviews, intake, disposition="HOLD", owner=None)
    queue(reviews, intake)
    asyncio.run(review_one(reviews))
    asyncio.run(register_one(runner))
    assert notion.creations == calendar.creations == 0


def test_calendar_failure_compensates_this_batches_notion_record(registration):
    reviews, _, _, runner, notion, calendar, trace = registration
    approval = approved(registration)
    calendar.failure = ServiceFailure()
    asyncio.run(register_one(runner))
    assert reviews.registrations.get(approval)["status"] == "COMPENSATING"
    asyncio.run(register_one(runner))
    assert reviews.registrations.get(approval)["status"] == "COMPENSATED"
    assert not notion.data
    assert trace == [("create", "notion", "notion1"), ("undo", "notion", "notion1")]


def test_multiple_items_compensate_in_reverse_order(registration):
    reviews, intake, _, runner, _, calendar, trace = registration
    result = json.loads(reviews.jobs.get(intake)["result"])
    result["extraction"]["action_items"] *= 2
    with reviews.store.connect() as db:
        db.execute(
            "UPDATE live_extractions SET result=? WHERE intake=?", (json.dumps(result), intake)
        )
    save(reviews, intake, 0)
    save(reviews, intake, 1)
    queue(reviews, intake)
    asyncio.run(review_one(reviews))
    original = calendar.ensure

    def fail_second(item, may_create):
        if calendar.creations == 1:
            raise ServiceFailure()
        return original(item, may_create)

    calendar.ensure = fail_second
    asyncio.run(register_one(runner))
    asyncio.run(register_one(runner))
    assert [entry[1:] for entry in trace if entry[0] == "undo"] == [
        ("notion", "notion2"),
        ("calendar", "calendar1"),
        ("notion", "notion1"),
    ]


def test_notion_response_loss_reconciles_without_duplicate_create(registration):
    reviews, _, _, runner, notion, calendar, _ = registration
    approval = approved(registration)
    notion.lose_response = True
    asyncio.run(register_one(runner))
    assert reviews.registrations.get(approval)["status"] == "RETRY"
    due_now(reviews.registrations)
    asyncio.run(register_one(runner))
    assert reviews.registrations.get(approval)["status"] == "SUCCEEDED"
    assert notion.creations == calendar.creations == 1


def test_unknown_create_never_reposts_and_stops_after_four_attempts(registration):
    reviews, _, _, runner, notion, _, _ = registration
    approval = approved(registration)
    notion.failure = ServiceFailure(True, True)
    for _ in range(4):
        asyncio.run(register_one(runner))
        due_now(reviews.registrations)
    assert reviews.registrations.get(approval)["status"] == "MANUAL_REQUIRED"
    assert not asyncio.run(register_one(runner))
    assert notion.creations == 0


def test_read_check_failure_does_not_erase_prior_uncertain_write(registration):
    reviews, _, _, runner, notion, _, _ = registration
    approval = approved(registration)
    notion.failure = ServiceFailure(True, True)
    asyncio.run(register_one(runner))
    assert reviews.registrations.operations(approval)[0]["status"] == "INFLIGHT"
    notion.check = lambda: (_ for _ in ()).throw(ServiceFailure(True, False))
    due_now(reviews.registrations)
    asyncio.run(register_one(runner))
    assert reviews.registrations.operations(approval)[0]["status"] == "INFLIGHT"


def test_compensation_failure_is_bounded_and_requires_manual_attention(registration):
    reviews, _, _, runner, notion, calendar, trace = registration
    approval = approved(registration)
    calendar.failure = ServiceFailure()
    notion.undo_fails = True
    asyncio.run(register_one(runner))
    for _ in range(4):
        asyncio.run(register_one(runner))
        due_now(reviews.registrations)
    assert reviews.registrations.get(approval)["status"] == "MANUAL_REQUIRED"
    assert len([t for t in trace if t[0] == "undo"]) == 4
    assert not asyncio.run(register_one(runner))


def test_restart_reuses_effect_ledger(registration):
    reviews, _, _, runner, notion, calendar, _ = registration
    approval = approved(registration)
    row = reviews.registrations.claim()
    operation = reviews.registrations.operations(approval)[0]
    reviews.registrations.op_state(approval, 0, "INFLIGHT")
    remote = notion.ensure(operation["item"], True)
    reviews.registrations.op_state(approval, 0, "DONE", remote)
    due_now(reviews.registrations)
    restarted = RegistrationRunner(reviews.registrations, TARGET, notion, calendar)
    asyncio.run(register_one(restarted))
    assert notion.creations == calendar.creations == 1


def test_destination_change_never_writes_to_new_destination(registration):
    reviews, _, _, runner, notion, calendar, _ = registration
    approval = approved(registration)
    runner.target = TARGET | {"calendar_id": "different"}
    asyncio.run(register_one(runner))
    assert reviews.registrations.get(approval)["status"] == "MANUAL_REQUIRED"
    assert notion.creations == calendar.creations == 0


def test_final_form_pins_destination_and_requires_reconfirmation_if_it_changes(registration):
    reviews, intake, *_ = registration
    save(reviews, intake)
    nonce, snapshot = reviews.open_form(intake, "U1", 2, "final", "VFINAL")
    assert final_modal(snapshot, nonce)["submit"]["text"] == "최종 승인·등록"
    reviews.registration_target = TARGET | {"calendar_id": "changed"}
    with pytest.raises(ValueError):
        reviews.queue_approval(nonce, "VFINAL", "U1")


def test_slack_notice_failure_never_rolls_back_success(registration):
    reviews, _, slack, runner, notion, calendar, _ = registration
    approval = approved(registration)
    asyncio.run(register_one(runner))
    slack.notice_fails = True
    for _ in range(4):
        asyncio.run(
            notify_registration(reviews.registrations, reviews.jobs.archives.intakes, slack)
        )
        due_now(reviews.registrations)
    assert not asyncio.run(
        notify_registration(reviews.registrations, reviews.jobs.archives.intakes, slack)
    )
    assert reviews.registrations.get(approval)["status"] == "SUCCEEDED"
    assert notion.creations == calendar.creations == 1
    assert notion.data and calendar.data


def test_notion_timeout_does_not_recreate_missing_record(monkeypatch):
    original = httpx.Client
    posts = []

    def handler(request):
        assert request.headers["notion-version"] == "2025-09-03"
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [], "has_more": False})
        posts.append(request)
        raise httpx.ReadTimeout("private data", request=request)

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original(**kw, transport=httpx.MockTransport(handler))
    )
    api = NotionAPI("fake-secret", SOURCE)
    item = {
        "key": "a" * 64,
        "text": "가상 업무",
        "kind_label": "할 일",
        "owner": "U1",
        "owner_name": "명석",
        "due": None,
        "evidence": "가상 근거",
        "intake": "meeting",
    }
    with pytest.raises(ServiceFailure):
        api.ensure(item, True)
    with pytest.raises(ServiceFailure):
        api.ensure(item, False)
    assert len(posts) == 1


def test_calendar_uses_fixed_event_id_and_exclusive_all_day_end(monkeypatch):
    original = httpx.Client
    saved = {}
    posts = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=saved) if saved else httpx.Response(404)
        assert request.url.params["sendUpdates"] == "none"
        body = json.loads(request.content)
        posts.append(body)
        saved.update(body)
        return httpx.Response(200, json=body)

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original(**kw, transport=httpx.MockTransport(handler))
    )
    api = CalendarAPI("id", "secret", "refresh", TARGET["calendar_id"])
    api.credentials = SimpleNamespace(valid=True, token="fake-access")
    item = {
        "key": "a" * 64,
        "text": "가상 업무",
        "owner_name": "명석",
        "due": "2026-12-31",
        "evidence": "가상 근거",
    }
    api.ensure(item, True)
    api.ensure(item, False)
    assert len(posts) == 1
    assert posts[0]["start"] == {"date": "2026-12-31"}
    assert posts[0]["end"] == {"date": "2027-01-01"}
    assert "attendees" not in posts[0]


def test_service_settings_do_not_fall_back_to_process_environment(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("REGISTRATION_ENABLED=false\n", encoding="utf-8")
    monkeypatch.setenv("NOTION_TOKEN", "must-not-be-read")
    with pytest.raises(ValueError, match="NOTION_TOKEN"):
        ServiceSettings.load(path)
