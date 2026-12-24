"""공용 대본과 로컬 전사본을 동일한 발화 목록으로 정규화한다."""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .extract_contract import ExtractionError

_SCRIPT_LINE = re.compile(r"\[(U[0-9]+)\]\s+([^:\n]+):\s*(\S.*)")
_PRACTICE = {"P1", "P2", "P3"}
_MAX_TRANSCRIPT_BYTES = 1024 * 1024


class _InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Attendee(_InputModel):
    name: str = Field(min_length=1, max_length=128)
    role: str = Field(max_length=256)


class Meeting(_InputModel):
    meeting_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    title: str = Field(max_length=256)
    date: date
    meeting_type: str = Field(max_length=256)
    attendees: list[Attendee] = Field(min_length=1, max_length=200)


class _Segment(_InputModel):
    start_ms: int | None
    end_ms: int | None
    speaker: str | None
    text: str = Field(min_length=1)
    time_basis: Literal["word", "chunk"]
    source_span_ms: tuple[int, int] | None


class _SpeechTranscript(_InputModel):
    schema_version: Literal[1]
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    audio_ms: int = Field(gt=0)
    segments: list[_Segment] = Field(min_length=1, max_length=10000)


@dataclass(frozen=True, slots=True)
class Turn:
    turn_id: str
    speaker: str | None
    text: str
    start_ms: int | None = None
    end_ms: int | None = None
    time_basis: str | None = None
    source_span_ms: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class ExtractionInput:
    meeting: Meeting
    turns: tuple[Turn, ...]
    input_mode: Literal["audio", "transcript"]
    source_run_id: str | None
    input_sha256: str
    transcript_sha256: str

    @property
    def practice(self) -> bool:
        return self.meeting.meeting_id in _PRACTICE


def _read(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError as error:
        raise ExtractionError("extract_input_unreadable") from error
    if not raw or len(raw) > limit:
        raise ExtractionError("extract_input_size")
    return raw


def _script_turns(raw: bytes) -> tuple[Turn, ...]:
    active = False
    turns = []
    for line in raw.decode("utf-8-sig").splitlines():
        line = line.strip()
        if not active:
            active = line == "## 대본"
            continue
        if line.startswith("#"):
            break
        if not line:
            continue
        match = _SCRIPT_LINE.fullmatch(line)
        if not match:
            raise ExtractionError("extract_invalid_script")
        turn_id, speaker, text = match.groups()
        turns.append(Turn(turn_id, speaker.strip(), text))
    if not turns or len({turn.turn_id for turn in turns}) != len(turns):
        raise ExtractionError("extract_invalid_script")
    return tuple(turns)


def _speech_turns(speech: _SpeechTranscript) -> tuple[Turn, ...]:
    turns = []
    for index, segment in enumerate(speech.segments, start=1):
        start, end = segment.start_ms, segment.end_ms
        span = segment.source_span_ms
        timed = start is not None and end is not None and 0 <= start < end <= speech.audio_ms
        if not segment.text.strip() or (segment.time_basis == "word" and not timed):
            raise ExtractionError("extract_invalid_transcript")
        if segment.time_basis == "chunk" and (start is not None or end is not None or segment.speaker is not None
                                             or span is None or not 0 <= span[0] < span[1] <= speech.audio_ms):
            raise ExtractionError("extract_invalid_transcript")
        turns.append(Turn(f"U{index:04d}", segment.speaker, segment.text, start, end, segment.time_basis, span))
    return tuple(turns)


def load_extraction_input(info: Path, source: Path) -> ExtractionInput:
    # 평가용 시스템에는 input.json·대본 부분·전사 산출물만 입력으로 허용한다.
    if info.name != "input.json" or source.name not in {"script.md", "transcript.json"}:
        raise ExtractionError("extract_input_kind")
    meta_raw = _read(info, 65536)
    transcript = _read(source, _MAX_TRANSCRIPT_BYTES)
    try:
        meeting = Meeting.model_validate_json(meta_raw)
        if len({person.name for person in meeting.attendees}) != len(meeting.attendees):
            raise ExtractionError("extract_duplicate_attendee")
        if source.name == "script.md":
            # 공용 검사기가 음성 평가만 허용하는 회의는 대본 평가로 내보내지 않는다.
            if meeting.meeting_id in {"M2", "M3", "P3"}:
                raise ExtractionError("extract_audio_input_required")
            turns = _script_turns(transcript)
            return ExtractionInput(meeting, turns, "transcript", None,
                                   sha256(meta_raw).hexdigest(), sha256(transcript).hexdigest())
        speech = _SpeechTranscript.model_validate_json(transcript)
        return ExtractionInput(meeting, _speech_turns(speech), "audio", speech.run_id,
                               sha256(meta_raw).hexdigest(), sha256(transcript).hexdigest())
    except (ValidationError, UnicodeError) as error:
        raise ExtractionError("extract_invalid_input") from error
