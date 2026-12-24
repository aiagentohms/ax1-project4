"""녹음에서 나눈 화자가 참석자 중 누구인지 짐작한다.

LLM은 짐작만 하고, 참석자가 아닌 이름은 코드가 거른다. 승인자는 승인 메시지에서 확인한다.
"""

import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from hyeongu.core.config import settings
from hyeongu.core.usage import as_invalid
from hyeongu.extraction.llm import ExtractionError, request
from hyeongu.models import ProposedSpeaker, ProposedSpeakers, Segment, Speaker
from shared.schemas.result import UsageItem

STEP = "speaker_mapping"
MAX_QUOTE = 80

INSTRUCTIONS = """회의 녹음을 옮긴 대본을 읽고, 화자A, 화자B 같은 표시가 참석자 중 누구인지 찾는다.

- 대본에 나온 모든 화자를 한 번씩 적는다. label은 대본의 표시와 똑같이 적는다.
- name은 참석자 명단의 이름과 똑같이 적는다.
- 자기소개, 이름을 부른 말과 그 말에 답한 사람, 맡은 일과 역할을 근거로 찾는다.
- "수현 님, 이거 해 주실 수 있어요?"라고 말한 사람은 수현이 아니다. 바로 답한 사람이 수현일 때가 많다.
- 녹음을 글로 옮기며 이름이 조금 틀릴 수 있다. 소리가 비슷한 참석자 이름이면 그 사람으로 본다.
- 한 사람이 두 화자로 나뉘었을 수 있다. 근거가 있을 때만 같은 이름을 두 번 적는다.
- 나머지를 모두 찾아 한 화자와 한 참석자만 남았으면 그 사람으로 적는다.
- 근거가 없으면 추측하지 않고 name을 null로 둔다.
"""


@dataclass(frozen=True)
class Attempt:
    """LLM 요청 한 번의 기록."""

    call: UsageItem
    error: str | None = None
    dropped: tuple[str, ...] = ()


def ask_llm(text: str, attempt: int) -> tuple[ProposedSpeakers, UsageItem]:
    return request(STEP, INSTRUCTIONS, text, ProposedSpeakers, attempt)


def find_speakers(
    attendees: Mapping[str, str], segments: Sequence[Segment]
) -> tuple[list[Speaker], list[Attempt]]:
    """화자마다 이름과 발언 한 줄. LLM이 실패하면 이름을 모르는 채로 계속한다."""
    text = build_input(attendees, segments)
    attempts: list[Attempt] = []
    names: dict[str, str] = {}

    for number in range(1, settings.max_attempts + 1):
        if number > 1:
            time.sleep(2 ** (number - 1))  # 2초, 4초

        try:
            proposed, call = ask_llm(text, number)
        except ExtractionError as e:
            attempts.append(Attempt(e.call, error=str(e)))
            if e.retryable:
                continue
            break

        names, dropped = check_names(proposed.speakers, attendees, segments)
        twice = repeated(names, attendees, segments)

        if twice:  # 한 명은 틀렸을 가능성이 크므로 다시 묻고, 끝내 같으면 비워 둔다
            names = {label: name for label, name in names.items() if name not in twice}
            error = f"같은 이름을 두 화자에 붙임: {', '.join(twice)}"
            attempts.append(Attempt(as_invalid(call), error, tuple(dropped)))
            continue

        attempts.append(Attempt(call, dropped=tuple(dropped)))
        break

    labels = dict.fromkeys(segment.label for segment in segments)

    found = [
        Speaker(label, names.get(label), quote(label, segments), lines(label, segments))
        for label in labels
    ]

    return found, attempts


def build_input(attendees: Mapping[str, str], segments: Sequence[Segment]) -> str:
    people = [f"- {name}: {role or '역할 없음'}" for name, role in attendees.items()]
    lines = [f"{segment.label}: {segment.text}" for segment in segments]

    return "\n".join(["참석자와 역할:", *people, "", "대본:", *lines])


def check_names(
    proposed: Sequence[ProposedSpeaker],
    attendees: Mapping[str, str],
    segments: Sequence[Segment],
) -> tuple[dict[str, str], list[str]]:
    """맞는 이름과, 뺀 이유. 하나가 틀려도 나머지는 쓴다."""
    labels = {segment.label for segment in segments}
    names: dict[str, str] = {}
    dropped = []

    for speaker in proposed:
        if speaker.name is None:
            continue
        if speaker.label not in labels:
            dropped.append(f"없는 화자: {speaker.label}")
        elif speaker.name not in attendees:
            dropped.append(f"{speaker.label}: 참석자가 아닌 이름 {speaker.name}")
        elif names.setdefault(speaker.label, speaker.name) != speaker.name:
            dropped.append(f"{speaker.label}: 이름을 두 개 적음")

    return names, dropped


def repeated(
    names: Mapping[str, str], attendees: Mapping[str, str], segments: Sequence[Segment]
) -> list[str]:
    """두 화자에 붙은 이름. 화자가 참석자보다 많으면 한 사람이 둘로 나뉜 것일 수 있어 그대로 둔다."""
    if len({segment.label for segment in segments}) > len(attendees):
        return []

    return [name for name, times in Counter(names.values()).items() if times > 1]


def quote(label: str, segments: Sequence[Segment]) -> str:
    """가장 긴 발언의 앞부분. 짧은 맞장구로는 누구인지 알 수 없다."""
    text = max((s.text for s in segments if s.label == label), key=len)

    return text if len(text) <= MAX_QUOTE else f"{text[:MAX_QUOTE]}…"


def lines(label: str, segments: Sequence[Segment]) -> list[int]:
    return [number for number, segment in enumerate(segments) if segment.label == label]


def write_transcript(segments: Sequence[Segment], speakers: Sequence[Speaker]) -> str:
    """팀 규약의 `[시작 시각] 이름: 내용`. 모르는 사람은 `화자C`로 둔다."""
    names = {speaker.label: speaker.name or speaker.label for speaker in speakers}

    return "\n".join(f"[{clock(s.start)}] {names[s.label]}: {s.text}" for s in segments)


def rename(transcript: str, speakers: Sequence[Speaker]) -> str:
    """write_transcript로 만든 대본의 이름을 speakers에 맞게 바꾼다. 말은 그대로다."""
    rows = transcript.split("\n")

    for speaker in speakers:
        for number in speaker.lines:
            time_and_name, text = rows[number].split(": ", 1)
            start, _ = time_and_name.split(" ", 1)
            rows[number] = f"{start} {speaker.name or speaker.label}: {text}"

    return "\n".join(rows)


def clock(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)

    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes:02}:{rest:02}"
