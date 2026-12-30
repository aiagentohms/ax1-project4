"""합성 발화로 초안의 중복 정리와 복수 근거 보존을 검증한다."""
from dataclasses import replace
from datetime import date
import json
import unittest

from jeonggi_workflow.workflow.extract_contract import EvidenceNormalization, ExtractionError
from jeonggi_workflow.workflow.extract_input import Attendee, ExtractionInput, ReviewedMeeting, Turn
from jeonggi_workflow.workflow.extract_validation import validate_draft


class DraftNormalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        meeting = ReviewedMeeting(meeting_id="fixture", title="시험 회의", date=date(2027, 1, 4), meeting_type="",
                                  attendees=[Attendee(name="검토자", role=""), Attendee(name="진행자", role="")])
        self.request = ExtractionInput(meeting, (
            Turn("U0001", "검토자", "도면을 모두 확인한 다음", 100, 500, "word"),
            Turn("U0002", "검토자", "제가 표를 작성할게요.", 530, 900, "word"),
            Turn("U0003", "진행자", "저도 제 표를 작성하겠습니다.", 980, 1150, "word"),
            Turn("U0004", None, "견본을 본 뒤 양식을 고르겠습니다.", time_basis="chunk", source_span_ms=(1200, 1700)),
        ), "audio", None, "fixture-input", "fixture-transcript", speaker_reviewed=True)

    @staticmethod
    def action(**changes: object) -> dict[str, object]:
        return {"task": "점검 표 작성", "owner": "검토자", "due": "2027-01-04", "status": "확정",
                "evidence_ids": ["U0002", "U0001"], **changes}

    def validate(self, actions: list[dict[str, object]], *, open_items: list[dict] | None = None):
        return validate_draft(json.dumps({"action_items": actions, "decisions": [], "open_items": open_items or []}),
                              self.request)

    def test_exact_duplicates_collapse_with_confirmed_owner_and_one_reference_row(self) -> None:
        one = self.action()
        actions, _, _, refs = self.validate([one, one, one])
        self.assertEqual(len(actions), 1)
        self.assertEqual((actions[0].owner, actions[0].status), ("검토자", "확정"))
        self.assertEqual(len(refs), 1)
        self.assertEqual((refs[0]["group"], refs[0]["index"], refs[0]["merged_from_indices"]),
                         ("action_items", 0, [0, 1, 2]))

    def test_conflicting_owners_are_held_but_other_sources_or_deadlines_stay_distinct(self) -> None:
        actions, _, _, refs = self.validate([
            self.action(),
            self.action(task="점검  표 작성", owner=None, status="확인 필요", evidence_ids=["U0001", "U0002"]),
            self.action(owner="진행자", evidence_ids=["U0003"]),
            self.action(due="2027-01-05"),
        ])
        self.assertEqual([(row.owner, row.due, row.status) for row in actions], [
            (None, date(2027, 1, 4), "확인 필요"),
            ("진행자", date(2027, 1, 4), "확정"),
            ("검토자", date(2027, 1, 5), "확정"),
        ])
        self.assertEqual([row["index"] for row in refs], [0, 1, 2])
        self.assertEqual(refs[0]["merged_from_indices"], [0, 1])
        self.assertTrue(refs[0]["owner_conflict"])

    def test_evidence_keeps_full_citations_in_source_order_without_inventing_times(self) -> None:
        actions, _, notes, refs = self.validate([self.action()],
            open_items=[{"text": "양식 선택 미정", "evidence_ids": ["U0004", "U0002"]}])
        self.assertEqual(actions[0].evidence, "도면을 모두 확인한 다음\n제가 표를 작성할게요.")
        self.assertEqual(refs[0]["primary_turn_id"], "U0002")
        self.assertEqual([(t["turn_id"], t["start_ms"], t["end_ms"], t["text"]) for t in refs[0]["turns"]], [
            ("U0001", 100, 500, "도면을 모두 확인한 다음"),
            ("U0002", 530, 900, "제가 표를 작성할게요."),
        ])
        self.assertEqual(notes[0].evidence, "제가 표를 작성할게요.\n견본을 본 뒤 양식을 고르겠습니다.")
        chunk = refs[1]["turns"][1]
        self.assertEqual((chunk["start_ms"], chunk["end_ms"], chunk["source_span_ms"]), (None, None, (1200, 1700)))

    def test_invalid_references_do_not_disappear_through_deduplication(self) -> None:
        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence"):
            self.validate([self.action(), self.action(evidence_ids=["U0001", "U0002", "U0002"])])

    def test_reviewed_audio_resolves_unique_padding_in_all_groups_before_deduplicating_actions(self) -> None:
        raw = json.dumps({
            "action_items": [self.action(evidence_ids=["U2", "U00001"]), self.action()],
            "decisions": [{"text": "점검 표 사용", "evidence_ids": ["U3"]}],
            "open_items": [{"text": "양식 미정", "evidence_ids": ["U0004", "U2"]}],
        })
        actions, decisions, open_items, refs = validate_draft(raw, self.request)
        action, = actions
        self.assertEqual((action.task, action.owner, action.due, action.status),
                         ("점검 표 작성", "검토자", date(2027, 1, 4), "확정"))
        self.assertEqual((decisions[0].text, open_items[0].text), ("점검 표 사용", "양식 미정"))
        self.assertEqual([ref["primary_turn_id"] for ref in refs], ["U0002", "U0003", "U0004"])
        self.assertEqual(refs[0]["merged_from_indices"], [0, 1])
        self.assertEqual([row["turn_id"] for row in refs[0]["turns"]], ["U0001", "U0002"])
        self.assertEqual(action.evidence, "도면을 모두 확인한 다음\n제가 표를 작성할게요.")

    def test_exact_ids_remain_unchanged_even_if_padding_alias_would_be_ambiguous(self) -> None:
        request = replace(self.request, turns=(*self.request.turns, Turn("U02", None, "별도의 발화")))
        def raw(ids: list[str]) -> str:
            return json.dumps({"action_items": [], "decisions": [{"text": "선택", "evidence_ids": ids}],
                               "open_items": []})

        _, _, _, refs = validate_draft(raw(["U02", "U0002"]), request)
        self.assertEqual(refs[0]["primary_turn_id"], "U02")
        self.assertEqual([t["turn_id"] for t in refs[0]["turns"]], ["U0002", "U02"])
        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence"):
            validate_draft(raw(["U2"]), request)

    def test_originally_absent_number_still_fails_after_its_neighbor_is_normalized(self) -> None:
        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence") as caught:
            self.validate([self.action(evidence_ids=["U2", "U5"])])
        details = caught.exception.evidence_diagnostics
        assert details is not None
        self.assertEqual((details.unknown_refs, details.duplicate_refs, details.items[0].unknown_positions),
                         (1, 0, [2]))

    def test_alias_cannot_hide_a_duplicate_within_one_item(self) -> None:
        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence") as caught:
            self.validate([self.action(evidence_ids=["U2", "U0002"])])
        details = caught.exception.evidence_diagnostics
        assert details is not None
        self.assertEqual((details.unknown_refs, details.duplicate_refs, details.items[0].duplicate_positions),
                         (0, 1, [2]))

    def test_standalone_and_invalid_id_shape_keep_strict_validation(self) -> None:
        def raw(identifier: str) -> str:
            return json.dumps({"action_items": [self.action(evidence_ids=[identifier])],
                               "decisions": [], "open_items": []})

        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence"):
            validate_draft(raw("U2"), replace(self.request, speaker_reviewed=False))
        for identifier in ("u2", "U+2", "U２", " U2"):
            with self.subTest(identifier=identifier), self.assertRaisesRegex(ExtractionError, "extract_invalid_json"):
                validate_draft(raw(identifier), self.request)

    def test_normalization_caps_saved_locations_without_losing_counts(self) -> None:
        raw = json.dumps({"action_items": [self.action(evidence_ids=["U2", "U01"]) for _ in range(20)],
                          "decisions": [], "open_items": []})
        entries: list[EvidenceNormalization] = []
        actions, _, _, _ = validate_draft(raw, self.request, on_evidence_normalized=entries.append)
        self.assertEqual(len(actions), 1)
        details, = entries
        self.assertEqual((details.normalized_refs, details.normalized_items), (40, 20))
        self.assertEqual([row.item_number for row in details.items], list(range(1, 13)))
        self.assertTrue(all(row.positions == [1, 2] for row in details.items))

    def test_diagnostic_caps_item_details_without_losing_aggregate_counts(self) -> None:
        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence") as caught:
            self.validate([self.action(evidence_ids=["U0002", "U0010"]) for _ in range(20)])
        details = caught.exception.evidence_diagnostics
        assert details is not None
        self.assertEqual((details.invalid_items, details.unknown_refs, details.duplicate_refs), (20, 20, 0))
        self.assertEqual([row.item_number for row in details.items], list(range(1, 13)))
        self.assertTrue(all(row.unknown_positions == [2] for row in details.items))

    def test_reviewed_audio_holds_invalid_owners_without_dropping_supported_actions(self) -> None:
        rows, _, _, refs = self.validate([
            self.action(owner="미등록 후보"),
            self.action(task="양식 고르기", owner=None, evidence_ids=["U0004"]),
            self.action(task="표 내용 공유"),
        ])
        self.assertEqual([(row.owner, row.status) for row in rows], [
            (None, "확인 필요"), (None, "확인 필요"), ("검토자", "확정"),
        ])
        self.assertEqual([ref.get("owner_unverified") for ref in refs], [True, True, None])
        with self.assertRaisesRegex(ExtractionError, "extract_invalid_evidence"):
            self.validate([self.action(owner="미등록 후보", evidence_ids=["U9999"])])


if __name__ == "__main__":
    unittest.main()