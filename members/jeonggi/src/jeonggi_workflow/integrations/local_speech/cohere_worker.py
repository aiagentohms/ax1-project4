"""설치된 Cohere ASR v2 엔진을 별도 Python 프로세스에서 실행한다."""

from __future__ import annotations

import argparse
import json
import math
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

SAMPLE_RATE = 16_000
CHUNK_FRAMES = 28 * SAMPLE_RATE


def _timestamp_words(aligned: dict[str, Any], offset: int, frames: int) -> list[dict[str, int | str]]:
    if aligned["alignment_error"] or aligned["unaligned_words"]:
        return []
    words: list[dict[str, int | str]] = []
    start_ms = round(offset * 1000 / SAMPLE_RATE)
    end_ms = round((offset + frames) * 1000 / SAMPLE_RATE)
    for item in aligned["chunks"]:
        start, end = item["timestamp"]
        text = item["text"]
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (start, end)):
            return []
        # 스펙트로그램의 마지막 10ms 프레임이 PCM 경계를 조금 넘으면 실제 길이까지만 보존한다.
        if not (0 <= start < end <= frames / SAMPLE_RATE + 0.01) or not text.strip():
            return []
        a = round(offset * 1000 / SAMPLE_RATE + start * 1000)
        b = min(end_ms, round(offset * 1000 / SAMPLE_RATE + end * 1000))
        if not start_ms <= a < b <= end_ms:
            return []
        words.append({"start_ms": a, "end_ms": b, "text": text})
    return words


def _end_near_quiet(samples: np.ndarray) -> int:
    import numpy as np

    width = int(SAMPLE_RATE * 0.04)
    tail_start = len(samples) - 4 * SAMPLE_RATE
    blocks = samples[tail_start:].reshape(-1, width)
    energy = np.mean(np.square(blocks), axis=1)
    index = int(energy.argmin())
    # 끝 4초에 짧은 저에너지 구간이 있으면 단어 중간을 자를 가능성을 줄인다.
    if energy[index] < 0.01 ** 2:
        return tail_start + index * width + width // 2
    return len(samples)


def _transcribe(source: Path, model_path: Path, language: str | None) -> list[dict[str, Any]]:
    import numpy as np
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    if not torch.cuda.is_available():
        raise RuntimeError("asr_cuda_required")
    # https://huggingface.co/docs/transformers/installation#offline-mode
    processor = AutoProcessor.from_pretrained(str(model_path), local_files_only=True, trust_remote_code=False)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        str(model_path), local_files_only=True, trust_remote_code=False,
        dtype=torch.bfloat16, use_kernels=False, device_map={"": "cuda:0"},
    ).eval()
    if model.config.model_type != "cohere_asr_v2" or model.device.type != "cuda":
        raise RuntimeError("unexpected_asr_model")

    chunks: list[dict[str, Any]] = []
    with wave.open(str(source), "rb") as wav, torch.inference_mode():
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
            raise ValueError("asr_input_not_normalized")
        offset = 0
        while offset < wav.getnframes():
            wav.setpos(offset)
            samples = np.frombuffer(wav.readframes(CHUNK_FRAMES), dtype="<i2").astype(np.float32) / 32768.0
            if len(samples) != min(CHUNK_FRAMES, wav.getnframes() - offset):
                raise ValueError("asr_input_truncated")
            if offset + len(samples) < wav.getnframes():
                samples = samples[:_end_near_quiet(samples)]
            # https://huggingface.co/CohereLabs/cohere-transcribe-2.0
            inputs = processor.apply_transcription_request(
                [samples], language=language, transcript_mode="verbatim",
            ).to(model.device, dtype=model.dtype)
            output = model.generate(**inputs, return_alignment_logits=True)
            index = inputs.get("audio_chunk_index")
            transcript = processor.decode(output.sequences, skip_special_tokens=True, audio_chunk_index=index)
            aligned = processor.align_word_timestamps(
                transcript, output.alignment_logits, inputs["attention_mask"], language=language, audio_chunk_index=index,
            )
            item = aligned[0] if isinstance(aligned, list) else aligned
            start, end = round(offset * 1000 / SAMPLE_RATE), round((offset + len(samples)) * 1000 / SAMPLE_RATE)
            if end > start:
                chunks.append({"start_ms": start, "end_ms": end, "text": item["text"],
                               "words": _timestamp_words(item, offset, len(samples))})
            offset += len(samples)
    return chunks


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--language", required=True)
    args = parser.parse_args()
    language = None if args.language == "auto" else args.language
    chunks = _transcribe(args.input, args.model, language)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump({"chunks": chunks}, stream, ensure_ascii=False)


if __name__ == "__main__":
    main()
