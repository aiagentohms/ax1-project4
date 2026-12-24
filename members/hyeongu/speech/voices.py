"""화자마다 목소리 특징(숫자 목록)을 만든다. 다른 회의에서 같은 사람인지 비교하는 데 쓴다.

여기서는 특징을 만들기만 하고 저장하지 않는다. 비교와 저장은 회의 서버가 한다.
"""

from collections.abc import Callable
from typing import Any

import numpy as np

RATE = 16_000
SHORTEST, LONGEST, CHUNKS = 3.0, 10.0, 20  # 한 화자에서 3~10초 조각을 20개까지 쓴다
LEAST = 10.0  # 고른 조각이 모두 합쳐 이보다 짧으면 특징을 만들지 않는다
MODEL = ("Wespeaker/wespeaker-voxceleb-resnet34-LM", "f0c48c298fd835726c27956a5d617bad7115627e")
FILE = "voxceleb_resnet34_LM.onnx"

Turn = dict[str, Any]  # start, end(초), speaker
Embed = Callable[[np.ndarray], np.ndarray]


def load_embedder() -> Embed:
    """작은 모델이라 CPU로 돌린다. GPU 메모리를 쓰지 않는다."""
    import onnxruntime
    import torch
    from huggingface_hub import hf_hub_download
    from torchaudio.compliance import kaldi

    name, revision = MODEL
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 4
    session = onnxruntime.InferenceSession(
        hf_hub_download(name, FILE, revision=revision), options, providers=["CPUExecutionProvider"]
    )

    def embed(clip: np.ndarray) -> np.ndarray:
        bands = kaldi.fbank(
            torch.from_numpy(clip)[None] * (1 << 15),
            num_mel_bins=80,
            sample_frequency=RATE,
            window_type="hamming",
            use_energy=False,
        )
        return session.run(["embs"], {"feats": (bands - bands.mean(0))[None].numpy()})[0][0]

    return embed


def describe_voices(audio: np.ndarray, turns: list[Turn], embed: Embed) -> dict[str, Any]:
    """화자 번호 → 특징. 혼자 말한 시간이 짧은 화자는 뺀다."""
    found = {}
    for speaker in sorted({turn["speaker"] for turn in turns}):
        parts = pick_chunks(turns, speaker)
        if total(parts) >= LEAST:
            vector = average([embed(cut(audio, part)) for part in parts])
            found[str(speaker)] = [round(float(v), 6) for v in vector]

    return {"model": f"{MODEL[0]}@{MODEL[1][:7]}", "speakers": found}


def average(vectors: list[np.ndarray]) -> np.ndarray:
    return unit(np.mean([unit(vector) for vector in vectors], axis=0))


def unit(vector: np.ndarray) -> np.ndarray:
    return vector / np.linalg.norm(vector)


def cut(audio: np.ndarray, part: tuple[float, float]) -> np.ndarray:
    return audio[int(part[0] * RATE) : int(part[1] * RATE)].astype(np.float32)


def total(parts: list[tuple[float, float]]) -> float:
    return sum(end - start for start, end in parts)


def alone_parts(turns: list[Turn], speaker: int) -> list[tuple[float, float]]:
    """다른 사람과 겹치지 않고 혼자 말한 구간."""
    others = sorted((t["start"], t["end"]) for t in turns if t["speaker"] != speaker)
    parts = []
    for turn in turns:
        if turn["speaker"] != speaker:
            continue
        begin = turn["start"]
        for start, end in others:
            if end <= begin or start >= turn["end"]:
                continue
            if start > begin:
                parts.append((begin, start))
            begin = max(begin, end)
        if begin < turn["end"]:
            parts.append((begin, turn["end"]))

    return parts


def pick_chunks(turns: list[Turn], speaker: int) -> list[tuple[float, float]]:
    """비교에 쓸 조각. 녹음 전체에서 고르게 고른다."""
    found = []
    for start, end in alone_parts(turns, speaker):
        while end - start >= SHORTEST:
            found.append((start, min(end, start + LONGEST)))
            start += LONGEST
    picked = np.linspace(0, len(found) - 1, min(CHUNKS, len(found))).round().astype(int)

    return [found[i] for i in picked]
