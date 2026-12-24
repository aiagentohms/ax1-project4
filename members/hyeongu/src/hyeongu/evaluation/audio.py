"""평가에서 녹음을 대본으로 바꾼다. DB와 Slack은 쓰지 않는다."""

import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from hyeongu.evaluation.loader import load_attendees
from hyeongu.extraction.speakers import find_speakers, write_transcript
from hyeongu.integrations import speech
from hyeongu.integrations.speech import Recording
from hyeongu.transcript import check_file, is_audio
from shared.schemas.result import UsageItem


@dataclass(frozen=True)
class Heard:
    transcript: str
    recording: Recording
    calls: list[UsageItem]  # 이름 붙이기의 LLM 요청
    seconds: float  # 전사, 화자 분리, 이름 붙이기에 걸린 시간


def hear(meeting_id: str, path: Path) -> Heard:
    if not is_audio(path.name):
        raise ValueError(f"녹음 파일이 아닙니다: {path.name}")
    check_file(path.name, path.stat().st_size)

    began = time.perf_counter()
    job_id = uuid4()  # 회차마다 새로 전사한다
    recording = speech.transcribe(None, None, job_id, path.read_bytes())
    speakers, attempts = find_speakers(load_attendees(meeting_id), recording.segments)
    seconds = time.perf_counter() - began
    speech.forget(None, None, job_id)

    return Heard(
        write_transcript(recording.segments, speakers),
        recording,
        [attempt.call for attempt in attempts],
        seconds,
    )


def find_recording(folder: Path, meeting_id: str) -> Path:
    """폴더에서 `M1.m4a`처럼 이름이 회의 ID인 녹음 하나."""
    found = [p for p in folder.iterdir() if p.stem == meeting_id and is_audio(p.name)]

    if len(found) != 1:
        raise ValueError(f"{folder}에 {meeting_id} 녹음이 {len(found)}개 있습니다. 하나여야 합니다.")

    return found[0]
