"""전사본 → 선택한 모델 → 검증된 로컬 초안. 승인·게시 코드는 호출하지 않는다."""
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import uuid4

from shared.schemas.result import Metrics, ModelUse, ResultFile, RunInfo

from ..storage.extract_audit import Attempt, ExtractionAudit
from ..observation import measured, TimedSession
from .extract_contract import Completion, EvidenceNormalization, ExtractionBackend, ExtractionError, ModelProfile
from .extract_input import ExtractionInput
from .extract_validation import Draft, POSTPROCESS_VERSION, PROMPT_VERSION, SCHEMA_VERSION, messages_for, validate_draft


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _restore(attempt: Attempt, request_key: str, target: Path) -> Path:
    if attempt.request_key != request_key:
        raise ExtractionError("extract_slot_conflict")
    if attempt.status != "SUCCEEDED":
        raise ExtractionError("extract_slot_running" if attempt.status == "RUNNING" else "extract_slot_failed")
    try:
        valid = (_hash(target), _hash(target.with_name("evidence.json"))) == (attempt.result_sha256, attempt.evidence_sha256)
    except OSError:
        valid = False
    if not valid:
        raise ExtractionError("extract_output_unverified")
    return target


def _write_group(path: Path, result: ResultFile, evidence: dict, *, output_root: Path) -> tuple[str, str]:
    # 긴 테스트 이력 경로도 쓰도록 얕은 출력 루트에서 준비한 뒤 같은 볼륨에서 옮긴다.
    directory = path.parent
    try:
        directory.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".extraction-", dir=output_root) as tmp:
            staged = Path(tmp) / "result"
            staged.mkdir()
            output = staged / path.name
            refs = staged / "evidence.json"
            output.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
            refs.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            digests = (_hash(output), _hash(refs))
            if directory.exists() or directory.is_symlink():
                raise ExtractionError("extract_output_exists")
            staged.rename(directory)
        return digests
    except OSError as error:
        raise ExtractionError("extract_output_write_failed") from error


def run_extraction(
    request: ExtractionInput, profile: ModelProfile, backend: ExtractionBackend, *, audit: ExtractionAudit,
    output_dir: Path, trial: int, run_id: str | None = None,
    model_session: Callable[[], AbstractContextManager[None]] | None = None,
) -> Path:
    """동일 실행 슬롯에는 다시 추론하지 않고 확인된 결과만 재사용한다."""
    if type(trial) is not int or trial not in (1, 2, 3):
        raise ExtractionError("extract_invalid_trial")
    if run_id is None:
        digest = sha256((request.input_sha256 + request.transcript_sha256).encode("ascii")).hexdigest()
        run_id = request.source_run_id or f"eval-{digest[:32]}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", run_id) is None:
        raise ExtractionError("extract_invalid_run_id")
    output_root = output_dir.resolve()
    folder = output_root / run_id / profile.alias / f"r{trial}"
    if request.practice:
        folder = folder / "practice"
    target = folder / f"{request.meeting.meeting_id}_{request.input_mode}_r{trial}.json"
    frozen_request = json.dumps(
        [request.input_sha256, request.transcript_sha256, PROMPT_VERSION, SCHEMA_VERSION,
         profile.model_dump(mode="json"), str(target)], sort_keys=True, separators=(",", ":"),
    )
    key = sha256(frozen_request.encode("utf-8")).hexdigest()
    attempt, created = audit.claim(run_id, trial, uuid4().hex, key, request, profile, PROMPT_VERSION, SCHEMA_VERSION)
    if not created:
        return _restore(attempt, key, target)

    started = datetime.now(UTC)
    start_ns = perf_counter_ns()
    model_elapsed_ms = None
    completion: Completion | None = None
    evidence_normalization: EvidenceNormalization | None = None

    def record_normalization(details: EvidenceNormalization) -> None:
        nonlocal evidence_normalization
        evidence_normalization = details

    try:
        if folder.exists() or folder.is_symlink():
            raise ExtractionError("extract_output_exists")
        load_start_ns = perf_counter_ns()
        with TimedSession(run_id, model_session()) if model_session is not None else nullcontext():
            load_ms = (perf_counter_ns() - load_start_ns) // 1_000_000 if model_session is not None else None
            identity = backend.resolve()
            audit.record_model(attempt.attempt_id, identity)
            model_start_ns = perf_counter_ns()
            try:
                with measured(run_id, 'llm.inference'):
                    completion = backend.complete(identity, messages_for(request), Draft.model_json_schema())
                if load_ms is not None and completion.load_ms is None:
                    completion = replace(completion, load_ms=load_ms)
            finally:
                model_elapsed_ms = (perf_counter_ns() - model_start_ns) // 1_000_000
        if completion is None:
            raise ExtractionError("extract_missing_completion")
        with measured(run_id, 'llm.validate'):
            actions, decisions, open_items, references = validate_draft(
                completion.content, request, on_evidence_normalized=record_normalization,
            )
        result = ResultFile(
            meeting_id=request.meeting.meeting_id, input_mode=request.input_mode, action_items=actions,
            decisions=decisions, open_items=open_items,
            run=RunInfo(member="jeonggi", trial=trial, practice=request.practice, started_at=started,
                        finished_at=datetime.now(UTC), models=[ModelUse(step="extract", provider=identity.provider,
                            model=identity.model, version=identity.version, params=identity.parameter_size,
                            effort=completion.effective_effort)],
                        metrics=Metrics(total_seconds=(perf_counter_ns() - start_ns) / 1_000_000_000, llm_calls=1,
                                        input_tokens=completion.input_tokens, output_tokens=completion.output_tokens)),
        )
        evidence: dict[str, object] = {
            "run_id": run_id, "attempt_id": attempt.attempt_id, "source_run_id": request.source_run_id,
            "transcript_sha256": request.transcript_sha256, "profile": profile.alias, "trial": trial,
            "postprocess_version": POSTPROCESS_VERSION, "items": references,
        }
        if evidence_normalization is not None:
            evidence["evidence_id_normalization"] = evidence_normalization.model_dump(mode="json")
        artifacts = _write_group(target, result, evidence, output_root=output_root)
    except ExtractionError as error:
        audit.finish(attempt.attempt_id, (perf_counter_ns() - start_ns) // 1_000_000, model_elapsed_ms, completion,
                     error_code=error.code, evidence_diagnostics=error.evidence_diagnostics,
                     evidence_normalization=evidence_normalization)
        raise
    audit.finish(attempt.attempt_id, (perf_counter_ns() - start_ns) // 1_000_000, model_elapsed_ms, completion,
                 artifacts=artifacts, evidence_normalization=evidence_normalization)
    return target
