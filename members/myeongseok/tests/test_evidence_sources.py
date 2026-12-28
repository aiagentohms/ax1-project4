"""운영 근거 참조가 원문을 바꾸지 않고 기존 검증·청구·재시작 경계를 유지하는지 확인한다."""

import asyncio
import hashlib
import json

import pytest

from members.myeongseok.src.evidence_sources import (
    EvidenceMismatchError,
    EvidenceReferenceError,
    resolve_evidence,
    source_catalog,
)
from members.myeongseok.src.extraction_ui import result_notice
from members.myeongseok.src.extraction_worker import extract_one
from members.myeongseok.src.live_extraction import LiveExtraction, ReferenceReply, validate_live
from members.myeongseok.src.workflow import Reply
from members.myeongseok.tests.test_drive_archive import archive
from members.myeongseok.tests.test_live_extraction import force_due, live


def raw_reply(references):
    return json.dumps(
        {
            "action_items": [
                {
                    "task": "자료 정리",
                    "owner": "동료",
                    "due": "2026-12-24",
                    "status": "확인 필요",
                    "evidence": references,
                }
            ],
            "decisions": [],
            "open_items": [],
        },
        ensure_ascii=False,
    )


def test_source_segments_are_exact_contiguous_original_text_with_bounded_size():
    transcript = (
        "[0.00–20.00초] 가상 참석자: "
        + ("원문 띄어쓰기와 말실수도 그대로 보존합니다. " * 35)
        + "\n\n다른 발언입니다."
    )
    catalog = source_catalog(transcript)
    assert len(catalog) > 2
    assert len({row["id"] for row in catalog}) == len(catalog)
    for row in catalog:
        assert 0 < len(row["text"]) <= 400
        assert any(row["text"] in line for line in transcript.splitlines())


def test_model_selects_ids_and_code_copies_source_in_chronological_order():
    transcript = "동료: 자료 정리를 하겠습니다.\n명석: 내일까지 해 주세요."
    result = resolve_evidence(raw_reply(["S00002", "S00001"]), transcript)
    assert result["action_items"][0]["evidence"] == transcript


@pytest.mark.parametrize(
    "references", [["S99999"], ["S00001", "S00001"], ["없던 발언"], [], "요약한 인용문"]
)
def test_unknown_duplicate_or_rewritten_references_fail_closed(references):
    with pytest.raises(EvidenceReferenceError):
        resolve_evidence(raw_reply(references), "동료: 자료를 정리하겠습니다.")


def test_original_omission_remains_rejected_without_fuzzy_matching():
    transcript = "동료: 자료를 정리하고 실행 순서와 확인 방법도 넣어서 내일까지 공유하겠습니다."
    data = json.loads(raw_reply(["S00001"]))
    data["action_items"][0]["evidence"] = "동료: 자료를 정리하고 내일까지 공유하겠습니다."
    reply = Reply(text=json.dumps(data), input_tokens=10, output_tokens=10)
    meeting = {"attendees": [{"name": "동료"}], "candidates": [], "date": "2026-12-23"}
    with pytest.raises(EvidenceMismatchError):
        validate_live(reply, meeting, transcript)
    resolved = resolve_evidence(raw_reply(["S00001"]), transcript)
    assert resolved["action_items"][0]["evidence"] == transcript


def test_raw_source_id_reply_is_saved_and_resolved_only_for_review(live):
    jobs, intake, _, _, pipeline, calls = live

    def extractor(meeting, transcript):
        calls.append("one call")
        return ReferenceReply(text=raw_reply(["S00001"]), input_tokens=100, output_tokens=50)

    pipeline.extractor = extractor
    assert asyncio.run(extract_one(jobs, pipeline))
    job = jobs.get(intake)
    assert job["status"] == "WAITING_REVIEW"
    raw = json.loads(job["reply"])
    assert raw["evidence_mode"] == "source-ids-v1"
    assert json.loads(raw["text"])["action_items"][0]["evidence"] == ["S00001"]
    result = json.loads(job["result"])
    assert result["evidence_mode"] == "source-ids-v1"
    assert (
        "내일까지 동료가 테스트 자료를 정리해 주세요."
        in result["extraction"]["action_items"][0]["evidence"]
    )
    assert isinstance(result["extraction"]["action_items"][0]["evidence"], str)
    assert calls == ["one call"]
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


