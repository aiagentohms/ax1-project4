"""올린 대본 파일을 발언 목록으로 바꾼다."""

import re
from collections.abc import Collection

from hyeongu.models import Utterance

HEADING = "## 대본"  # 평가셋 대본처럼 앞에 설명이 있으면 이 제목 다음부터 읽는다
# `이름: 내용`. 앞에 [00:12]나 [U01]이 있어도 된다
LINE = re.compile(r"^(?:\[[^\]]*\]\s*)?(?P<speaker>[^:：]+)[:：]\s*(?P<text>.+)$")
MAX_BYTES = 1_000_000
TEXT_FILES = (".txt", ".md")


class TranscriptError(ValueError):
    """대본을 읽을 수 없다. 올린 사람에게 이유를 그대로 보여 준다."""


def decode(name: str, data: bytes) -> str:
    if not name.lower().endswith(TEXT_FILES):
        size = f"{len(data) / 1024:,.0f}KB"
        raise TranscriptError(
            f".txt나 .md 파일만 읽을 수 있습니다. 녹음 파일은 아직 지원하지 않습니다. (받은 크기 {size})"
        )
    if len(data) > MAX_BYTES:
        raise TranscriptError("대본 파일이 너무 큽니다. 1MB까지 올릴 수 있습니다.")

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
        if speaker not in attendees:
            raise TranscriptError(f"{number}번째 줄의 '{speaker[:30]}'이(가) 참석자에 없습니다.")

        utterances.append(Utterance(speaker, match["text"].strip()))

    if not utterances:
        raise TranscriptError("대본에 발언이 없습니다.")

    return utterances
