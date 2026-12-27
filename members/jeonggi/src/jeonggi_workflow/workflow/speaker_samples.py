"""동일한 로컬 PCM에서 화자 확인용 단독 발화만 짧게 자른다."""
from bisect import bisect_right
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path
import wave

from .speech import SpeakerSample, SpeakerTurn, SpeechError, TranscriptSegment

_MIN_MS = 700
_MAX_MS = 6000
_MAX_PER_LABEL = 2
_MAX_SAMPLES = 80
_SAMPLE_RATE = 16000
MAX_SAMPLE_BYTES = _MAX_MS * _SAMPLE_RATE * 2 // 1000 + 128


def _exclusive(turns: tuple[SpeakerTurn, ...]) -> list[SpeakerTurn]:
    changes: dict[int, Counter[str]] = defaultdict(Counter)
    for turn in turns:
        changes[turn.start_ms][turn.speaker] += 1
        changes[turn.end_ms][turn.speaker] -= 1
    active: Counter[str] = Counter()
    previous = 0
    spans: list[SpeakerTurn] = []
    for at, events in sorted(changes.items()):
        if at > previous and len(active) == 1:
            label = next(iter(active))
            if spans and spans[-1].speaker == label and spans[-1].end_ms == previous:
                spans[-1] = SpeakerTurn(spans[-1].start_ms, at, label)
            else:
                spans.append(SpeakerTurn(previous, at, label))
        for speaker, change in events.items():
            active[speaker] += change
            if active[speaker] == 0:
                del active[speaker]
        previous = at
    return spans


def make_samples(
    normalized: Path, turns: tuple[SpeakerTurn, ...], segments: tuple[TranscriptSegment, ...],
) -> tuple[SpeakerSample, ...]:
    spans = _exclusive(turns)
    ends = [span.end_ms for span in spans]
    choices: dict[str, list[tuple[int | None, int, int]]] = defaultdict(list)
    for index, segment in enumerate(segments):
        start, end, speaker = segment.start_ms, segment.end_ms, segment.speaker
        if segment.time_basis != "word" or start is None or end is None or speaker is None:
            continue
        cursor = bisect_right(ends, start)
        while cursor < len(spans) and spans[cursor].start_ms < end:
            span = spans[cursor]
            a, b = max(start, span.start_ms), min(end, span.end_ms)
            if span.speaker == speaker and b - a >= _MIN_MS:
                choices[speaker].append((index, a, min(b, a + _MAX_MS)))
            cursor += 1
    # 단어 정렬이 없더라도 DiariZen의 단독 구간은 들을 수 있다. 이 클립에 전사문을 추측해 붙이지 않는다.
    with_text = set(choices)
    for span in spans:
        if span.speaker not in with_text and span.end_ms - span.start_ms >= _MIN_MS:
            choices[span.speaker].append((None, span.start_ms, min(span.end_ms, span.start_ms + _MAX_MS)))
    selected = [(speaker, index, start, end) for speaker, items in choices.items()
                for index, start, end in sorted(items, key=lambda item: (item[1] - item[2], item[1]))[:_MAX_PER_LABEL]]
    if not selected:
        return ()
    try:
        result = []
        with wave.open(str(normalized), "rb") as original:
            if (original.getnchannels(), original.getsampwidth(), original.getframerate()) != (1, 2, _SAMPLE_RATE):
                raise SpeechError("speaker_sample_invalid_pcm")
            for speaker, index, start, end in selected[:_MAX_SAMPLES]:
                frame = start * _SAMPLE_RATE // 1000
                count = min(end * _SAMPLE_RATE // 1000, original.getnframes()) - frame
                if count <= 0:
                    continue
                original.setpos(frame)
                audio = original.readframes(count)
                if len(audio) != count * 2:
                    raise SpeechError("speaker_sample_invalid_pcm")
                output = BytesIO()
                with wave.open(output, "wb") as clip:
                    clip.setparams((1, 2, _SAMPLE_RATE, count, "NONE", "not compressed"))
                    clip.writeframes(audio)
                actual_end = end if count + frame == end * _SAMPLE_RATE // 1000 else (
                    (frame + count) * 1000 // _SAMPLE_RATE
                )
                if actual_end - start >= _MIN_MS:
                    result.append(SpeakerSample(speaker, index, start, actual_end, output.getvalue()))
        return tuple(result)
    except (OSError, EOFError, wave.Error) as error:
        raise SpeechError("speaker_sample_failed") from error
