"""합성 파일로 로컬 접수부터 검증된 초안 표시까지 확인한다."""
from contextlib import closing
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from test_speaker_review import FixtureLLM, FixtureSpeech

from jeonggi_workflow.local_meeting_server import private_workspace
from jeonggi_workflow.speaker_review_http import create_review_server
from jeonggi_workflow.workflow.extract_contract import ModelProfile
from jeonggi_workflow.workflow.local_meeting import LocalMeeting
from jeonggi_workflow.workflow.speech import MAX_AUDIO_BYTES, SpeechError

_AUDIO = b"synthetic-audio-fixture"


class LocalMeetingTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = private_workspace(self.root / "meeting-work")
        self.model = FixtureLLM()
        profile = ModelProfile(alias="fixture", runtime="fixture", model_id="fixture", base_url="http://127.0.0.1")
        self.meeting = LocalMeeting(self.workspace, FixtureSpeech(), profile, self.model)
        self.port = self.start_ui(intake=True)

    def start_ui(self, *, intake: bool) -> int:
        server = create_review_server(0, self.meeting.review, intake=self.meeting if intake else None)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def request(self, method: str, path: str, body: bytes | None = None, *,
                headers: dict[str, str] | None = None, port: int | None = None) -> tuple[int, bytes]:
        with closing(HTTPConnection("127.0.0.1", port or self.port, timeout=5)) as conn:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read()

    def upload(self, *, path: str = "/api/local-recordings/m4a", data: bytes = _AUDIO,
               extra: dict[str, str] | None = None) -> tuple[int, bytes]:
        return self.request("POST", path, data, headers={"Origin": f"http://127.0.0.1:{self.port}",
                            "Content-Type": "application/octet-stream", **(extra or {})})

    def test_one_input_one_run_one_confirmed_local_draft(self) -> None:
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'data-mode="local"', page)
        status, queued = self.upload()
        self.assertEqual(status, 202)
        first = json.loads(queued)
        run_id = first["run_id"]
        path = f"/api/runs/{run_id}"
        self.assertEqual(first["status"], "SPEECH_QUEUED")
        self.assertEqual(json.loads(self.upload()[1])["run_id"], run_id)
        self.assertEqual(json.loads(self.request("GET", path)[1])["status"], "SPEECH_QUEUED")
        self.assertEqual(self.request("GET", path + "/draft")[0], 404)
        self.assertFalse(self.meeting.review.extract_one())
        self.assertTrue(self.meeting.transcribe_one())
        self.assertFalse(self.meeting.transcribe_one())
        self.assertEqual(self.model.payloads, [])
        state = json.loads(self.request("GET", path)[1])
        self.assertEqual(state["status"], "WAITING")
        self.assertEqual(self.request("GET", path + "/samples/0")[0], 200)
        form = {"revision": state["revision"], "date": "2026-12-21", "title": "가상 회의",
                "attendees": [{"name": "가상검토자", "role": ""}], "mapping": {"Speaker 1": "가상검토자", "Speaker 2": None}}
        headers = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"}
        body = json.dumps(form, ensure_ascii=False).encode("utf-8")
        self.assertEqual(self.request("POST", path + "/confirm", body, headers=headers)[0], 200)
        self.assertEqual(self.request("POST", path + "/confirm", body, headers=headers)[0], 200)
        self.assertTrue(self.meeting.review.extract_one())
        self.assertFalse(self.meeting.review.extract_one())
        self.assertEqual(len(self.model.payloads), 1)
        status, result = self.request("GET", path + "/draft")
        self.assertEqual(status, 200)
        data = json.loads(result)
        self.assertEqual(data["meeting_id"], run_id)
        self.assertEqual([item["owner"] for item in data["action_items"]], ["가상검토자", None])
        self.assertTrue((self.workspace / "transcripts" / run_id / "transcript.json").is_file())
        self.assertFalse((self.workspace / "incoming" / run_id).exists())
        with closing(sqlite3.connect(self.meeting.store.path)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            events = [row[0] for row in db.execute("SELECT kind FROM local_meeting_events WHERE run_id=? ORDER BY sequence", (run_id,))]
        self.assertFalse({"slack_intake_runs", "drive_copy_jobs"} & tables)
        self.assertEqual(events, ["LOCAL_AUDIO_ACCEPTED", "LOCAL_SPEECH_STARTED", "SPEAKER_REVIEW_WAITING",
                                  "SPEAKER_REVIEW_CONFIRMED", "DRAFT_EXTRACTION_STARTED", "DRAFT_EXTRACTION_SUCCEEDED"])

    def test_upload_route_respects_boundary_and_rejects_partial_data(self) -> None:
        wrong = {"Origin": "http://other.invalid"}
        self.assertEqual(self.upload(extra=wrong)[0], 403)
        self.assertEqual(self.upload(extra={"X-Forwarded-Host": "example.invalid"})[0], 403)
        self.assertEqual(self.upload(path="/api/local-recordings/txt")[0], 404)
        self.assertEqual(self.upload(extra={"Content-Length": str(MAX_AUDIO_BYTES + 1)})[0], 413)
        self.assertEqual(self.upload(extra={"Content-Type": "application/json"})[0], 415)
        port = self.start_ui(intake=False)
        self.assertEqual(self.request("POST", "/api/local-recordings/m4a", _AUDIO, port=port,
                                     headers={"Origin": f"http://127.0.0.1:{port}"})[0], 404)
        with self.assertRaisesRegex(SpeechError, "local_audio_incomplete"):
            self.meeting.submit(".m4a", BytesIO(_AUDIO), len(_AUDIO) + 1)
        self.assertEqual(json.loads(self.request("GET", "/api/runs")[1]), [])
        self.assertEqual(list((self.workspace / "incoming").iterdir()), [])
        self.assertFalse(self.meeting.transcribe_one())

    def test_changed_staging_file_never_reaches_review(self) -> None:
        run_id = json.loads(self.upload()[1])["run_id"]
        (self.workspace / "incoming" / run_id / "source.m4a").write_bytes(b"changed")
        self.assertTrue(self.meeting.transcribe_one())
        status, body = self.request("GET", f"/api/runs/{run_id}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["error_code"], "audio_hash_mismatch")
        self.assertFalse(self.meeting.review.extract_one())
        self.assertFalse((self.workspace / "transcripts" / run_id).exists())

    def test_workspace_cannot_be_inside_git_checkout(self) -> None:
        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "저장소 밖"):
            private_workspace(repo / "private")
        self.assertFalse((repo / "private").exists())