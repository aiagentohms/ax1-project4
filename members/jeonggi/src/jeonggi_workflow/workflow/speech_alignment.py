"""정렬된 ASR 단어와 화자 구간을 동일한 오디오 시계에서 결합한다."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict

from .speech import AsrChunk, AsrWord, SpeakerTurn, SpeechError, TranscriptSegment, valid_span


def _speaker_spans(
    duration: int, turns: tuple[SpeakerTurn, ...],
) -> dict[str, tuple[list[int], list[int]]]:
    groups: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for turn in turns:
        if not valid_span(turn.start_ms, turn.end_ms, duration) or not turn.speaker.strip():
            raise SpeechError("invalid_speaker_turn")
        groups[turn.speaker].append((turn.start_ms, turn.end_ms))
    result: dict[str, tuple[list[int], list[int]]] = {}
    for speaker, spans in groups.items():
        starts: list[int] = []
        ends: list[int] = []
        for start, end in sorted(spans):
            if ends and start <= ends[-1]:
                ends[-1] = max(ends[-1], end)
            else:
                starts.append(start)
                ends.append(end)
        result[speaker] = (starts, ends)
    return result


def _pick_speaker(word: AsrWord, spans: dict[str, tuple[list[int], list[int]]]) -> str | None:
    scores: list[tuple[int, str]] = []
    for speaker, (starts, ends) in spans.items():
        index = bisect_right(ends, word.start_ms)
        overlap = 0
        while index < len(starts) and starts[index] < word.end_ms:
            overlap += min(ends[index], word.end_ms) - max(starts[index], word.start_ms)
            index += 1
        scores.append((overlap, speaker))
    scores.sort(reverse=True)
    width = word.end_ms - word.start_ms
    # 같은 화자의 구간 합집합으로 계산하고, 경쟁 화자가 뚜렷하면 할당하지 않는다.
    if not scores or scores[0][0] * 100 < width * 55 or (len(scores) > 1 and scores[1][0] * 100 >= width * 20):
        return None
    return scores[0][1]


def _text_offsets(chunk: AsrChunk) -> list[int] | None:
    # 엔진의 구두점과 공백은 출력 원문에서 가져온다. 일부 단어만 정렬된 텍스트로 대체하지 않는다.
    positions = [match.start() for match in re.finditer(r"\S", chunk.text)]
    flat = "".join(chunk.text[pos] for pos in positions)
    offsets: list[int] = []
    cursor = 0
    previous = (chunk.start_ms, chunk.start_ms)
    for word in chunk.words:
        if (not valid_span(word.start_ms, word.end_ms, chunk.end_ms)
                or word.start_ms < previous[0] or word.end_ms < previous[1]):
            return None
        token = "".join(word.text.split())
        if not token or not flat.startswith(token, cursor):
            return None
        offsets.append(positions[cursor])
        cursor += len(token)
        previous = (word.start_ms, word.end_ms)
    return offsets if offsets and cursor == len(flat) else None


def align_transcript(
    duration_ms: int, chunks: tuple[AsrChunk, ...], turns: tuple[SpeakerTurn, ...],
) -> tuple[TranscriptSegment, ...]:
    if type(duration_ms) is not int or duration_ms <= 0:
        raise SpeechError("invalid_audio_duration")
    spans = _speaker_spans(duration_ms, turns)
    segments: list[TranscriptSegment] = []
    previous_end = 0
    for chunk in chunks:
        if not valid_span(chunk.start_ms, chunk.end_ms, duration_ms) or chunk.start_ms < previous_end:
            raise SpeechError("invalid_asr_chunk")
        previous_end = chunk.end_ms
        if not chunk.text.strip():
            continue
        offsets = _text_offsets(chunk)
        if offsets is None:
            segments.append(TranscriptSegment(None, None, None, chunk.text, "chunk", (chunk.start_ms, chunk.end_ms)))
            continue
        words = chunk.words
        labels = [_pick_speaker(word, spans) for word in words]
        first = 0
        for index in range(1, len(words) + 1):
            if index < len(words) and labels[first] == labels[index] and words[index].start_ms - words[index - 1].end_ms <= 1500:
                continue
            end = offsets[index] if index < len(words) else len(chunk.text)
            segments.append(TranscriptSegment(
                words[first].start_ms, words[index - 1].end_ms, labels[first], chunk.text[offsets[first]:end].strip(), "word",
            ))
            first = index
    if not segments:
        raise SpeechError("no_transcribed_speech")
    return tuple(segments)
