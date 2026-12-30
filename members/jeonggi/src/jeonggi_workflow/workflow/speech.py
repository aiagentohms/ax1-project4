"""로컬·API 백엔드가 공유할 전사 결과와 독립 실행 계약."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Literal, Protocol, TypeVar
from uuid import uuid4
from ..observation import measured

AUDIO_FORMATS = {".wav": "wav", ".mp3": "mp3", ".m4a": "mov", ".flac": "flac"}
MAX_AUDIO_BYTES = 512 * 1024 * 1024
T = TypeVar("T")
StageState = Literal["STARTED", "SUCCEEDED", "FAILED"]


class SpeechError(Exception):
    """입력 경로, 모델 응답이나 원문 대신 안정적인 오류 코드만 노출한다."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class AsrWord:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class AsrChunk:
    start_ms: int
    end_ms: int
    text: str
    words: tuple[AsrWord, ...] = ()


@dataclass(frozen=True, slots=True)
class SpeakerTurn:
    start_ms: int
    end_ms: int
    speaker: str


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    start_ms: int | None
    end_ms: int | None
    speaker: str | None
    text: str
    time_basis: Literal["word", "chunk"]
    source_span_ms: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class SpeakerSample:
    speaker: str
    turn_index: int | None
    start_ms: int
    end_ms: int
    audio: bytes


@dataclass(frozen=True, slots=True)
class SpeechResult:
    audio_ms: int
    segments: tuple[TranscriptSegment, ...]
    samples: tuple[SpeakerSample, ...] = ()
    speaker_labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SpeechRun:
    run_id: str
    result: SpeechResult


@dataclass(frozen=True, slots=True)
class StageEvent:
    run_id: str
    input_sha256: str
    stage: str
    state: StageState
    occurred_at: str
    model: str | None
    audio_ms: int | None
    elapsed_ms: int | None
    error_code: str | None


