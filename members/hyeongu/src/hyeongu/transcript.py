"""올린 대본 파일을 발언 목록으로 바꾼다."""

import re
from collections.abc import Collection

from hyeongu.models import Utterance

HEADING = "## 대본"  # 평가셋 대본처럼 앞에 설명이 있으면 이 제목 다음부터 읽는다
# `이름: 내용`. 앞에 [00:12]나 [U01]이 있어도 된다
LINE = re.compile(r"^(?:\[[^\]]*\]\s*)?(?P<speaker>[^:：]+)[:：]\s*(?P<text>.+)$")
MAX_BYTES = 1_000_000
TEXT_FILES = (".txt", ".md")
AUDIO_FILES = (".m4a", ".mp3", ".wav", ".mp4", ".aac", ".ogg", ".flac", ".webm")
MAX_AUDIO_BYTES = 500_000_000  # 전사 서버의 제한과 같다
UNKNOWN = re.compile(r"화자[A-Z]|화자\d+")  # 녹음에서 누구인지 알아내지 못한 사람


class TranscriptError(ValueError):
    """대본을 읽을 수 없다. 올린 사람에게 이유를 그대로 보여 준다."""


def is_audio(name: str) -> bool:
    return name.lower().endswith(AUDIO_FILES)


def check_file(name: str, size: int) -> None:
    """읽을 수 있는 파일인지 내려받기 전에 본다."""
    if is_audio(name):
        if size > MAX_AUDIO_BYTES:
            raise TranscriptError("녹음 파일이 너무 큽니다. 500MB까지 올릴 수 있습니다.")
    elif not name.lower().endswith(TEXT_FILES):
        kinds = ", ".join((*TEXT_FILES, *AUDIO_FILES))
        raise TranscriptError(f"읽을 수 없는 파일입니다. 올릴 수 있는 형식: {kinds}")
    elif size > MAX_BYTES:
        raise TranscriptError("대본 파일이 너무 큽니다. 1MB까지 올릴 수 있습니다.")


def decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949"):  # 한글 Windows에서 저장한 파일은 cp949일 수 있다
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue

    raise TranscriptError("글자를 읽을 수 없습니다. UTF-8로 저장해서 다시 올려 주세요.")


def parse_transcript(text: str, attendees: Collection[str]) -> list[Utterance]:
    """형식이 다른 줄을 건너뛰면 발언이 빠진 채 추출되므로, 하나라도 있으면 멈춘다."""
    lines = text.splitlines()
    begin = lines.index(HEADING) + 1 if HEADING in lines else 0
    utterances = []

    for number, line in enumerate(lines[begin:], start=begin + 1):
        if not line.strip():
            continue
        if begin and line.startswith("## "):
            break

        match = LINE.match(line.strip())
        if match is None:
            raise TranscriptError(f"{number}번째 줄이 `이름: 내용` 형식이 아닙니다.")

        speaker = match["speaker"].strip()
        if speaker not in attendees and not UNKNOWN.fullmatch(speaker):
            raise TranscriptError(f"{number}번째 줄의 '{speaker[:30]}'이(가) 참석자에 없습니다.")

        utterances.append(Utterance(speaker, match["text"].strip()))

    if not utterances:
        raise TranscriptError("대본에 발언이 없습니다.")

    return utterances