def test_bad_id_is_charged_once_but_never_exposed_or_automatically_recalled(live):
    jobs, intake, _, _, pipeline, calls = live

    def extractor(meeting, transcript):
        calls.append("one call")
        return ReferenceReply(text=raw_reply(["S99999"]), input_tokens=100, output_tokens=50)

    pipeline.extractor = extractor
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "FAILED"
    assert jobs.get(intake)["last_error"] == "EvidenceReferenceError"
    assert jobs.get(intake)["result"] is None
    assert jobs.store.budget("dispatch")["spent_or_reserved_usd"] < 0.216
    force_due(jobs)
    assert not asyncio.run(extract_one(jobs, pipeline))
    assert calls == ["one call"]


@pytest.mark.parametrize("failure", ["incomplete", "missing_usage"])
def test_incomplete_reference_reply_is_not_misreported_as_bad_source(live, failure):
    jobs, intake, _, _, pipeline, _ = live
    reply = ReferenceReply(text="{}", input_tokens=100, output_tokens=50)
    if failure == "incomplete":
        reply.complete = False
    else:
        reply.output_tokens = None
    pipeline.extractor = lambda *args: reply
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "FAILED"
    assert jobs.get(intake)["last_error"] == "ValueError"


def test_saved_reference_reply_recovers_without_second_llm_call(live, monkeypatch):
    jobs, intake, _, drive, pipeline, calls = live

    def extractor(meeting, transcript):
        calls.append("one call")
        return ReferenceReply(text=raw_reply(["S00001"]), input_tokens=100, output_tokens=50)

    pipeline.extractor = extractor
    original = jobs.save_reply

    def interrupted(*args):
        original(*args)
        raise OSError("interrupted")

    monkeypatch.setattr(jobs, "save_reply", interrupted)
    asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "REPLY_SAVED"
    force_due(jobs)
    restarted = LiveExtraction(jobs, drive, extractor, pipeline.checkpoint)
    asyncio.run(extract_one(jobs, restarted))
    assert jobs.get(intake)["status"] == "WAITING_REVIEW"
    assert calls == ["one call"]


def test_failure_notice_reports_safe_specific_reason():
    job = {"status": "FAILED", "last_error": "EvidenceReferenceError"}
    notice = result_notice(job, "C1", "thread")
    assert "근거 구간" in notice["text"]
    assert "예산·입력" not in notice["text"]


def test_manual_retry_preserves_original_and_uses_new_budget_and_checkpoint(live):
    jobs, intake, _, _, pipeline, calls = live

    def failed(meeting, transcript):
        calls.append("old")
        return ReferenceReply(text=raw_reply(["S99999"]), input_tokens=100, output_tokens=50)

    pipeline.extractor = failed
    asyncio.run(extract_one(jobs, pipeline))
    before = jobs.get(intake)
    digest = hashlib.sha256(before["reply"].encode()).hexdigest()
    with pytest.raises(PermissionError):
        jobs.request_retry(intake, "UOUTSIDE", digest)
    with pytest.raises(ValueError):
        jobs.request_retry(intake, "U1", "changed")
    jobs.request_retry(intake, "U1", digest)
    with pytest.raises(ValueError):
        jobs.request_retry(intake, "U1", digest)

    def successful(meeting, transcript):
        calls.append("new")
        return ReferenceReply(text=raw_reply(["S00001"]), input_tokens=100, output_tokens=50)

    pipeline.extractor = successful
    assert asyncio.run(extract_one(jobs, pipeline))
    after = jobs.get(intake)
    assert after["status"] == "WAITING_REVIEW"
    assert after["reservation"] != before["reservation"]
    assert after["generation"] != "original"
    assert calls == ["old", "new"]
    with jobs.store.connect() as db:
        audit = db.execute(
            "SELECT previous FROM live_extraction_retries WHERE intake=?", (intake,)
        ).fetchone()
        assert json.loads(audit[0])["reply"] == before["reply"]


def test_manual_retry_limit_is_persistent(live):
    jobs, intake, _, _, pipeline, _ = live
    pipeline.extractor = lambda *args: ReferenceReply(
        text=raw_reply(["S99999"]), input_tokens=100, output_tokens=50
    )
    for number in range(3):
        assert asyncio.run(extract_one(jobs, pipeline))
        digest = hashlib.sha256(jobs.get(intake)["reply"].encode()).hexdigest()
        if number < 2:
            jobs.request_retry(intake, "U1", digest)
        else:
            with pytest.raises(ValueError):
                jobs.request_retry(intake, "U1", digest)
