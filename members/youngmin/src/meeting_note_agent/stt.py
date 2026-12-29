"""녹음 받아쓰기의 약속: 어떤 전사 서비스를 쓰든 나머지 코드는 이 파일만 안다. 서비스를 바꿀 때 고칠 곳도 여기 적는다."""
#: ──────────────────────────────────────────────────────────────────────
#: 전사 서비스를 바꾸는 법 (지금은 리턴제로, rtzr.py)
#:   1. rtzr.py 처럼 Transcriber 모양의 클래스를 파일 하나에 만든다.
#:   2. 아래 open_transcriber 에 이름 한 줄을 더하고, .env 의 STT_PROVIDER 를 그 이름으로 바꾼다.
#: Slack 문 · 접수 창 · 초안 만들기는 "[시각] 화자 1: 말" 모양의 글만 받으므로 고치지 않는다.
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Protocol

from . import config
from .registration import Refused, Unclear

_POLL_SECONDS = 5
#: 붐빌 때는 시작까지 30분이 넘게 걸릴 수 있다고 리턴제로 문서에 적혀 있어 한 시간을 기다린다.
_WAIT_SECONDS = 3600


@dataclass(frozen=True)
class Line:
    """받아쓴 말 한 토막. speaker 는 서비스가 붙인 번호나 이름표이고, 누구인지는 모른다."""

    start: float  # 녹음이 시작하고 몇 초 뒤인가
    speaker: str
    text: str


class Transcriber(Protocol):
    """전사 서비스 하나. 맡기기와 받기를 나눈 것은, 봇이 꺼져도 맡긴 번호로 이어서 받기 위해서다."""

    name: str
    model: str
    suffixes: frozenset[str]
    max_bytes: int

    def submit(self, path: Path, names: Iterable[str] = ()) -> str:
        """녹음을 맡기고 작업 번호를 돌려준다. names 는 녹음에 나올 만한 사람 이름이고, 쓰지 못하는 서비스는 무시한다."""

    def fetch(self, job: str) -> list[Line] | None:
        """결과. 아직이면 None, 할 수 없으면 Refused, 지금은 알 수 없으면 Unclear."""


def open_transcriber() -> Transcriber:
    """설정(.env)에 적힌 전사 서비스."""
    #: 함수 안에서 가져온다. rtzr 가 이 파일의 Line 을 쓰므로, 맨 위에서 서로 가져오면 돌고 돈다.
    from .rtzr import Rtzr

    makers = {"rtzr": lambda: Rtzr(config.RTZR_CLIENT_ID, config.RTZR_CLIENT_SECRET)}
    if config.STT_PROVIDER not in makers:
        raise Refused(f"모르는 전사 서비스입니다: {config.STT_PROVIDER}. 쓸 수 있는 것: {', '.join(makers)}")
    return makers[config.STT_PROVIDER]()


def problem(service: Transcriber, name: str, size: int) -> str | None:
    """이 파일을 맡길 수 없는 까닭. 맡길 수 있으면 None. 내려받기 전에도 물을 수 있게 이름과 크기만 본다."""
    if Path(name).suffix.lower() not in service.suffixes:
        return f"받을 수 없는 녹음 형식입니다. 받을 수 있는 형식: {', '.join(sorted(service.suffixes))}"
    if size == 0:
        return "녹음 파일이 비어 있습니다."
    if size > service.max_bytes:
        return f"녹음 파일이 너무 큽니다. {service.max_bytes // 1_000_000}MB 까지 받습니다."
    return None


def wait(service: Transcriber, job: str, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> list[Line]:
    """맡긴 작업이 끝날 때까지 묻는다. 한 시간이 지나면 Unclear 이고, 같은 작업 번호로 다시 물을 수 있다."""
    until = clock() + _WAIT_SECONDS
    while True:
        try:
            lines = service.fetch(job)
        except Unclear:
            #: 묻다가 한 번 끊긴 것은 실패가 아니다. 맡긴 작업은 저쪽에서 계속 돌고 있다.
            lines = None
        if lines is not None:
            return lines
        if clock() > until:
            raise Unclear("전사가 한 시간 안에 끝나지 않음")
        sleep(_POLL_SECONDS)


def to_transcript(lines: list[Line]) -> str:
    """팀 규약의 모양 `[시작 시각] 이름: 내용`. 화자는 먼저 말한 순서로 "화자 1" 부터 부른다."""
    #: "화자 1" 은 people.is_label 이 아는 모양이라, 접수 창이 이 사람이 한 말을 보여 주고 누구인지 고르게 한다.
    labels: dict[str, str] = {}
    rows = []
    for line in sorted(lines, key=lambda x: x.start):
        text = " ".join(line.text.split())
        if text:
            label = labels.setdefault(line.speaker, f"화자 {len(labels) + 1}")
            rows.append(f"[{_clock(line.start)}] {label}: {text}")
    return "\n".join(rows)


def _clock(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes:02}:{rest:02}"
