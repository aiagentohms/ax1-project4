"""녹음에서 화자마다 말한 대목을 몇 군데 잘라, 들어 보고 누구인지 알 수 있는 짧은 소리 파일로 만든다. Slack 을 모른다."""
#: 자르고 바꾸는 일은 맥에 처음부터 있는 afconvert 와 파이썬의 wave 로 한다. 새로 설치할 것이 없다.
#: 확인한 문서: 터미널의 afconvert -h, https://docs.python.org/3/library/wave.html
from __future__ import annotations

import subprocess
import tempfile
import wave
from itertools import groupby
from pathlib import Path

from .transcript import Utterance

#: 한 사람에 세 대목, 한 대목에 4초까지. 한 군데만 자르면 전사 서비스가 두 사람을 한 화자로 묶은 것을 알아챌 수 없다.
_PIECES, _SECONDS = 3, 4
#: 이보다 짧은 대목은 앞뒤 사람의 말이 섞이기 쉬워, 긴 대목이 하나도 없을 때만 쓴다.
_CLEAR = 3
#: 대목 사이에 넣는 조용한 시간(초).
_PAUSE = 0.4
#: 큰 녹음을 바꾸는 데 걸리는 시간의 한도(초).
_TIMEOUT = 300


def _seconds(clock: str) -> int:
    """`02:05` 나 `1:02:05` 를 초로."""
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total


def pick(utterances: list[Utterance]) -> dict[str, list[tuple[float, float]]]:
    """화자마다 잘라 낼 곳: [(시작 초, 길이 초), …]. 시각이 적히지 않은 글이면 비어 있다."""
    timed = [(_seconds(u["time"]), u) for u in utterances if "time" in u]
    #: 끝난 때는 전사본에 없다. 다음 말이 시작한 때까지로 본다. 마지막 말은 글자 수로 어림한다 (1초에 다섯 글자쯤).
    ends = [start for start, _ in timed[1:]] + [start + max(len(u["text"]) / 5, 1) for start, u in timed[-1:]]
    said = sorted(((u["speaker"], start, end - start, len(u["text"])) for (start, u), end in zip(timed, ends)), key=lambda x: x[0])
    chosen = {}
    for speaker, rows in groupby(said, key=lambda x: x[0]):
        rows = list(rows)
        #: 다음 말까지 길어도 말은 짧고 나머지는 조용할 수 있다. 그래서 글자 수로 어림한 시간과 견줘 작은 쪽을 본다.
        size = lambda row: min(row[2], row[3] / 5)
        clear = [r for r in rows if size(r) >= _CLEAR] or [max(rows, key=size)]
        #: 회의의 앞 · 가운데 · 뒤로 나눠 한 군데씩 고른다.
        parts = min(_PIECES, len(clear))
        best = [max(clear[len(clear) * n // parts:len(clear) * (n + 1) // parts], key=size) for n in range(parts)]
        #: 전사본의 시각은 1초 아래를 버린 값이라, 그 1초에는 앞 사람의 말끝이 남아 있을 수 있다. 넉넉한 대목은 1초 뒤부터 자른다.
        skip = [1 if length >= _CLEAR else 0 for _, _, length, _ in best]
        chosen[speaker] = [(start + s, max(min(length - s, _SECONDS), 1)) for (_, start, length, _), s in zip(best, skip)]
    return chosen


def cut(path: Path, utterances: list[Utterance]) -> dict[str, bytes]:
    """화자마다 고른 대목을 이어 붙인 소리(.m4a). 자를 수 없으면 OSError · subprocess 의 오류 · wave.Error."""
    clips = {}
    with tempfile.TemporaryDirectory() as folder:
        whole, piece, small = (Path(folder) / name for name in ("whole.wav", "piece.wav", "small.m4a"))
        #: 어떤 형식이든 먼저 사람 목소리에 넉넉한 WAV 로 풀어 놓으면, 몇 초부터 몇 초까지를 그대로 떼어 낼 수 있다.
        # ponytail: 녹음 전체를 푼다. 한 시간에 115MB 쯤이고 자르고 나면 지운다. 긴 녹음이 잦아지면 필요한 곳만 여는 ffmpeg 로 바꾼다.
        _convert(path, whole, "-f", "WAVE", "-d", "LEI16@16000", "-c", "1")
        with wave.open(str(whole)) as source:
            rate = source.getframerate()
            pause = bytes(int(rate * _PAUSE) * source.getsampwidth())
            for speaker, places in pick(utterances).items():
                sounds = []
                for start, length in places:
                    source.setpos(min(int(start * rate), source.getnframes()))
                    sounds.append(source.readframes(int(length * rate)))
                with wave.open(str(piece), "wb") as target:
                    target.setparams(source.getparams())
                    target.writeframes(pause.join(sounds))
                _convert(piece, small, "-f", "m4af", "-d", "aac")
                clips[speaker] = small.read_bytes()
    return clips


def _convert(source: Path, target: Path, *form: str) -> None:
    subprocess.run(["afconvert", *form, str(source), str(target)], check=True, capture_output=True, timeout=_TIMEOUT)
