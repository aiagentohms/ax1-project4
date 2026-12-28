"""실제 LLM 없이 운영 입력·비용·재시작·결과 열람 경계를 검사합니다."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from members.myeongseok.src.drive_api import DriveFailure
from members.myeongseok.src.drive_worker import archive_one
from members.myeongseok.src.extraction_store import ExtractionStore
from members.myeongseok.src.extraction_ui import result_modal
from members.myeongseok.src.extraction_worker import extract_one, notify_extraction
from members.myeongseok.src.live_extraction import LiveExtraction, live_openai_extractor
from members.myeongseok.src.slack_intake import MeetingDetails
from members.myeongseok.src.slack_server import create_app
from members.myeongseok.src.workflow import Reply
from members.myeongseok.tests.test_drive_archive import approve, archive


@pytest.fixture
def live(archive, tmp_path):
    archives, intake, slack, drive = archive
    archives.intakes.add_member("U1", "명석", "진행")
    archives.intakes.add_member("U2", "동료", "개발")
    approve(archives, intake)
    details = MeetingDetails(
        title="가상 회의",
        date="2026-12-23",
        attendees=["U1"],
        decision_makers=["U1"],
        candidates=["U2"],
        approver="U1",
    )
    with archives.store.connect() as db:
        db.execute(
            "UPDATE slack_intakes SET details=? WHERE id=?", (details.model_dump_json(), intake)
        )
    slack.data = (
        "명석: 내일까지 동료가 테스트 자료를 정리해 주세요.\n명석: 나머지는 다음에 정하죠.".encode()
    )
    asyncio.run(archive_one(archives, slack, drive))
    drive.download = lambda _: slack.data
    jobs = ExtractionStore(archives)
    calls = []

    def extractor(meeting, transcript):
        calls.append((meeting, transcript))
        return Reply(
            text=json.dumps(
                {
                    "action_items": [
                        {
                            "task": "테스트 자료 정리",
                            "owner": "동료",
                            "due": "2026-12-24",
                            "status": "확인 필요",
                            "evidence": transcript.splitlines()[0],
                        }
                    ],
                    "decisions": [],
                    "open_items": [],
                },
                ensure_ascii=False,
            ),
            input_tokens=100,
            output_tokens=50,
        )

    pipeline = LiveExtraction(jobs, drive, extractor, tmp_path / "checkpoints.sqlite3")
    return jobs, intake, slack, drive, pipeline, calls


def force_due(jobs):
    with jobs.store.connect() as db:
        db.execute("UPDATE live_extractions SET due=0,lease=0,notice_due=0")


def test_drive_to_validated_review_and_notice_without_registration(live):
    jobs, intake, slack, _, pipeline, calls = live
    assert asyncio.run(extract_one(jobs, pipeline))
    job = jobs.get(intake)
    assert job["status"] == "WAITING_REVIEW"
    assert jobs.archives.intakes.get(intake)["status"] == "WAITING_REVIEW"
    result = json.loads(job["result"])
    assert result["extraction"]["action_items"][0]["owner"] == "동료"
    assert [p["name"] for p in calls[0][0]["attendees"]] == ["명석"]
    assert [p["name"] for p in calls[0][0]["candidates"]] == ["동료"]
    assert jobs.store.budget("dispatch")["spent_or_reserved_usd"] < 0.216
    assert asyncio.run(notify_extraction(jobs, slack))
    assert jobs.get(intake)["notified"] == 1
    assert not asyncio.run(extract_one(jobs, pipeline))
    assert len(calls) == 1
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


def test_budget_failure_prevents_llm(live):
    jobs, intake, _, _, pipeline, calls = live
    jobs.store.set_limit("dispatch", "U1", "0")
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "FAILED"
    assert jobs.get(intake)["last_error"] == "BudgetExceeded"
    assert not calls


def test_timeout_is_never_automatically_recalled(live):
    jobs, intake, _, _, pipeline, calls = live

    def timeout(*args):
        calls.append("called")
        raise TimeoutError("sensitive request must not be logged")

    pipeline.extractor = timeout
    asyncio.run(extract_one(jobs, pipeline))
    force_due(jobs)
    assert not asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "MANUAL_REQUIRED"
    assert jobs.get(intake)["result"] is None
    assert jobs.store.budget("dispatch")["spent_or_reserved_usd"] == 0.216
    assert calls == ["called"]


def test_reply_saved_before_crash_is_validated_after_restart_without_recall(live, monkeypatch):
    jobs, intake, _, drive, pipeline, calls = live
    original = jobs.save_reply

    def crash_after_save(*args):
        original(*args)
        raise OSError("interrupted after DB commit")

    monkeypatch.setattr(jobs, "save_reply", crash_after_save)
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "REPLY_SAVED"
    force_due(jobs)
    reopened = ExtractionStore(jobs.archives)
    restarted = LiveExtraction(reopened, drive, pipeline.extractor, pipeline.checkpoint)
    asyncio.run(extract_one(reopened, restarted))
    assert reopened.get(intake)["status"] == "WAITING_REVIEW"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "failure",
    ["unknown_owner", "bad_evidence", "old_date", "invalid_json", "incomplete", "no_usage"],
)
def test_invalid_output_is_charged_but_never_exposed_as_valid(live, failure):
    jobs, intake, _, _, pipeline, calls = live
    original = pipeline.extractor

    def invalid(*args):
        reply = original(*args)
        data = json.loads(reply.text)
        item = data["action_items"][0]
        if failure == "unknown_owner":
            item["owner"] = "명단 밖"
        if failure == "bad_evidence":
            item["evidence"] = "없는 근거"
        if failure == "old_date":
            item["due"] = "2026-12-22"
        reply.text = "broken JSON" if failure == "invalid_json" else json.dumps(data)
        if failure == "incomplete":
            reply.complete = False
        if failure == "no_usage":
            reply.input_tokens = None
        return reply

    pipeline.extractor = invalid
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "FAILED"
    assert jobs.get(intake)["result"] is None
    assert len(calls) == 1
    with pytest.raises(ValueError):
        jobs.can_view(intake, "U1")


def test_changed_drive_contents_are_rejected_before_llm(live):
    jobs, intake, slack, _, pipeline, calls = live
    slack.data = b"modified after archival"
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "FAILED"
    assert not calls


def test_temporary_drive_failure_can_retry_before_first_llm(live):
    jobs, intake, _, drive, pipeline, calls = live
    original = drive.download
    drive.download = lambda _: (_ for _ in ()).throw(DriveFailure(True))
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "RETRY"
    assert not calls
    drive.download = original
    force_due(jobs)
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "WAITING_REVIEW"
    assert len(calls) == 1


def test_large_input_stops_before_reserving_budget(live):
    jobs, intake, slack, drive, pipeline, calls = live
    slack.data = b"x" * 600_001
    digest = hashlib.md5(slack.data, usedforsecurity=False).hexdigest()
    with jobs.store.connect() as db:
        db.execute("UPDATE drive_archives SET digest=? WHERE intake=?", (digest, intake))
    drive.files["generated1"]["md5Checksum"] = digest
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "FAILED"
    assert not calls
    assert jobs.store.budget("dispatch")["spent_or_reserved_usd"] == 0


def test_completed_result_is_preserved_after_late_failure(live):
    jobs, intake, _, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    before = jobs.get(intake)["result"]
    jobs.fail(intake, "LateFailure", True)
    assert jobs.get(intake)["status"] == "WAITING_REVIEW"
    assert jobs.get(intake)["result"] == before


def test_expired_inflight_call_becomes_manual_without_recall(live):
    jobs, intake, _, _, pipeline, calls = live
    jobs.claim()
    reservation = jobs.store.reserve("dispatch", "manual-test", ".216")
    jobs.begin_call(intake, reservation)
    force_due(jobs)
    assert not asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "MANUAL_REQUIRED"
    assert not calls


def test_middle_page_navigation_has_unique_actions_per_block(live):
    jobs, intake, _, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    job = jobs.get(intake)
    result = json.loads(job["result"])
    result["extraction"]["action_items"] *= 20
    job["result"] = json.dumps(result)
    modal = result_modal(job, 1)
    navigation = []
    for block in modal["blocks"]:
        if block["type"] == "actions":
            identifiers = [element["action_id"] for element in block["elements"]]
            assert len(identifiers) == len(set(identifiers))
            navigation.extend(element["text"]["text"] for element in block["elements"])
    assert "이전 페이지" in navigation
    assert "다음 페이지" in navigation


def test_result_view_authorization_and_plain_text_pagination(live):
    jobs, intake, _, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.can_view(intake, "U2")
    with pytest.raises(PermissionError):
        jobs.can_view(intake, "UOUTSIDER")
    job = jobs.get(intake)
    result = json.loads(job["result"])
    result["extraction"]["action_items"] *= 10
    result["extraction"]["action_items"][0]["task"] = "<!channel> <https://example.invalid>"
    job["result"] = json.dumps(result)
    modal = result_modal(job, 0)
    assert len(modal["blocks"]) < 100
    assert all(
        block["text"]["type"] == "plain_text" for block in modal["blocks"] if "text" in block
    )
    assert "submit" not in modal
    assert result_modal(job, 1)
    with pytest.raises(ValueError):
        result_modal(job, 2)


@pytest.mark.parametrize(
    "actor,channel,status",
    [("U1", "C1", 200), ("U2", "C1", 200), ("UOUTSIDER", "C1", 403), ("U1", "OTHER", 403)],
)
def test_signed_result_button_checks_actor_and_channel(live, actor, channel, status):
    jobs, intake, slack, _, pipeline, _ = live
    asyncio.run(extract_one(jobs, pipeline))
    app = create_app(jobs.archives.intakes.settings, slack, jobs.store, worker_enabled=False)
    payload = {
        "type": "block_actions",
        "team": {"id": "T1"},
        "user": {"id": actor},
        "channel": {"id": channel},
        "trigger_id": "trigger",
        "actions": [
            {"action_id": "extraction_view", "value": json.dumps({"id": intake, "page": 0})}
        ],
    }
    body = urlencode({"payload": json.dumps(payload)}).encode()
    timestamp = str(int(time.time()))
    signature = (
        "v0="
        + hmac.new(b"test", b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    )
    response = TestClient(app).post(
        "/slack/interactions",
        content=body,
        headers={"x-slack-request-timestamp": timestamp, "x-slack-signature": signature},
    )
    assert response.status_code == status


def test_live_sdk_request_is_single_structured_no_store_call(monkeypatch):
    import members.myeongseok.src.live_extraction as module

    captured = {}

    class Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.responses = self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                output_text="{}",
                model="gpt-6-luna",
                status="completed",
                usage=SimpleNamespace(
                    input_tokens=10,
                    output_tokens=5,
                    input_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )

    monkeypatch.setattr(module, "OpenAI", Client)
    reply = live_openai_extractor("fake-key")({"title": "가상 회의"}, "가상 전사본")
    assert captured["max_retries"] == 0 and captured["timeout"] == 90
    assert captured["store"] is False and captured["max_output_tokens"] == 8000
    assert captured["text"]["format"]["strict"] is True
    assert reply.input_tokens == 10
    assert reply.evidence_mode == "source-ids-v1"
    assert json.loads(captured["input"])["transcript_sources"][0]["id"] == "S00001"
    assert (
        captured["text"]["format"]["schema"]["$defs"]["ReferenceAction"]["properties"]["evidence"][
            "type"
        ]
        == "array"
    )
