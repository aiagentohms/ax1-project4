"""최종 확인의 뒤로가기가 승인 없이 저장된 검토 목록을 여는지 확인한다."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from members.myeongseok.src.review_ui import final_modal
from members.myeongseok.src.slack_api import SlackFailure
from members.myeongseok.src.slack_server import create_app
from members.myeongseok.tests.test_drive_archive import archive  # noqa: F401
from members.myeongseok.tests.test_human_review import post, review, save  # noqa: F401
from members.myeongseok.tests.test_live_extraction import live  # noqa: F401


def open_final(reviews, intake):
    snapshot = reviews.snapshot(intake, "U1")
    return reviews.open_form(intake, "U1", snapshot["version"], "final", "VFINAL")[0]


def test_back_preserves_edits_and_invalidates_old_final_submission(review):
    reviews, intake, _ = review
    save(reviews, intake, text="저장한 수정 내용", disposition="HOLD")
    before = reviews.snapshot(intake, "U1")
    nonce = open_final(reviews, intake)
    assert reviews.return_to_review(nonce, "VFINAL", "U1") == intake
    assert reviews.return_to_review(nonce, "VFINAL", "U1") == intake
    after = reviews.snapshot(intake, "U1")
    assert before["items"] == after["items"]
    assert after["status"] == "REVIEWING" and before["version"] == after["version"]
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM registration_batches").fetchone()[0] == 0
    with pytest.raises(PermissionError):
        reviews.queue_approval(nonce, "VFINAL", "U1")
    new_nonce = open_final(reviews, intake)
    reviews.queue_approval(new_nonce, "VFINAL", "U1")
    assert reviews.snapshot(intake, "U1")["status"] == "APPROVAL_QUEUED"


@pytest.mark.parametrize("actor,view_id", [("U2", "VFINAL"), ("U1", "FORGED")])
def test_back_rejects_other_actor_or_view(review, actor, view_id):
    reviews, intake, _ = review
    nonce = open_final(reviews, intake)
    with pytest.raises(PermissionError):
        reviews.return_to_review(nonce, view_id, actor)
    assert reviews.snapshot(intake, "U1")["status"] == "REVIEWING"


def test_back_opens_latest_saved_edits_from_another_form(review):
    reviews, intake, _ = review
    nonce = open_final(reviews, intake)
    save(reviews, intake, text="다른 화면에서 저장한 내용")
    assert reviews.return_to_review(nonce, "VFINAL", "U1") == intake
    assert (
        reviews.snapshot(intake, "U1")["items"][0]["edited"]["text"] == "다른 화면에서 저장한 내용"
    )


def test_back_cannot_cancel_already_queued_approval(review):
    reviews, intake, _ = review
    nonce = open_final(reviews, intake)
    reviews.queue_approval(nonce, "VFINAL", "U1")
    with pytest.raises(ValueError):
        reviews.return_to_review(nonce, "VFINAL", "U1")
    assert reviews.snapshot(intake, "U1")["status"] == "APPROVAL_QUEUED"


def test_back_rejects_item_edit_nonce(review):
    reviews, intake, _ = review
    snapshot = reviews.snapshot(intake, "U1")
    nonce, _ = reviews.open_form(intake, "U1", snapshot["version"], "item", "VFINAL", 0)
    with pytest.raises(PermissionError):
        reviews.return_to_review(nonce, "VFINAL", "U1")


def test_signed_back_route_works_without_confirmation_and_retries_failed_view_update(review):
    reviews, intake, _ = review
    calls = []
    failures = [True, False]

    async def call(method, **kwargs):
        calls.append((method, kwargs))
        if failures.pop(0):
            raise SlackFailure(True)
        return {"ok": True}

    client = TestClient(
        create_app(
            reviews.jobs.archives.intakes.settings,
            SimpleNamespace(call=call),
            reviews.store,
            worker_enabled=False,
        )
    )
    nonce = open_final(reviews, intake)
    view = final_modal(reviews.snapshot(intake, "U1"), nonce)
    button = next(e for b in view["blocks"] if b["type"] == "actions" for e in b["elements"])
    assert button["action_id"] == "review_back"
    payload = {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": "U1"},
        "view": {
            "id": "VFINAL",
            "hash": "h1",
            "callback_id": "review_final",
            "private_metadata": nonce,
            "state": {"values": {"confirm": {"value": {"selected_option": None}}}},
        },
        "actions": [button],
    }
    assert post(client, payload).status_code == 503
    assert post(client, payload).status_code == 200
    assert calls[-1][0] == "views.update"
    assert calls[-1][1]["view_id"] == "VFINAL" and calls[-1][1]["hash"] == "h1"
    assert calls[-1][1]["view"]["callback_id"] == "extraction_result"
    assert reviews.snapshot(intake, "U1")["status"] == "REVIEWING"
    with reviews.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
