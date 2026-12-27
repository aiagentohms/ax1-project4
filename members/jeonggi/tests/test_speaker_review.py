"""합성 입력으로 접수부터 화자 확인·로컬 초안까지 검증한다."""
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from threading import Thread
import wave

from test_drive_intake import DriveIntakeCase, _FOLDER, _SETTINGS, _URL

from jeonggi_workflow.integrations.drive import ChangePage
from jeonggi_workflow.integrations.slack import DATE_BLOCK, FILE_BLOCK
from jeonggi_workflow.server import create_server
from jeonggi_workflow.workflow.drive_intake import DriveIntake
from jeonggi_workflow.workflow.drive_transcription import DriveTranscriber
from jeonggi_workflow.workflow.extract_contract import Completion, ExtractionError, Message, ModelIdentity, ModelProfile
from jeonggi_workflow.workflow.slack_intake import SlackIntake
from jeonggi_workflow.workflow.speaker_review import SpeakerReview
from jeonggi_workflow.workflow.speech import SpeakerTurn, SpeechResult, StageTrace, TranscriptSegment


_NAME = "가상검토자"
_SEGMENTS = (
    TranscriptSegment(0, 4000, "Speaker 1", "자료는 제가 정리할게요.", "word"),
    TranscriptSegment(4000, 8000, "Speaker 2", "저는 표를 만들겠습니다.", "word"),
)


class FixtureSpeech:
    def __init__(self, segments: tuple[TranscriptSegment, ...] = _SEGMENTS) -> None:
        self.segments = segments

    def produce(self, source: Path, workspace: Path, trace: StageTrace) -> SpeechResult:
        from jeonggi_workflow.workflow.speaker_samples import make_samples

        pcm = workspace / "normalized.wav"
        with wave.open(str(pcm), "wb") as out:
            out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            out.writeframes(bytes(8000 * 32))
        turns = (SpeakerTurn(0, 4800, "Speaker 1"), SpeakerTurn(3000, 8000, "Speaker 2"))
        return SpeechResult(8000, self.segments, make_samples(pcm, turns, self.segments),
                            tuple(turn.speaker for turn in turns))


class FixtureLLM:
    def __init__(self) -> None:
        self.payloads: list[dict] = []
        self.failure = False
        self.owner: str | None = _NAME

    def resolve(self) -> ModelIdentity:
        return ModelIdentity("local", "fixture")

    def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion:
        self.payloads.append(json.loads(messages[1]["content"]))
        if self.failure:
            return Completion('{"action_items": []}')
        actions = [{"task": "자료 정리", "owner": self.owner, "due": None,
                    "status": "확정" if self.owner else "확인 필요", "evidence_ids": ["U0001"]},
                   {"task": "표 작성", "owner": self.owner, "due": None,
                    "status": "확정" if self.owner else "확인 필요", "evidence_ids": ["U0002"]}]
        return Completion(json.dumps({"action_items": actions, "decisions": [], "open_items": []}))


