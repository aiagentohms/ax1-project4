"""실제 로컬 LLM의 연습 대본 출력과 판정 근거를 실행별로 남긴다."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from .integrations.llm import create_backend
from .storage.extract_audit import ExtractionAudit
from .storage.qa_history import QaRun, write_json
from .workflow.extract import run_extraction
from .workflow.extract_contract import Completion, ExtractionError, Message, ModelIdentity, ModelProfile
from .workflow.extract_input import load_extraction_input
from .workflow.extract_validation import PROMPT_VERSION, SCHEMA_VERSION


_RUNTIME = "transformers-offline-test"
_WORKER = Path(__file__).parent / "integrations/llm/local_test_worker.py"
_GROUPS = ("action_items", "decisions", "open_items")


def _captured(value: str | bytes | None) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""


class LocalTestBackend:
    def __init__(self, profile: ModelProfile, weights: Path, interpreter: Path, artifacts: Path,
                 scratch: Path, env: dict[str, str]) -> None:
        self.profile = profile
        self.weights = weights
        self.interpreter = interpreter
        self.artifacts = artifacts
        self.scratch = scratch
        self.env = env
        self.calls = 0
        self.stats: dict[str, object] = {}

    def resolve(self) -> ModelIdentity:
        if not self.interpreter.is_file() or not (self.weights / "config.json").is_file() or not any(self.weights.glob("*.safetensors")):
            raise ExtractionError("hf_test_assets_missing")
        return ModelIdentity("transformers-local", self.weights.name)

    def complete(self, identity: ModelIdentity, messages: list[Message], schema: dict) -> Completion:
        self.calls += 1
        worker_log = self.artifacts / "worker.log"
        try:
            result = subprocess.run([str(self.interpreter), "-B", str(_WORKER.resolve()), str(self.weights)],
                                    input=json.dumps({"messages": messages, "schema": schema,
                                                      "output_tokens": self.profile.output_tokens,
                                                      "context_tokens": self.profile.context_tokens}, ensure_ascii=False),
                                    capture_output=True, encoding="utf-8", errors="replace", timeout=self.profile.timeout_seconds,
                                    env=self.env, cwd=self.scratch, check=False)
        except subprocess.TimeoutExpired as error:
            worker_log.write_text(_captured(error.stderr), encoding="utf-8")
            if error.stdout:
                (self.artifacts / "worker-stdout.txt").write_text(_captured(error.stdout), encoding="utf-8", newline="")
            raise ExtractionError("hf_test_timeout") from error
        except OSError as error:
            worker_log.write_text(type(error).__name__ + "\n", encoding="utf-8")
            raise ExtractionError("hf_test_worker_launch_failed") from error
        worker_log.write_text(result.stderr, encoding="utf-8")
        if result.returncode:
            self.stats["worker_exit"] = result.returncode
            (self.artifacts / "worker-stdout.txt").write_text(result.stdout, encoding="utf-8", newline="")
            raise ExtractionError("hf_test_worker_failed")
        try:
            packet = json.loads(result.stdout)
            content = packet.pop("content")
            if not isinstance(content, str) or any(type(packet.get(key)) is not int or packet[key] < 0
                                                   for key in ("input_tokens", "output_tokens", "load_ms")) or type(packet.get("cut_off")) is not bool:
                raise ValueError("worker_completion")
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            (self.artifacts / "worker-stdout.txt").write_text(result.stdout, encoding="utf-8", newline="")
            raise ExtractionError("hf_test_invalid_worker_response") from error
        # 고치거나 잘라내지 않은 응답을 스키마 판정 전에 보관한다. 입력은 내장 합성 대본으로 제한된다.
        (self.artifacts / "raw-response.txt").write_text(content, encoding="utf-8", newline="")
        self.stats = {**packet, "rope_warning": "RoPE scaling factor" in result.stderr}
        if packet["cut_off"]:
            raise ExtractionError("hf_test_token_limit")
        return Completion(content=content, input_tokens=packet["input_tokens"], output_tokens=packet["output_tokens"], load_ms=packet["load_ms"])


def _check_result(project: Path, target: Path, log: Path, env: dict[str, str]) -> bool:
    with log.open("xb") as handle:
        try:
            result = subprocess.run([sys.executable, "-B", "shared/tools/validate.py", str(target)],
                                    stdout=handle, stderr=subprocess.STDOUT, cwd=project, env=env, timeout=20, check=False)
        except subprocess.TimeoutExpired:
            handle.write(b"\nResult validation timed out.\n")
            return False
        return result.returncode == 0


def run_local_comparison(project: Path, run: QaRun, case: str, trial: int, interpreter: Path,
                         models: list[tuple[str, Path]], env: dict[str, str]) -> tuple[int, dict[str, object]]:
    if case not in {"P1", "P2"}:
        raise ValueError("practice_transcript_only")
    practice = project / "shared/eval-set" / case
    data = load_extraction_input(practice / "input.json", practice / "script.md")
    if not data.practice or data.meeting.meeting_id != case or data.input_mode != "transcript":
        raise ValueError("practice_transcript_only")
    audit_path = run.directory / "audit.sqlite3"
    audit = ExtractionAudit(audit_path)
    rows: list[dict[str, object]] = []
    with TemporaryDirectory(prefix="jeonggi-qa-llm-") as temporary:
        scratch = Path(temporary)
        local_env = {**env, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
                     "DO_NOT_TRACK": "1", "TOKENIZERS_PARALLELISM": "false", "HF_HOME": str(scratch / "hf-home"),
                     "TORCHINDUCTOR_CACHE_DIR": str(scratch / "torch-cache"), "TMP": temporary, "TEMP": temporary, "TMPDIR": temporary}
        for alias, weights in models:
            artifacts = run.directory / "models" / alias
            artifacts.mkdir(parents=True, exist_ok=False)
            row: dict[str, object] = {"profile": alias, "model": weights.name, "common_validator": None,
                                      "inference_calls": 0, "artifacts": artifacts.relative_to(run.directory).as_posix()}
            backend = None
            try:
                profile = ModelProfile(alias=alias, runtime=_RUNTIME, model_id=weights.name, base_url="local-file",
                                       output_tokens=2048, context_tokens=16384, temperature=0.0, timeout_seconds=150.0)
                worker = LocalTestBackend(profile, weights, interpreter, artifacts, scratch, local_env)
                backend = worker
                adapter = create_backend(profile, {_RUNTIME: lambda _: worker})
                output_dir = run.directory / "outputs"
                output = run_extraction(data, profile, adapter, audit=audit, output_dir=output_dir,
                                        trial=trial, run_id=run.run_id)
                result = json.loads(output.read_text(encoding="utf-8"))
                row.update(result_path=output.relative_to(run.directory).as_posix(),
                           common_validator=_check_result(project, output, artifacts / "validator.log", env),
                           counts={key: len(result[key]) for key in _GROUPS},
                           replay_reused=(run_extraction(data, profile, adapter, audit=audit, output_dir=output_dir,
                                                         trial=trial, run_id=run.run_id) == output))
            except ExtractionError as error:
                row["error"] = error.code
            except (ValueError, OSError) as error:
                row["error"] = type(error).__name__
            finally:
                if backend is not None:
                    row.update(stats=backend.stats, inference_calls=backend.calls)
                write_json(artifacts / "attempt.json", row)
                rows.append(row)

    with closing(sqlite3.connect(audit_path)) as db:
        records = db.execute("SELECT profile, status, elapsed_ms FROM extraction_attempts ORDER BY profile").fetchall()
    audit_by_alias = {alias: (status, elapsed_ms) for alias, status, elapsed_ms in records}
    for row in rows:
        status, elapsed_ms = audit_by_alias.get(str(row["profile"]), (None, None))
        row.update(audit_status=status, pipeline_ms=elapsed_ms)
    report: dict[str, object] = {"case": case, "trial": trial, "kind": _RUNTIME, "quality_assessed": False,
                                 "input_sha256": data.input_sha256, "transcript_sha256": data.transcript_sha256,
                                 "prompt_version": PROMPT_VERSION, "schema_version": SCHEMA_VERSION,
                                 "prompt_settings": "same schema and prompt, greedy, 2048 new tokens, CUDA BF16", "models": rows}
    write_json(run.directory / "report.json", report)
    success = all(row["common_validator"] is True and row.get("replay_reused") and row["inference_calls"] == 1 for row in rows)
    return (0 if success else 2), {"case": case, "report": "report.json", "audit_db": "audit.sqlite3",
                                   "quality_assessed": False, "model_count": len(rows)}
