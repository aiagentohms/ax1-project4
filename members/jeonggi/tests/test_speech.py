"""전사 계약·정렬 및 독립 실행 경계를 실제 서비스 없이 검사한다."""
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from jeonggi_workflow.storage.speech_audit import SpeechAudit
from jeonggi_workflow.workflow.speech import (
    AsrChunk, AsrWord, SpeakerTurn, SpeechError, SpeechResult, TranscriptSegment, run_speech,
)
from jeonggi_workflow.workflow.speech_alignment import align_transcript


class AlignmentTests(unittest.TestCase):
    def test_aligned_text_uses_word_start_and_groups_same_speaker(self) -> None:
        chunk = AsrChunk(0, 2000, "첫 문장입니다. 다음 답입니다!", (
            AsrWord(120, 300, "첫"), AsrWord(350, 740, "문장입니다."),
            AsrWord(1040, 1280, "다음"), AsrWord(1300, 1810, "답입니다!"),
        ))
        result = align_transcript(2000, (chunk,), (
            SpeakerTurn(90, 800, "Speaker 1"), SpeakerTurn(1000, 1900, "Speaker 2"),
        ))
        self.assertEqual(result, (
            TranscriptSegment(120, 740, "Speaker 1", "첫 문장입니다.", "word"),
            TranscriptSegment(1040, 1810, "Speaker 2", "다음 답입니다!", "word"),
        ))

    def test_duplicate_and_competing_turns_do_not_force_speaker(self) -> None:
        chunk = AsrChunk(0, 160, "테스트", (AsrWord(10, 110, "테스트"),))
        for turns in (
            (SpeakerTurn(10, 45, "Speaker 1"), SpeakerTurn(15, 50, "Speaker 1")),
            (SpeakerTurn(10, 100, "Speaker 1"), SpeakerTurn(40, 105, "Speaker 2")),
        ):
            with self.subTest(turns=turns):
                self.assertEqual(align_transcript(160, (chunk,), turns)[0].speaker, None)

    def test_unaligned_chunk_preserves_text_without_claiming_utterance_time(self) -> None:
        chunk = AsrChunk(0, 1000, "정렬되지 않은 텍스트", (AsrWord(100, 200, "다른 텍스트"),))
        result = align_transcript(1000, (chunk,), (SpeakerTurn(0, 1000, "Speaker 1"),))
        self.assertEqual(result, (TranscriptSegment(None, None, None, chunk.text, "chunk", (0, 1000)),))

    def test_malformed_chunk_or_turn_is_not_accepted(self) -> None:
        with self.assertRaises(SpeechError):
            align_transcript(50, (AsrChunk(0, 51, "문장", ()),), ())
        with self.assertRaises(SpeechError):
            align_transcript(50, (AsrChunk(0, 40, "문장", ()),), (SpeakerTurn(30, 51, "Speaker 1"),))


class _Backend:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def produce(self, source, workspace, trace):
        self.calls += 1
        (workspace / "intermediate.json").write_text("테스트 데이터", encoding="utf-8")

        def transcribe():
            if self.fail:
                raise SpeechError("worker_failed")
            return TranscriptSegment(50, 210, "Speaker 1", "합성 테스트 원문", "word")

        segment = trace.step("asr", transcribe, model="fake-asr", audio_ms=300)
        return SpeechResult(300, (segment,))


class StandaloneTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "example.wav"
        self.source.write_bytes(b"fake file for workflow only")
        self.dest = self.root / "result"
        self.work = self.root / "scratch"
        self.db = self.root / "state.sqlite3"
        self.audit = SpeechAudit(self.db)

    def _run(self, backend):
        return run_speech(self.source, self.dest, backend, scratch_root=self.work, record=self.audit.record)

    def _events(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT run_id, stage, state, model, audio_ms, elapsed_ms, error_code "
                              "FROM speech_audit_events ORDER BY sequence").fetchall()

    def test_results_and_metadata_only_audit_are_linked(self) -> None:
        run = self._run(_Backend())
        payload = json.loads((self.dest / "transcript.json").read_text(encoding="utf-8"))
        self.assertEqual((payload["run_id"], payload["segments"][0]["start_ms"]), (run.run_id, 50))
        self.assertIn("[00:00:00.050] Speaker 1: 합성 테스트 원문",
                      (self.dest / "transcript.txt").read_text(encoding="utf-8"))
        events = self._events()
        self.assertEqual({row[0] for row in events}, {run.run_id})
        self.assertEqual([(row[1], row[2]) for row in events],
                         [("run", "STARTED"), ("asr", "STARTED"), ("asr", "SUCCEEDED"), ("run", "SUCCEEDED")])
        self.assertEqual(events[2][3:5], ("fake-asr", 300))
        self.assertGreaterEqual(events[2][5], 0)
        self.assertNotIn("합성 테스트 원문".encode(), self.db.read_bytes())
        self.assertNotIn(str(self.source).encode(), self.db.read_bytes())
        self.assertEqual(list(self.work.iterdir()), [])

    def test_worker_failure_does_not_publish_and_is_audited(self) -> None:
        with self.assertRaisesRegex(SpeechError, "worker_failed"):
            self._run(_Backend(fail=True))
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual([row[2] for row in self._events()], ["STARTED", "STARTED", "FAILED", "FAILED"])

    def test_existing_output_is_not_overwritten_or_processed_again(self) -> None:
        self.dest.mkdir()
        text = self.dest / "transcript.txt"
        text.write_text("keep", encoding="utf-8")
        backend = _Backend()
        with self.assertRaisesRegex(SpeechError, "output_exists"):
            self._run(backend)
        self.assertEqual(backend.calls, 0)
        self.assertEqual(text.read_text(encoding="utf-8"), "keep")

    def test_scratch_inside_output_is_rejected_before_any_work(self) -> None:
        backend = _Backend()
        with self.assertRaisesRegex(SpeechError, "scratch_inside_output"):
            run_speech(self.source, self.dest, backend,
                       scratch_root=self.dest / "nested" / "scratch", record=self.audit.record)
        self.assertEqual(backend.calls, 0)
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