@dataclass(frozen=True, slots=True)
class StageTrace:
    run_id: str
    input_sha256: str
    record: Callable[[StageEvent], None]

    def step(
        self, stage: str, operation: Callable[[], T], *, model: str | None = None, audio_ms: int | None = None,
    ) -> T:
        def emit(state: StageState, elapsed_ms: int | None = None, error_code: str | None = None) -> None:
            self.record(StageEvent(
                self.run_id, self.input_sha256, stage, state, datetime.now(UTC).isoformat(timespec="milliseconds"),
                model, audio_ms, elapsed_ms, error_code,
            ))

        emit("STARTED")
        start_time = perf_counter_ns()
        try:
            with measured(self.run_id, 'hardware.' + stage):
                result = operation()
        except (Exception, KeyboardInterrupt) as error:
            code = error.code if isinstance(error, SpeechError) else (
                "interrupted" if isinstance(error, KeyboardInterrupt) else "speech_stage_failed"
            )
            emit("FAILED", (perf_counter_ns() - start_time) // 1_000_000, code)
            raise
        if isinstance(result, SpeechResult):
            audio_ms = result.audio_ms
        emit("SUCCEEDED", (perf_counter_ns() - start_time) // 1_000_000)
        return result


class SpeechBackend(Protocol):
    def produce(self, source: Path, workspace: Path, trace: StageTrace) -> SpeechResult: ...


def valid_span(start: int | None, end: int | None, duration: int) -> bool:
    return type(start) is int and type(end) is int and 0 <= start < end <= duration


def _validate_result(result: SpeechResult) -> None:
    if type(result.audio_ms) is not int or result.audio_ms <= 0 or not result.segments:
        raise SpeechError("invalid_transcript")
    previous_start = -1
    for segment in result.segments:
        if not isinstance(segment.text, str) or not segment.text.strip():
            raise SpeechError("invalid_transcript")
        if segment.time_basis == "word" and segment.start_ms is not None:
            if (not valid_span(segment.start_ms, segment.end_ms, result.audio_ms)
                    or segment.start_ms < previous_start or segment.source_span_ms is not None
                    or (segment.speaker is not None and (
                        not isinstance(segment.speaker, str) or not segment.speaker.strip()
                        or len(segment.speaker.splitlines()) != 1
                    ))):
                raise SpeechError("invalid_transcript")
            previous_start = segment.start_ms
        elif segment.time_basis == "chunk" and segment.source_span_ms is not None:
            start, end = segment.source_span_ms
            if (not valid_span(start, end, result.audio_ms) or start < previous_start
                    or any(value is not None for value in (segment.start_ms, segment.end_ms, segment.speaker))):
                raise SpeechError("invalid_transcript")
            previous_start = start
        else:
            raise SpeechError("invalid_transcript")


def _stage_input(source: Path, staged: Path) -> str:
    digest = hashlib.sha256()
    size = 0
    try:
        with source.open("rb") as data, staged.open("xb") as copy:
            while block := data.read(1024 * 1024):
                size += len(block)
                if size > MAX_AUDIO_BYTES:
                    raise SpeechError("audio_too_large")
                copy.write(block)
                digest.update(block)
    except OSError as error:
        raise SpeechError("audio_stage_failed") from error
    if size == 0:
        raise SpeechError("audio_empty")
    return digest.hexdigest()


def _format_time(ms: int | None) -> str:
    if ms is None:
        return "시각 미확인"
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{fraction:03d}"


def _write_transcript(dest: Path, run: SpeechRun) -> None:
    result = run.result
    document = json.dumps({
        "schema_version": 1, "run_id": run.run_id, "audio_ms": result.audio_ms,
        "segments": [asdict(segment) for segment in result.segments],
    }, ensure_ascii=False, indent=2) + "\n"
    text = "".join(
        f"[{_format_time(segment.start_ms)}] {segment.speaker or '화자 미확인'}: "
        f"{' '.join(segment.text.split())}\n" for segment in result.segments
    )
    try:
        dest.mkdir()
    except FileExistsError as error:
        raise SpeechError("output_exists") from error
    except OSError as error:
        raise SpeechError("output_create_failed") from error
    created: list[Path] = []
    try:
        for name, content in (("transcript.txt", text), ("transcript.json", document)):
            path = dest / name
            with path.open("x", encoding="utf-8", newline="\n") as output:
                created.append(path)
                output.write(content)
    except (OSError, UnicodeError, KeyboardInterrupt) as error:
        for path in created:
            path.unlink()
        dest.rmdir()
        if isinstance(error, KeyboardInterrupt):
            raise
        raise SpeechError("output_write_failed") from error


def run_speech(
    source: Path, dest: Path, backend: SpeechBackend, *, scratch_root: Path, record: Callable[[StageEvent], None],
    run_id: str | None = None, expected_sha256: str | None = None,
) -> SpeechRun:
    """로컬 파일을 전사한다. 승인 흐름에서는 원본 해시와 실행 ID를 이어받는다."""
    if dest.exists() or dest.is_symlink():
        raise SpeechError("output_exists")
    if not dest.parent.is_dir():
        raise SpeechError("output_parent_missing")
    if source.suffix.lower() not in AUDIO_FORMATS or not source.is_file():
        raise SpeechError("unsupported_audio_input")
    scratch_root = scratch_root.resolve()
    if scratch_root.is_relative_to(dest.resolve()):
        raise SpeechError("scratch_inside_output")
    scratch_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="speech-", dir=scratch_root) as temp:
        workspace = Path(temp)
        staged = workspace / ("source" + source.suffix.lower())
        digest = _stage_input(source, staged)
        if expected_sha256 is not None and digest != expected_sha256:
            raise SpeechError("audio_hash_mismatch")
        trace = StageTrace(run_id or uuid4().hex, digest, record)

        def process() -> SpeechResult:
            result = backend.produce(staged, workspace, trace)
            _validate_result(result)
            _write_transcript(dest, SpeechRun(trace.run_id, result))
            return result

        return SpeechRun(trace.run_id, trace.step("run", process))
