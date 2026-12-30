"""원문 대조는 별도 제안만 만들고 검증된 초안이나 근거 파일을 고치지 않는다."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jeonggi_workflow.extract_cli import main
from jeonggi_workflow.storage.extract_audit import ExtractionAudit
from jeonggi_workflow.workflow.extract import run_extraction
from jeonggi_workflow.workflow.extract_contract import Completion, ExtractionError, Message, ModelIdentity, ModelProfile
from jeonggi_workflow.workflow.extract_input import load_extraction_input

_DRAFT = {"action_items": [{"task": "점검표 인쇄하기", "owner": "진행", "due": "2027-04-15", "status": "확인 필요", "evidence_ids": ["U01"]}],
          "decisions": [], "open_items": []}
_DETAIL = {"kind": "action_detail", "target_id": "A1", "detail": "견본 확인 후 인쇄", "evidence": [{"turn_id": "U01", "quote": "견본을 확인한 뒤"}]}
_MISSING_OPEN = {"kind": "missing_open", "target_id": None, "detail": "검토 결과를 보고 보관 위치 결정", "evidence": [{"turn_id": "U02", "quote": "검토 결과를 보고 보관 위치를 정하죠"}]}


class FixtureBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[list[Message], dict]] = []
        self.reply: dict | str | ExtractionError = {"suggestions": [_DETAIL, _MISSING_OPEN]}

    def resolve(self) -> ModelIdentity:
        return ModelIdentity("local", "fixture-review:local", "fixture-1")

    def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion:
        self.calls.append((messages, schema))
        value = _DRAFT if "action_items" in schema["properties"] else self.reply
        if isinstance(value, ExtractionError):
            raise value
        return Completion(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), 180, 32)


class SourceReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.info = self.root / "input.json"
        self.info.write_text(json.dumps({"meeting_id": "X8", "title": "합성 회의", "date": "2027-04-12",
                                         "meeting_type": "검사", "attendees": [{"name": "진행", "role": "결정권자"}]}, ensure_ascii=False),
                             encoding="utf-8")
        self.script = self.root / "script.md"
        self.script.write_text("## 대본\n[U01] 진행: 견본을 확인한 뒤 제가 4월 15일까지 점검표를 인쇄할게요.\n"
                               "[U02] 진행: 검토 결과를 보고 보관 위치를 정하죠.\n"
                               "[U03] 진행: 모두 여기까지요.\n", encoding="utf-8")
        self.request = load_extraction_input(self.info, self.script)
        self.model = ModelProfile(alias="local", runtime="fixture", model_id="fixture-review:local", base_url="test-only")
        self.backend = FixtureBackend()
        self.db = self.root / "state.sqlite3"
        self.audit = ExtractionAudit(self.db)
        self.out = self.root / "out"
        self.profiles = self.root / "profiles.toml"
        self.profiles.write_text('[profiles.local]\nruntime="fixture"\nmodel_id="fixture-review:local"\nbase_url="test-only"\n', encoding="utf-8")

    def draft(self, trial: int = 1) -> Path:
        return run_extraction(self.request, self.model, self.backend, audit=self.audit, output_dir=self.out,
                              trial=trial, run_id="qa-source")

    def review(self, draft: Path, *, request=None) -> Path:
        from jeonggi_workflow.workflow.source_review import run_source_review

        return run_source_review(request or self.request, self.model, self.backend, audit=self.audit, draft=draft)

    def test_one_review_preserves_draft_and_sees_uncited_turns(self) -> None:
        draft = self.draft()
        evidence = draft.with_name("evidence.json")
        raw = (draft.read_bytes(), evidence.read_bytes())
        output = self.review(draft)
        self.assertEqual(output, draft.with_name("source-review.json"))
        self.assertEqual(raw, (draft.read_bytes(), evidence.read_bytes()))
        verdict = json.loads(output.read_bytes())
        proof = json.loads(raw[1])
        self.assertEqual(verdict["source"]["attempt_id"], proof["attempt_id"])
        self.assertEqual(verdict["source"]["run_id"], "qa-source")
        self.assertEqual(verdict["suggestions"], [_DETAIL, _MISSING_OPEN])
        payload = json.loads(self.backend.calls[1][0][1]["content"])
        self.assertEqual([row["id"] for row in payload["turns"]], ["U01", "U02", "U03"])
        self.assertEqual(payload["draft"]["action_items"], [{"id": "A1", "text": "점검표 인쇄하기", "owner": "진행",
                                                            "due": "2027-04-15", "status": "확인 필요", "evidence_ids": ["U01"]}])
        self.assertEqual(self.review(draft), output)
        self.assertEqual(len(self.backend.calls), 2)
        with closing(sqlite3.connect(self.db)) as db:
            rows = db.execute("SELECT run_id,prompt_version,status FROM extraction_attempts ORDER BY prompt_version").fetchall()
        self.assertIn(("qa-source", "ko-extract-v5", "SUCCEEDED"), rows)
        self.assertIn(("source-review-" + proof["attempt_id"], "ko-source-review-v2", "SUCCEEDED"), rows)

    def test_untrusted_review_is_rejected_without_recalling(self) -> None:
        draft = self.draft()
        self.backend.reply = {"suggestions": [{**_DETAIL, "evidence": [{"turn_id": "U01", "quote": "원문에 없는 내용"}]}]}
        with self.assertRaisesRegex(ExtractionError, "review_invalid_evidence"):
            self.review(draft)
        self.assertFalse(draft.with_name("source-review.json").exists())
        self.assertEqual(json.loads(draft.read_bytes())["action_items"][0]["task"], "점검표 인쇄하기")
        with self.assertRaisesRegex(ExtractionError, "review_slot_failed"):
            self.review(draft)
        self.assertEqual(len(self.backend.calls), 2)

    def test_output_cannot_sneak_in_owner_or_target_another_category(self) -> None:
        for trial, proposal, code in ((1, {**_DETAIL, "owner": "진행"}, "review_invalid_json"),
                                      (2, {**_DETAIL, "target_id": "O1"}, "review_invalid_target"),
                                      (3, {**_MISSING_OPEN, "evidence": [{"turn_id": "U99", "quote": "보관 위치"}]}, "review_invalid_evidence")):
            with self.subTest(trial=trial):
                draft = self.draft(trial)
                self.backend.reply = {"suggestions": [proposal]}
                with self.assertRaisesRegex(ExtractionError, code):
                    self.review(draft)
                self.assertFalse(draft.with_name("source-review.json").exists())
        self.assertEqual(len(self.backend.calls), 6)

    def test_wrong_transcript_and_tampered_draft_never_sent_to_review(self) -> None:
        draft = self.draft()
        self.script.write_text("## 대본\n[U01] 진행: 전혀 다른 합성 입력이에요.\n", encoding="utf-8")
        other = load_extraction_input(self.info, self.script)
        with self.assertRaisesRegex(ExtractionError, "review_source_unverified"):
            self.review(draft, request=other)
        draft.write_bytes(draft.read_bytes() + b" ")
        with self.assertRaisesRegex(ExtractionError, "review_source_unverified"):
            self.review(draft)
        self.assertEqual(len(self.backend.calls), 1)

    def test_verified_empty_and_corrupted_review_cache(self) -> None:
        draft = self.draft()
        self.backend.reply = '```json\n{"suggestions":[]}\n```'
        result = self.review(draft)
        self.assertEqual(json.loads(result.read_bytes())["suggestions"], [])
        result.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ExtractionError, "review_output_unverified"):
            self.review(draft)
        self.assertEqual(len(self.backend.calls), 2)

    def test_cli_opt_in_and_review_failure_keep_draft_stdout(self) -> None:
        args = ["--profile-file", str(self.profiles), "--llm", "local", "--input", str(self.info),
                "--transcript", str(self.script), "--run-id", "qa-source", "--trial", "1", "--audit-db", str(self.db),
                "--output-dir", str(self.out)]
        with patch("jeonggi_workflow.extract_cli.create_backend", return_value=self.backend):
            base_stdout = StringIO()
            with redirect_stdout(base_stdout):
                self.assertEqual(main(args), 0)
            draft = Path(base_stdout.getvalue().strip())
            self.assertTrue(draft.is_file())
            self.assertEqual(len(self.backend.calls), 1)
            self.backend.reply = ExtractionError("fixture_incomplete_response")
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                self.assertNotEqual(main([*args, "--source-review"]), 0)
        self.assertEqual(Path(stdout.getvalue().strip()), draft)
        self.assertIn("원문 대조 실패", stderr.getvalue())
        self.assertTrue(draft.is_file())
        self.assertFalse(draft.with_name("source-review.json").exists())
        self.assertEqual(len(self.backend.calls), 2)
