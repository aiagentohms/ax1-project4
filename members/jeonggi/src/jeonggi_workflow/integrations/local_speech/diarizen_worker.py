"""로컬 DiariZen 컨테이너 안에서 녹음 한 건의 익명 화자 구간을 만든다."""

from __future__ import annotations

import json
import math
import sys
import wave
from collections import namedtuple
from pathlib import Path


def _prepare_torchaudio() -> None:
    import soundfile
    import torch
    import torchaudio

    # DiariZen의 pyannote 버전이 기대하는 I/O를 이 프로세스에서만 호환시킨다.
    # 입력은 호스트에서 정규화한 단일 PCM이며 기존 패키지는 수정하지 않는다.
    if not hasattr(torchaudio, "list_audio_backends"):
        setattr(torchaudio, "list_audio_backends", lambda: ["soundfile"])
    if not hasattr(torchaudio, "AudioMetaData"):
        setattr(torchaudio, "AudioMetaData", namedtuple(
            "AudioMetaData", ("sample_rate", "num_frames", "num_channels", "bits_per_sample", "encoding"),
        ))

    def info(path: str, **kwargs: object) -> object:
        audio = soundfile.info(path)
        return torchaudio.AudioMetaData(audio.samplerate, audio.frames, audio.channels, 16, "PCM_S")

    def load(path: str, frame_offset: int = 0, num_frames: int = -1, **kwargs: object) -> tuple:
        with soundfile.SoundFile(path) as audio:
            audio.seek(frame_offset)
            data = audio.read(frames=num_frames, dtype="float32", always_2d=True)
            return torch.from_numpy(data.T.copy()), audio.samplerate

    if not hasattr(torchaudio, "info"):
        setattr(torchaudio, "info", info)
    setattr(torchaudio, "load", load)


def _diarize(source: Path) -> list[dict[str, int | str]]:
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("diarizen_cuda_required")
    sys.path.insert(0, "/src")
    import pyannote

    pyannote.__path__ = ["/src/pyannote-audio/pyannote", *pyannote.__path__]
    _prepare_torchaudio()
    from diarizen.pipelines.inference import DiariZenPipeline

    with wave.open(str(source), "rb") as wav:
        duration_ms = round(wav.getnframes() * 1000 / wav.getframerate())
    # https://github.com/BUTSpeechFIT/DiariZen
    # https://huggingface.co/BUT-FIT/diarizen-wavlm-large-s80-md
    pipeline = DiariZenPipeline(Path("/assets/model"), "/assets/embedding/pytorch_model.bin")
    if next(pipeline._segmentation.model.parameters()).device.type != "cuda":
        raise RuntimeError("diarizen_model_not_on_cuda")
    annotation = pipeline(str(source))
    intervals = sorted((turn.start, turn.end, str(label)) for turn, _, label in annotation.itertracks(yield_label=True))
    labels: dict[str, str] = {}
    turns: list[dict[str, int | str]] = []
    for start, end, label in intervals:
        if not math.isfinite(start) or not math.isfinite(end):
            raise ValueError("invalid_diarizen_time")
        a, b = max(0, round(start * 1000)), min(duration_ms, round(end * 1000))
        if a < b:
            speaker = labels.setdefault(label, f"Speaker {len(labels) + 1}")
            turns.append({"start_ms": a, "end_ms": b, "speaker": speaker})
    return turns


def main() -> None:
    turns = _diarize(Path("/input.wav"))
    with Path("/out/turns.json").open("x", encoding="utf-8") as stream:
        json.dump({"turns": turns}, stream)


if __name__ == "__main__":
    main()
