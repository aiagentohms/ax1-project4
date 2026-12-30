"""연습 전사본과 루프백 대체 Ollama로 추출 경계를 확인한다."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

from jeonggi_workflow.extract_cli import main
from jeonggi_workflow.integrations.llm import create_backend
from jeonggi_workflow.storage.extract_audit import ExtractionAudit
from jeonggi_workflow.workflow.extract import run_extraction
from jeonggi_workflow.workflow.extract_contract import Completion, ExtractionError, Message, ModelIdentity, ModelProfile
from jeonggi_workflow.workflow.extract_input import load_extraction_input
from shared.tools.validate import check

_ROOT = Path(__file__).resolve().parents[3]
_P1 = _ROOT / "shared" / "eval-set" / "P1"
_MODELS = {"exaone": "fixture-exaone:one", "kanana": "fixture-kanana:one", "extra": "fixture-other:one"}
_ACTION = {"task": "환영 점심 식당 예약", "owner": "임준혁", "due": "2027-02-05", "status": "확정",
           "evidence_ids": ["U06"]}
_DRAFT = {"action_items": [_ACTION], "decisions": [], "open_items": []}


@contextmanager
def _ollama():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def send_json(self, obj: dict[str, object], status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/api/tags":
                self.send_json({"models": catalog})
            else:
                self.send_json({}, 404)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/show":
                self.send_json({"details": {"format": "gguf", "parameter_size": "1B"}, "capabilities": ["completion"]})
            elif self.path == "/api/chat":
                calls.append(body)
                self.send_json({"model": response.get("model") or body["model"], "done": True,
                                "done_reason": response.get("done_reason", "stop"), "prompt_eval_count": 100,
                                "eval_count": 22, "load_duration": 3_000_000,
                                "message": {"role": "assistant", "content": response["content"]}})
            else:
                self.send_json({}, 404)

    catalog = [{"model": name, "name": name, "size": 1024, "digest": sha256(name.encode()).hexdigest(),
                "details": {"format": "gguf"}} for name in _MODELS.values()]
    calls = []
    response = {"content": json.dumps(_DRAFT, ensure_ascii=False)}
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls, response, catalog
        finally:
            server.shutdown()
            worker.join(timeout=3)


class ExtractCliTest(unittest.TestCase):
    def setUp(self) -> None:
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.profiles = self.root / "profiles.toml"
        self.db = self.root / "state.sqlite3"
        self.output = self.root / "outputs"
        self.transcript = self.root / "script.md"
        self.transcript.write_text(_P1.joinpath("script.md").read_text(encoding="utf-8") +
                                   "\n## 참조 문서\nPROMPT_MUST_NOT_INCLUDE_FOOTER\n", encoding="utf-8")

    def configure(self, base: str, *, override: str = "", extra: str = "") -> None:
        blocks = []
        for alias, model in _MODELS.items():
            name = override if alias == "exaone" and override else model
            blocks.append(f'[profiles.{alias}]\nruntime="ollama"\nmodel_id="{name}"\nbase_url="{base}"\n'
                          + (extra if alias == "exaone" else ""))
        self.profiles.write_text("\n".join(blocks), encoding="utf-8")

    def run_cli(self, alias: str = "exaone", trial: int = 1, run_id: str = "test-comparison") -> tuple[int, str, str]:
        before = StringIO()
        errors = StringIO()
        with redirect_stdout(before), redirect_stderr(errors):
            result = main(["--profile-file", str(self.profiles), "--llm", alias, "--input", str(_P1 / "input.json"),
                           "--transcript", str(self.transcript), "--run-id", run_id, "--trial", str(trial),
                           "--output-dir", str(self.output), "--audit-db", str(self.db)])
        return result, before.getvalue(), errors.getvalue()

    def read_success(self, alias: str = "exaone", trial: int = 1, run_id: str = "test-comparison") -> tuple[Path, dict]:
        code, output, errors = self.run_cli(alias, trial, run_id)
        self.assertEqual(code, 0, errors)
        path = Path(output.strip())
        return path, json.loads(path.read_text(encoding="utf-8"))

    def test_model_profiles_share_prompt_schema_and_allow_new_model(self) -> None:
        with _ollama() as (url, calls, _, _):
            self.configure(url)
            outputs = [self.read_success(alias) for alias in _MODELS]
            self.assertEqual([row["model"] for row in calls], list(_MODELS.values()))
            self.assertEqual(len({path for path, _ in outputs}), len(_MODELS))
            for request in calls:
                self.assertEqual(request["messages"], calls[0]["messages"])
                self.assertEqual(request["format"], calls[0]["format"])
                self.assertNotIn("tools", request)
                self.assertIs(request["stream"], False)
            self.assertNotIn("PROMPT_MUST_NOT_INCLUDE_FOOTER", json.dumps(calls[0]["messages"]))
            for alias, (path, result) in zip(_MODELS, outputs):
                self.assertEqual(result["run"]["models"][0]["model"], _MODELS[alias])
                self.assertEqual(result["run"]["metrics"]["input_tokens"], 100)
                self.assertIn("식당 예약은 제가", result["action_items"][0]["evidence"])
                self.assertTrue(check(path))

    def test_system_policy_preserves_action_eligibility_and_scope(self) -> None:
        with _ollama() as (url, calls, _, _):
            self.configure(url)
            self.read_success()
            system, user = calls[0]["messages"]
        self.assertEqual((system["role"], user["role"]), ("system", "user"))
        self.assertIn("실행에 합의한 일은 담당자가 미정이어도 action_items에 넣는다.", system["content"])
        self.assertIn("본인이 조건부로 맡겠다고 한 일도 action_items에 넣고 확인 필요로 둔다.", system["content"])
        self.assertIn("같은 할 일의 담당자·기한 미정은 별도 미결이 아니다.", system["content"])
        self.assertIn("빠지면 수행 결과가 달라지는 범위·옵션·수량·형식·전달 대상", system["content"])
        self.assertIn("구체적인 대상·옵션을 task에 풀어 쓴다.", system["content"])
        self.assertIn("그 결과를 보고 결정할 별개의 선택은 open_items에 남긴다.", system["content"])
        self.assertIn("앞에서 언급한 전체 대상으로 업무 범위를 넓히지 않는다.", system["content"])
        with closing(sqlite3.connect(self.db)) as db:
            versions = db.execute("SELECT prompt_version, schema_version FROM extraction_attempts").fetchone()
        self.assertEqual(versions, ("ko-extract-v5", "extract-evidence-v1"))

    def test_replay_reuses_slot_and_new_trial_creates_result(self) -> None:
        with _ollama() as (url, calls, _, _):
            self.configure(url)
            path, _ = self.read_success()
            self.assertEqual(path, self.read_success()[0])
            self.assertEqual(len(calls), 1)
            self.configure(url, extra="temperature=0.4\n")
            code, output, error = self.run_cli()
            self.assertNotEqual(code, 0)
            self.assertFalse(output)
            self.assertIn("extract_slot_conflict", error)
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(path, self.read_success(trial=2)[0])
            self.assertEqual(len(calls), 2)

    def test_invalid_output_has_no_artifact_and_no_retry(self) -> None:
        with _ollama() as (url, calls, response, _):
            self.configure(url)
            response["content"] = json.dumps({**_DRAFT, "action_items": [{**_ACTION, "evidence_ids": ["U99"]}]})
            code, output, error = self.run_cli()
            self.assertNotEqual(code, 0)
            self.assertFalse(output)
            self.assertIn("extract_invalid_evidence", error)
            self.assertFalse(list(self.output.rglob("*.json")))
            self.assertNotEqual(self.run_cli()[0], 0)
            self.assertEqual(len(calls), 1)
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute("SELECT status, input_tokens, error_code FROM extraction_attempts").fetchall(),
                                 [("FAILED", 100, "extract_invalid_evidence")])

    def test_failed_attempt_records_evidence_locations_without_model_content(self) -> None:
        with _ollama() as (url, calls, response, _):
            self.configure(url)
            unsupported = "U997654321000"
            secret_marker = "응답본문은 보존하지 않음"
            response["content"] = json.dumps({
                "action_items": [{**_ACTION, "task": secret_marker, "evidence_ids": ["U06", "U06"]}],
                "decisions": [{"text": secret_marker, "evidence_ids": ["U06", unsupported]}],
                "open_items": [{"text": secret_marker, "evidence_ids": [unsupported, unsupported]}],
            }, ensure_ascii=False)
            self.assertIn("extract_invalid_evidence", self.run_cli()[2])
            self.assertIn("extract_slot_failed", self.run_cli()[2])
            self.assertEqual(len(calls), 1)
            self.assertFalse(list(self.output.rglob("*.json")))
        with closing(sqlite3.connect(self.db)) as db:
            (details,) = db.execute("""SELECT d.details FROM extraction_evidence_diagnostics d
                                        JOIN extraction_attempts a USING (attempt_id)
                                        WHERE a.trial=1 AND a.status='FAILED'""").fetchone()
        self.assertNotIn(secret_marker, details)
        self.assertNotIn(unsupported, details)
        self.assertNotIn('"U06"', details)
        self.assertEqual(json.loads(details), {"duplicate_refs": 2, "unknown_refs": 3, "invalid_items": 3, "items": [
            {"group": "action_items", "item_number": 1, "duplicate_positions": [2], "unknown_positions": []},
            {"group": "decisions", "item_number": 1, "duplicate_positions": [], "unknown_positions": [2]},
            {"group": "open_items", "item_number": 1, "duplicate_positions": [2], "unknown_positions": [1, 2]},
        ]})

    def test_corrupted_result_does_not_restart_inference(self) -> None:
        with _ollama() as (url, calls, _, _):
            self.configure(url)
            path, _ = self.read_success()
            path.with_name("evidence.json").write_text("{}", encoding="utf-8")
            self.assertIn("extract_output_unverified", self.run_cli()[2])
            self.assertEqual(len(calls), 1)

    def test_new_runtime_and_competing_workers_share_one_claim(self) -> None:
        started, release = Event(), Event()
        calls = []

        class AnotherAdapter:
            def resolve(self) -> ModelIdentity:
                return ModelIdentity("local", "custom-runner:variant", "fixture-revision")

            def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion:
                calls.append(identity.model)
                started.set()
                if not release.wait(3):
                    raise ExtractionError("test_worker_timeout")
                return Completion(json.dumps(_DRAFT))

        profile = ModelProfile(alias="extra", runtime="fixture", model_id="custom-runner:variant",
                               base_url="http://127.0.0.1:54321")
        adapter = create_backend(profile, {"fixture": lambda _: AnotherAdapter()})
        data = load_extraction_input(_P1 / "input.json", self.transcript)
        audit = ExtractionAudit(self.db)

        def execute() -> Path:
            return run_extraction(data, profile, adapter, audit=audit, output_dir=self.output, trial=1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(execute)
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaisesRegex(ExtractionError, "extract_slot_running"):
                    execute()
            finally:
                release.set()
            self.assertEqual(work.result(timeout=3), execute())
        self.assertEqual(calls, ["custom-runner:variant"])

    def test_invalid_json_and_response_truncation_fail_closed(self) -> None:
        with _ollama() as (url, calls, response, _):
            self.configure(url)
            response["content"] = "```json\n{}\n```"
            self.assertIn("extract_invalid_json", self.run_cli(run_id="bad-json")[2])
            response["content"] = f"```json\n{json.dumps(_DRAFT, ensure_ascii=False)}\n```"
            response["done_reason"] = "length"
            self.assertIn("ollama_incomplete_response", self.run_cli(run_id="truncated")[2])
            self.assertEqual(len(calls), 2)
            self.assertFalse(list(self.output.rglob("*.json")))

    def test_one_complete_json_fence_preserves_draft(self) -> None:
        body = json.dumps(_DRAFT, ensure_ascii=False)
        with _ollama() as (url, calls, response, _):
            self.configure(url)
            bare_path, bare = self.read_success(run_id="bare-json")
            response["content"] = f"\r\n```json\r\n{body}\r\n```\r\n"
            wrapped_path, wrapped = self.read_success(run_id="wrapped-json")
            for key in ("action_items", "decisions", "open_items"):
                self.assertEqual(wrapped[key], bare[key])
            bare_evidence, wrapped_evidence = (
                json.loads(path.with_name("evidence.json").read_text(encoding="utf-8"))
                for path in (bare_path, wrapped_path)
            )
            self.assertEqual(wrapped_evidence["items"], bare_evidence["items"])
            self.assertTrue(check(wrapped_path))
            self.assertEqual(len(calls), 2)

    def test_wrappers_do_not_relax_validation(self) -> None:
        body = json.dumps(_DRAFT, ensure_ascii=False)
        fence = f"```json\n{body}\n```"
        bad_evidence = json.dumps({**_DRAFT, "action_items": [{**_ACTION, "evidence_ids": ["U99"]}]})
        extra_field = json.dumps({**_DRAFT, "summary": "추가 설명"}, ensure_ascii=False)
        cases = (
            ("leading-prose", f"결과입니다.\n{fence}", "extract_invalid_json"),
            ("trailing-prose", f"{fence}\n이상입니다.", "extract_invalid_json"),
            ("missing-close", f"```json\n{body}\n", "extract_invalid_json"),
            ("multiple-fences", f"{fence}\n{fence}", "extract_invalid_json"),
            ("duplicate-key", f'```json\n{{"action_items":[],{body[1:]}\n```', "extract_invalid_json"),
            ("invalid-body", f"```json\n{body[:-1]}\n```", "extract_invalid_json"),
            ("extra-field", f"```json\n{extra_field}\n```", "extract_invalid_json"),
            ("invalid-evidence", f"```json\n{bad_evidence}\n```", "extract_invalid_evidence"),
        )
        with _ollama() as (url, calls, response, _):
            self.configure(url)
            for run_id, raw, expected in cases:
                with self.subTest(run_id=run_id):
                    response["content"] = raw
                    code, output, error = self.run_cli(run_id=run_id)
                    self.assertNotEqual(code, 0)
                    self.assertFalse(output)
                    self.assertIn(expected, error)
            self.assertEqual(len(calls), len(cases))
            self.assertFalse(list(self.output.rglob("*.json")))

    def test_unavailable_or_cloud_profile_does_not_fall_back(self) -> None:
        with _ollama() as (url, calls, _, catalog):
            self.configure(url, override="not-installed:one")
            self.assertIn("ollama_model_unavailable", self.run_cli(run_id="not-installed")[2])
            catalog[0]["remote_host"] = "https://ollama.com"
            self.configure(url)
            self.assertIn("ollama_model_not_local", self.run_cli(run_id="cloud-catalog")[2])
            self.configure("https://example.invalid")
            self.assertIn("ollama_loopback_required", self.run_cli(run_id="not-local")[2])
            self.assertEqual(calls, [])

    def test_unlisted_from_output_owner_is_rejected(self) -> None:
        with _ollama() as (url, _, response, _):
            self.configure(url)
            response["content"] = json.dumps({**_DRAFT, "action_items": [{**_ACTION, "owner": "Speaker 1"}]})
            self.assertIn("extract_invalid_owner", self.run_cli()[2])
            self.assertFalse(list(self.output.rglob("*.json")))

    def test_audio_timing_is_taken_from_segment_not_model(self) -> None:
        with _ollama() as (url, _, response, _):
            self.configure(url)
            self.transcript = self.root / "transcript.json"
            self.transcript.write_text(json.dumps({"schema_version": 1, "run_id": "1" * 32, "audio_ms": 2000,
                "segments": [{"start_ms": 300, "end_ms": 900, "speaker": "Speaker 1", "time_basis": "word",
                              "text": "예약은 임준혁 님이 맡기로 했어요.", "source_span_ms": None}]}, ensure_ascii=False),
                encoding="utf-8")
            response["content"] = json.dumps({**_DRAFT, "action_items": [{**_ACTION, "evidence_ids": ["U0001"]}]})
            path, payload = self.read_success()
            self.assertEqual(payload["input_mode"], "audio")
            evidence = json.loads(path.with_name("evidence.json").read_text(encoding="utf-8"))
            self.assertEqual(evidence["source_run_id"], "1" * 32)
            turn = evidence["items"][0]["turns"][0]
            self.assertEqual((turn["speaker"], turn["start_ms"], turn["end_ms"]), ("Speaker 1", 300, 900))


if __name__ == "__main__":
    unittest.main()