class SpeakerReviewTests(DriveIntakeCase):
    def enable_review(self, speech: FixtureSpeech | None = None) -> None:
        from jeonggi_workflow.storage.speaker_review import SpeakerReviewStore
        self.review_store = SpeakerReviewStore(self.store.path, _FOLDER)
        self.store = self.review_store
        self.intake = SlackIntake(_SETTINGS, self.store, self.slack, drive=DriveIntake(
            self.store, self.slack, self.drive, _FOLDER, transcribe=True, speaker_review=True,
        ))
        if self.store.watch_for(_FOLDER) is None:
            self.feed.register_watch(_URL)
        self.worker = DriveTranscriber(self.store, self.drive, _FOLDER, speech or FixtureSpeech(),
                                       runtime_dir=self.settings.runtime_dir, speaker_reviews=self.review_store)
        self.model = FixtureLLM()
        self.profile = ModelProfile(alias="fixture", runtime="fixture", model_id="fixture", base_url="http://127.0.0.1")
        self.review = SpeakerReview(self.review_store, self.settings.runtime_dir, self.profile, self.model)

    def ready_run(self, speech: FixtureSpeech | None = None) -> str:
        self.enable_review(speech)
        run_id = self.open()
        blocks = self.slack.views[-1]["blocks"]
        assert isinstance(blocks, list)
        self.assertIn(FILE_BLOCK, [block.get("block_id") for block in blocks])
        self.assertNotIn(DATE_BLOCK, [block.get("block_id") for block in blocks])
        req: dict = self.submission(run_id)
        del req["view"]["state"]["values"][DATE_BLOCK]
        first, duplicate = self.send(req), self.send(req)
        for result in (first, duplicate):
            self.assertIsNone(result.payload)
            assert result.after_ack is not None
            result.after_ack()
        self.assertEqual(len(self.drive.uploads), 1)
        run = self.store.get(run_id)
        assert run is not None
        self.assertIsNone(run.meeting_date)
        self.assertFalse(self.worker.run_one())
        for _ in range(2):
            watch = self.store.watch_for(_FOLDER)
            assert watch is not None
            self.drive.pages[watch.cursor] = ChangePage(tuple(self.drive.uploads), watch.cursor + "-next", False)
            self.assertEqual(self.feed.notify(self.headers()), 204)
        self.assertTrue(self.worker.run_one())
        self.assertFalse(self.worker.run_one())
        return run_id

    def form(self, run_id: str) -> dict:
        return {"revision": self.review.detail(run_id)["revision"], "date": "2026-12-21", "title": "가상 회의",
                "attendees": [{"name": _NAME, "role": "검토"}],
                "mapping": {"Speaker 1": _NAME, "Speaker 2": None}}

    @staticmethod
    def encode(data: dict) -> bytes:
        return json.dumps(data, ensure_ascii=False).encode("utf-8")

    def review_http(self) -> int:
        from jeonggi_workflow.speaker_review_http import create_review_server

        server = create_review_server(0, self.review)
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def request(self, port: int, method: str, path: str, *, data=None, headers=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            conn.request(method, path, data, headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_audio_only_review_http_and_validated_draft_once(self) -> None:
        run_id = self.ready_run()
        self.assertFalse(self.review.extract_one())
        port = self.review_http()
        self.assertEqual(self.request(port, "GET", "/")[0], 200)
        path = f"/api/runs/{run_id}"
        status, headers, body = self.request(port, "GET", path)
        state = json.loads(body)
        self.assertEqual((status, state["status"], headers["Cache-Control"]), (200, "WAITING", "no-store"))
        self.assertEqual([speaker["label"] for speaker in state["speakers"]], ["Speaker 1", "Speaker 2"])
        first, second = [speaker["samples"][0] for speaker in state["speakers"]]
        self.assertEqual((first["start_ms"], first["end_ms"], second["start_ms"], second["end_ms"]),
                         (0, 3000, 4800, 8000))
        status, headers, audio = self.request(port, "GET", f"{path}/samples/{first['id']}")
        self.assertEqual((status, headers["Content-Type"]), (200, "audio/wav"))
        with wave.open(BytesIO(audio)) as clip:
            self.assertEqual((clip.getnframes(), clip.getframerate()), (48000, 16000))
        with create_server(self.settings, self.intake, drive_feed=self.feed) as callbacks:
            t = Thread(target=callbacks.serve_forever, daemon=True)
            t.start()
            try:
                self.assertEqual(self.request(callbacks.server_port, "GET", path)[0], 404)
            finally:
                callbacks.shutdown()
                t.join(timeout=4)
        form = self.form(run_id)
        post_headers = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
        self.assertEqual(self.request(port, "GET", path, headers={"Host": "not-the-local-review.test"})[0], 403)
        self.assertEqual(self.request(port, "POST", f"{path}/confirm", data=self.encode(form),
                                      headers={**post_headers, "Origin": "https://outside.test"})[0], 403)
        self.assertEqual(self.request(port, "POST", f"{path}/confirm", data=self.encode({**form, "revision": "0" * 64}),
                                      headers=post_headers)[0], 409)
        self.assertEqual(self.request(port, "POST", f"{path}/confirm", data=self.encode(form), headers=post_headers)[0], 200)
        self.assertEqual(self.request(port, "POST", f"{path}/confirm", data=self.encode(form), headers=post_headers)[0], 200)
        self.assertEqual(self.model.payloads, [])
        with ThreadPoolExecutor(2) as pool:
            successes = list(pool.map(lambda _: self.review.extract_one(), range(2)))
        self.assertEqual(sorted(successes), [False, True])
        self.assertEqual(len(self.model.payloads), 1)
        self.assertEqual([t["speaker"] for t in self.model.payloads[0]["turns"]], [_NAME, None])
        finished = json.loads(self.request(port, "GET", path)[2])
        self.assertEqual(finished["status"], "SUCCEEDED")
        draft_file = self.settings.runtime_dir / finished["draft"]
        result = json.loads(draft_file.read_text(encoding="utf-8"))
        self.assertEqual(result["meeting_id"], run_id)
        first_item, second_item = result["action_items"]
        self.assertEqual((first_item["owner"], first_item["status"]), (_NAME, "확정"))
        self.assertEqual((second_item["owner"], second_item["status"]), (None, "확인 필요"))
        raw = json.loads((self.settings.runtime_dir / "transcripts" / run_id / "transcript.json").read_text(encoding="utf-8"))
        self.assertEqual([item["speaker"] for item in raw["segments"]], ["Speaker 1", "Speaker 2"])
        self.assertEqual(self.events(run_id)[-4:], ["SPEAKER_REVIEW_WAITING", "SPEAKER_REVIEW_CONFIRMED",
                                                   "DRAFT_EXTRACTION_STARTED", "DRAFT_EXTRACTION_SUCCEEDED"])

    def test_old_scope_and_invalid_confirmation_do_not_start_extraction(self) -> None:
        legacy = self.open()
        self.enable_review()
        self.assertEqual(self.send(self.submission(legacy)).status, 403)
        run_id = self.ready_run()
        form = self.form(run_id)
        invalid = {**form, "mapping": {"Speaker 1": _NAME, "Speaker 3": None}}
        with self.assertRaises(ExtractionError):
            self.review.confirm(run_id, self.encode(invalid))
        self.assertFalse(self.review.extract_one())
        self.assertEqual(self.model.payloads, [])

    def test_changed_transcript_after_confirmation_never_reaches_llm(self) -> None:
        run_id = self.ready_run()

        @contextmanager
        def forbidden_session() -> Iterator[None]:
            self.fail("전사가 바뀌면 모델 프로세스도 시작하면 안 된다.")
            yield

        self.review = SpeakerReview(self.review_store, self.settings.runtime_dir, self.profile, self.model,
                                    model_session=forbidden_session)
        self.review.confirm(run_id, self.encode(self.form(run_id)))
        transcript = self.settings.runtime_dir / "transcripts" / run_id / "transcript.json"
        with transcript.open("ab") as handle:
            handle.write(b"\n")
        self.assertTrue(self.review.extract_one())
        row = self.review_store.get_review(run_id)
        assert row is not None
        self.assertEqual((row.status, row.error_code), ("FAILED", "speaker_review_source_changed"))
        self.assertEqual(self.model.payloads, [])
        self.assertFalse(self.review.extract_one())

    def test_model_lifetime_is_part_of_the_confirmed_extraction(self) -> None:
        run_id = self.ready_run()
        events: list[str] = []

        @contextmanager
        def model_session() -> Iterator[None]:
            events.append("started")
            self.assertEqual(self.model.payloads, [])
            try:
                yield
            finally:
                self.assertEqual(len(self.model.payloads), 1)
                self.assertFalse((self.settings.runtime_dir / "drafts" / run_id).exists())
                events.append("stopped")

        review = SpeakerReview(self.review_store, self.settings.runtime_dir, self.profile, self.model,
                               model_session=model_session)
        self.assertFalse(review.extract_one())
        form = self.encode(self.form(run_id))
        for _ in range(2):
            review.confirm(run_id, form)
        self.assertEqual(events, [])
        self.assertTrue(review.extract_one())
        self.assertEqual(review.detail(run_id)["status"], "SUCCEEDED")
        self.assertEqual(events, ["started", "stopped"])
        self.assertFalse(review.extract_one())

    def test_start_failure_is_audited_without_model_call_or_draft(self) -> None:
        run_id = self.ready_run()

        @contextmanager
        def unavailable() -> Iterator[None]:
            raise ExtractionError("basalt_start_timeout")
            yield

        self.review = SpeakerReview(self.review_store, self.settings.runtime_dir, self.profile, self.model,
                                    model_session=unavailable)
        self.review.confirm(run_id, self.encode(self.form(run_id)))
        self.assertTrue(self.review.extract_one())
        state = self.review.detail(run_id)
        self.assertEqual((state["status"], state["error_code"], state["draft"]), ("FAILED", "basalt_start_timeout", None))
        self.assertEqual(self.model.payloads, [])
        self.assertFalse(self.review.extract_one())
        with closing(sqlite3.connect(self.review_store.path)) as connection:
            self.assertEqual(connection.execute("SELECT status, error_code FROM extraction_attempts WHERE run_id = ?",
                                                (run_id,)).fetchall(), [("FAILED", "basalt_start_timeout")])

    def test_all_unknown_can_extract_but_invalid_model_answer_is_never_saved(self) -> None:
        run_id = self.ready_run()
        form = self.form(run_id)
        form.update(attendees=[], mapping={"Speaker 1": None, "Speaker 2": None})
        self.model.failure = True
        self.review.confirm(run_id, self.encode(form))
        self.assertTrue(self.review.extract_one())
        self.assertEqual(self.model.payloads[0]["meeting"]["attendees"], [])
        self.assertTrue(all(t["speaker"] is None for t in self.model.payloads[0]["turns"]))
        self.assertFalse(self.review.extract_one())
        state = self.review.detail(run_id)
        self.assertEqual((state["status"], state["error_code"]), ("FAILED", "extract_invalid_json"))
        self.assertIsNone(state["draft"])
        self.assertFalse((self.settings.runtime_dir / "drafts" / run_id).exists())

    def test_diarization_without_word_alignment_offers_audio_but_does_not_name_unsynced_text(self) -> None:
        speech = FixtureSpeech(tuple(TranscriptSegment(None, None, None, segment.text, "chunk", (a, b))
                                     for segment, (a, b) in zip(_SEGMENTS, ((0, 4000), (4000, 8000)), strict=True)))
        run_id = self.ready_run(speech)
        state: dict = self.review.detail(run_id)
        self.assertEqual(len(state["speakers"]), 2)
        for speaker in state["speakers"]:
            self.assertIsNone(speaker["text"])
            self.assertIsNone(speaker["samples"][0]["text"])
        self.review.confirm(run_id, self.encode(self.form(run_id)))
        self.assertTrue(self.review.extract_one())
        self.assertTrue(all(turn["speaker"] is None for turn in self.model.payloads[0]["turns"]))

    def test_profile_changed_after_confirmation_is_not_substituted(self) -> None:
        run_id = self.ready_run()
        self.review.confirm(run_id, self.encode(self.form(run_id)))
        changed = self.profile.model_copy(update={"temperature": 0.5})
        review = SpeakerReview(self.review_store, self.settings.runtime_dir, changed, self.model)
        self.assertTrue(review.extract_one())
        self.assertEqual(review.detail(run_id)["error_code"], "speaker_review_profile_changed")
        self.assertEqual(self.model.payloads, [])
