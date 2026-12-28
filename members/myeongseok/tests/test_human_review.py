"""권한·수정·보류·중복 승인과 영속 승인 재개를 검사합니다."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from members.myeongseok.src.extraction_ui import result_modal
from members.myeongseok.src.extraction_worker import extract_one
from members.myeongseok.src.review_store import ItemEdit, Reviews
from members.myeongseok.src.review_ui import final_modal, item_modal
from members.myeongseok.src.review_worker import apply_approval, notify_review, review_one
from members.myeongseok.src.slack_server import create_app
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_live_extraction import live


@pytest.fixture
def review(live):
    jobs, intake, slack, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    return Reviews(jobs), intake, slack


def save(reviews, intake, position=0, **changes):
    snapshot = reviews.snapshot(intake, "U1")
    nonce, _ = reviews.open_form(intake, "U1", snapshot["version"], "item", "V1", position)
    item = snapshot["items"][position]["edited"]
    edit = ItemEdit(
        **(
            {
                "text": item["text"],
                "owner": item["owner"],
                "due": item["due"],
                "reason": item["reason"],
                "disposition": "REGISTER",
            }
            | changes
        )
    )
    reviews.save_item(nonce, "V1", "U1", edit)
    return nonce, edit


def queue(reviews, intake):
    snapshot = reviews.snapshot(intake, "U1")
    nonce, _ = reviews.open_form(intake, "U1", snapshot["version"], "final", "VFINAL")
    reviews.queue_approval(nonce, "VFINAL", "U1")
    return nonce


def test_default_registration_needs_no_individual_save_and_no_automatic_approval(review):
    reviews, intake, _ = review
    snapshot = reviews.snapshot(intake, "U1")
    assert all(item["disposition"] == "REGISTER" for item in snapshot["items"])
    modal = result_modal(reviews.jobs.get(intake), 0, snapshot)
    assert any(
        element.get("action_id") == "review_final"
        for block in modal["blocks"]
        for element in block.get("elements", [])
    )
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
    queue(reviews, intake)
    assert reviews.snapshot(intake, "U1")["status"] == "APPROVAL_QUEUED"


def test_legacy_pending_defaults_migrate_once_and_preserve_explicit_hold(review):
    reviews, intake, _ = review
    reviews.snapshot(intake, "U1")
    with reviews.store.connect() as db:
        db.execute("UPDATE human_review_items SET disposition='PENDING' WHERE intake=?", (intake,))
    migrated = reviews.snapshot(intake, "U1")
    assert migrated["version"] == 2
    assert all(item["disposition"] == "REGISTER" for item in migrated["items"])
    assert reviews.snapshot(intake, "U1")["version"] == 2
    save(reviews, intake, disposition="HOLD")
    assert Reviews(reviews.jobs).snapshot(intake, "U1")["items"][0]["disposition"] == "HOLD"


def test_edits_preserve_ai_original_and_do_not_approve(review):
    reviews, intake, _ = review
    original = reviews.jobs.get(intake)["result"]
    save(reviews, intake, text="사람이 보완한 업무", owner="U1", due=None)
    snapshot = reviews.snapshot(intake, "U1")
    assert snapshot["items"][0]["edited"]["text"] == "사람이 보완한 업무"
    assert snapshot["items"][0]["original"]["task"] == "테스트 자료 정리"
    assert snapshot["items"][0]["edited"]["owner"] == "U1"
    assert snapshot["items"][0]["edited"]["due"] is None
    assert reviews.jobs.get(intake)["result"] == original
    assert snapshot["status"] == "REVIEWING"
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


@pytest.mark.parametrize("actor", ["U2", "UOUTSIDER"])
def test_only_designated_approver_can_edit_even_if_other_person_has_approval_role(review, actor):
    reviews, intake, _ = review
    if actor == "U2":
        reviews.store.allow_approver("dispatch", "U1", actor)
    with pytest.raises(PermissionError):
        reviews.open_form(intake, actor, 1, "item", "V", 0)


def test_admin_cannot_override_different_designated_approver(review):
    reviews, intake, _ = review
    reviews.store.allow_approver("dispatch", "U1", "U2")
    with reviews.store.connect() as db:
        data = json.loads(
            db.execute("SELECT details FROM slack_intakes WHERE id=?", (intake,)).fetchone()[0]
        )
        data["approver"] = "U2"
        db.execute("UPDATE slack_intakes SET details=? WHERE id=?", (json.dumps(data), intake))
    with pytest.raises(PermissionError):
        reviews.open_form(intake, "U1", 1, "item", "V", 0)
    assert reviews.open_form(intake, "U2", 1, "item", "V", 0)


@pytest.mark.parametrize("changes", [{"owner": None}, {"owner": "UUNKNOWN"}, {"due": "2026-12-22"}])
def test_invalid_registration_assignment_or_date_is_rejected(review, changes):
    reviews, intake, _ = review
    with pytest.raises(ValueError):
        save(reviews, intake, **changes)
    assert reviews.snapshot(intake, "U1")["items"][0]["disposition"] == "REGISTER"


@pytest.mark.parametrize("disposition", ["HOLD", "EXCLUDE"])
def test_unknown_owner_can_be_held_or_excluded_but_never_registered(review, disposition):
    reviews, intake, _ = review
    save(reviews, intake, disposition=disposition, owner=None)
    queue(reviews, intake)
    row = reviews.snapshot(intake, "U1")
    payload = reviews.store.approval(row["approval"])["payload"]
    assert payload["registration_items"] == []
    assert payload["items"][0]["disposition"] == disposition


def test_old_edit_form_cannot_overwrite_new_version_and_duplicate_submit_is_idempotent(review):
    reviews, intake, _ = review
    first, _ = reviews.open_form(intake, "U1", 1, "item", "VFIRST", 0)
    second, _ = reviews.open_form(intake, "U1", 1, "item", "VSECOND", 0)
    edit = ItemEdit(text="새 업무", owner="U1", disposition="REGISTER")
    reviews.save_item(first, "VFIRST", "U1", edit)
    reviews.save_item(first, "VFIRST", "U1", edit)
    assert reviews.snapshot(intake, "U1")["version"] == 2
    with pytest.raises(ValueError):
        reviews.save_item(second, "VSECOND", "U1", edit)


@pytest.mark.parametrize(
    "field,value", [("actor", "U2"), ("view", "VFORGED"), ("nonce", "not-issued")]
)
def test_submit_is_bound_to_actual_view_actor_and_server_nonce(review, field, value):
    reviews, intake, _ = review
    nonce, _ = reviews.open_form(intake, "U1", 1, "item", "V", 0)
    args = {"nonce": nonce, "view": "V", "actor": "U1"} | {field: value}
    with pytest.raises(PermissionError):
        reviews.save_item(
            args["nonce"], args["view"], args["actor"], ItemEdit(text="검토", disposition="HOLD")
        )


def test_default_selection_allows_final_review_but_stale_confirmation_is_rejected(review):
    reviews, intake, _ = review
    assert reviews.open_form(intake, "U1", 1, "final", "V")
    save(reviews, intake)
    nonce, _ = reviews.open_form(intake, "U1", 2, "final", "VFINAL")
    save(reviews, intake, disposition="EXCLUDE")
    with pytest.raises(ValueError):
        reviews.queue_approval(nonce, "VFINAL", "U1")
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


def test_final_submit_is_durable_idempotent_and_approval_graph_resumes_after_restart(review):
    reviews, intake, slack = review
    save(reviews, intake)
    nonce = queue(reviews, intake)
    reviews.queue_approval(nonce, "VFINAL", "U1")
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 1
    reopened = Reviews(reviews.jobs)
    assert asyncio.run(review_one(reopened))
    snapshot = reopened.snapshot(intake, "U1")
    assert snapshot["status"] == "APPROVED"
    assert reopened.store.approval(snapshot["approval"])["status"] == "APPROVED"
    assert reopened.jobs.get(intake)["status"] == "APPROVED"
    assert reopened.jobs.archives.intakes.get(intake)["status"] == "APPROVED"
    assert not asyncio.run(review_one(reopened))
    assert asyncio.run(notify_review(reopened, slack))
    with reopened.store.connect() as db:
        assert (
            db.execute("SELECT count(*) FROM notifications WHERE status!='CANCELLED'").fetchone()[0]
            == 0
        )
    assert not asyncio.run(notify_review(reopened, slack))


def test_graph_completion_before_review_db_update_is_reconciled(review):
    reviews, intake, _ = review
    save(reviews, intake)
    queue(reviews, intake)
    row = reviews.claim()
    reviews.store.decide(row["approval"], "U1", 1, "approve")
    apply_approval(reviews, row)
    assert reviews.snapshot(intake, "U1")["status"] == "APPROVED"


def test_removed_permission_blocks_final_submission(review):
    reviews, intake, _ = review
    save(reviews, intake)
    nonce, _ = reviews.open_form(intake, "U1", 2, "final", "VFINAL")
    with reviews.store.connect() as db:
        db.execute("DELETE FROM approvers WHERE user_id='U1'")
    with pytest.raises(PermissionError):
        reviews.queue_approval(nonce, "VFINAL", "U1")


def test_register_hold_exclude_are_distinct_in_immutable_approval_payload(review):
    reviews, intake, _ = review
    result = json.loads(reviews.jobs.get(intake)["result"])
    evidence = result["extraction"]["action_items"][0]["evidence"]
    result["extraction"]["decisions"] = [{"text": "가상 결정", "evidence": evidence}]
    result["extraction"]["open_items"] = [{"text": "가상 미결", "evidence": evidence}]
    with reviews.store.connect() as db:
        db.execute(
            "UPDATE live_extractions SET result=? WHERE intake=?", (json.dumps(result), intake)
        )
    save(reviews, intake, 0, disposition="HOLD", owner=None)
    save(reviews, intake, 1, disposition="REGISTER", text="사람이 확인한 결정")
    save(reviews, intake, 2, disposition="EXCLUDE")
    queue(reviews, intake)
    snapshot = reviews.snapshot(intake, "U1")
    payload = reviews.store.approval(snapshot["approval"])["payload"]
    assert [item["disposition"] for item in payload["items"]] == ["HOLD", "REGISTER", "EXCLUDE"]
    assert [item["kind"] for item in payload["registration_items"]] == ["decisions"]
    with pytest.raises(ValueError):
        reviews.open_form(intake, "U1", snapshot["version"], "item", "VNEW", 0)


def test_approval_worker_has_bounded_retries_and_no_second_approval(review, monkeypatch):
    import members.myeongseok.src.review_worker as worker

    reviews, intake, _ = review
    save(reviews, intake)
    queue(reviews, intake)
    monkeypatch.setattr(
        worker, "apply_approval", lambda *args: (_ for _ in ()).throw(OSError("private details"))
    )
    for _ in range(4):
        assert asyncio.run(review_one(reviews))
        with reviews.store.connect() as db:
            db.execute("UPDATE human_reviews SET due=0,lease=0")
    assert not asyncio.run(review_one(reviews))
    snapshot = reviews.snapshot(intake, "U1")
    assert snapshot["status"] == "APPROVAL_FAILED"
    assert snapshot["last_error"] == "OSError"
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 1


def test_notice_failure_keeps_approval_and_retries_notice_only(review):
    reviews, intake, slack = review
    save(reviews, intake)
    queue(reviews, intake)
    asyncio.run(review_one(reviews))
    slack.notice_fails = True
    for _ in range(4):
        assert asyncio.run(notify_review(reviews, slack))
        with reviews.store.connect() as db:
            db.execute("UPDATE human_reviews SET notice_due=0")
    assert not asyncio.run(notify_review(reviews, slack))
    assert reviews.snapshot(intake, "U1")["status"] == "APPROVED"
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 1


def test_review_screen_shows_default_choices_and_final_confirmation(review):
    reviews, intake, _ = review
    snapshot = reviews.snapshot(intake, "U1")
    modal = result_modal(reviews.jobs.get(intake), review=snapshot)
    actions = [
        e["action_id"] for b in modal["blocks"] if b["type"] == "actions" for e in b["elements"]
    ]
    assert "review_edit" in actions and "review_final" in actions
    save(reviews, intake)
    snapshot = reviews.snapshot(intake, "U1")
    modal = result_modal(reviews.jobs.get(intake), review=snapshot)
    assert any(
        e["action_id"] == "review_final"
        for b in modal["blocks"]
        if b["type"] == "actions"
        for e in b["elements"]
    )
    assert item_modal(snapshot, 0, "nonce")["submit"]["text"] == "임시 저장"
    assert final_modal(snapshot, "nonce")["submit"]["text"] == "최종 승인"
    readonly = reviews.snapshot(intake, "U2")
    modal = result_modal(reviews.jobs.get(intake), review=readonly)
    assert not any(
        e["action_id"].startswith("review_")
        for b in modal["blocks"]
        if b["type"] == "actions"
        for e in b["elements"]
    )


def post(client, payload):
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


def test_signed_item_submission_and_final_confirmation_route(review):
    reviews, intake, slack = review
    client = TestClient(
        create_app(
            reviews.jobs.archives.intakes.settings, slack, reviews.store, worker_enabled=False
        )
    )
    nonce, _ = reviews.open_form(intake, "U1", 1, "item", "V", 0)
    payload = {
        "type": "view_submission",
        "team": {"id": "T1"},
        "user": {"id": "U1"},
        "view": {
            "id": "V",
            "callback_id": "review_item",
            "private_metadata": nonce,
            "state": {
                "values": {
                    "text": {"value": {"value": "보류할 테스트 업무"}},
                    "disposition": {"value": {"selected_option": {"value": "HOLD"}}},
                }
            },
        },
    }
    response = post(client, payload)
    assert response.status_code == 200
    assert response.json()["response_action"] == "update"
    assert reviews.snapshot(intake, "U1")["items"][0]["disposition"] == "HOLD"
    nonce, _ = reviews.open_form(intake, "U1", 2, "final", "VFINAL")
    payload["view"] = {
        "id": "VFINAL",
        "callback_id": "review_final",
        "private_metadata": nonce,
        "state": {"values": {"confirm": {"value": {"selected_option": {"value": "approve"}}}}},
    }
    response = post(client, payload)
    assert response.status_code == 200 and response.json()["response_action"] == "update"
    assert reviews.snapshot(intake, "U1")["status"] == "APPROVAL_QUEUED"


@pytest.mark.parametrize("actor,status", [("U1", 200), ("U2", 403)])
def test_signed_edit_button_updates_modal_with_bound_nonce(review, actor, status):
    reviews, intake, slack = review
    calls = []
    original = slack.call

    async def record(method, **kwargs):
        calls.append((method, kwargs))
        return await original(method, **kwargs)

    slack.call = record
    client = TestClient(
        create_app(
            reviews.jobs.archives.intakes.settings, slack, reviews.store, worker_enabled=False
        )
    )
    payload = {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": actor},
        "view": {"id": "V", "hash": "h1", "callback_id": "extraction_result"},
        "actions": [
            {
                "action_id": "review_edit",
                "value": json.dumps({"id": intake, "version": 1, "position": 0}),
            }
        ],
    }
    response = post(client, payload)
    assert response.status_code == status
    if status == 200:
        assert calls[-1][0] == "views.update"
        assert calls[-1][1]["hash"] == "h1"
        nonce = calls[-1][1]["view"]["private_metadata"]
        with reviews.store.connect() as db:
            assert (
                db.execute(
                    "SELECT view_id FROM human_review_views WHERE nonce=?", (nonce,)
                ).fetchone()[0]
                == "V"
            )
    else:
        assert not calls
