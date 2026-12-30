"""녹음 파일을 `시작 시각, 화자 번호, 내용` 목록으로 바꾼다. GPU가 필요하다."""

import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("USE_HUB_KERNELS", "0")  # 모델 말고 다른 코드를 더 내려받지 않게 한다
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

import numpy as np  # noqa: E402
import torch  # noqa: E402
from huggingface_hub import snapshot_download  # noqa: E402
from transformers import (  # noqa: E402
    AutoModelForAudioFrameClassification,
    AutoModelForSpeechSeq2Seq,
    AutoProcessor,
)
from transformers.audio_utils import load_audio  # noqa: E402

from voices import Embed, describe_voices, load_embedder  # noqa: E402

RATE = 16_000
BATCH = 1  # 명석 환경: 8GB 노트북 GPU에서 먼저 작은 배치로 검증한다
MAX_HOURS = 3
STT = ("CohereLabs/cohere-transcribe-2.0", "e7a14c47621a0b2f905fe22e42f601ac0e218201", "2B")
DIARIZATION = ("nvidia/Nemotron-3-Diarization", "52a432672732425e4c19765b9fec9b5810e6f4ba", "99.2M")


class AudioError(ValueError):
    """녹음을 처리할 수 없다. 올린 사람에게 이유를 그대로 보여 준다."""


class Engine:
    def __init__(self) -> None:
        began = time.perf_counter()
        stt, diarization = folder(STT), folder(DIARIZATION)
        self.stt_reader = AutoProcessor.from_pretrained(stt)
        self.stt = AutoModelForSpeechSeq2Seq.from_pretrained(
            stt, device_map="cuda", dtype=torch.bfloat16
        )
        self.diar_reader = AutoProcessor.from_pretrained(diarization)
        self.diar = AutoModelForAudioFrameClassification.from_pretrained(
            diarization, device_map="cuda"
        )
        self.embed: Embed | None = None  # 목소리 특징을 처음 달라고 할 때 불러온다
        self.info = {
            "models": [
                describe("stt", STT),
                describe("diarization", DIARIZATION),
            ],
            "device": torch.cuda.get_device_name(0),
            "load_seconds": round(time.perf_counter() - began, 1),
        }

    @torch.inference_mode()
    def transcribe(self, path: Path, voices: bool) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """발언 목록과, 원하면 화자마다의 목소리 특징."""
        audio = read_audio(path)
        turns = self.find_turns(audio)
        torch.cuda.empty_cache()
        words = self.find_words(audio)
        torch.cuda.empty_cache()

        if not words:
            raise AudioError("녹음에서 말소리를 찾지 못했습니다.")

        return join(words, turns), self.find_voices(audio, turns) if voices else {}

    def find_voices(self, audio: Any, turns: list[dict[str, float]]) -> dict[str, Any]:
        """만들지 못해도 전사 결과는 돌려준다."""
        plain = [
            {"start": float(t["Start"]), "end": float(t["End"]), "speaker": int(t["Speaker"])}
            for t in turns
        ]
        try:
            self.embed = self.embed or load_embedder()
            return describe_voices(np.asarray(audio), plain, self.embed)
        except Exception as e:
            logging.getLogger("uvicorn.error").error("목소리 특징 실패: %s", type(e).__name__)
            return {}

    def find_turns(self, audio: Any) -> list[dict[str, float]]:
        """누가 언제 말했는지. 화자는 0부터 번호로 나온다."""
        inputs = self.diar_reader(audio, sampling_rate=RATE)
        inputs = inputs.to(self.diar.device, dtype=self.diar.dtype)
        logits = self.diar(**inputs).logits

        return self.diar_reader.extract_speaker_dict(logits, inputs.attention_mask)[0]

    def find_words(self, audio: Any) -> list[tuple[float, float, str]]:
        """단어마다 시작, 끝(초)과 글자."""
        inputs = self.stt_reader.apply_transcription_request(audio, language="ko")
        frame = self.stt_reader.feature_extractor.hop_length / RATE
        words, offset = [], 0.0

        for begin in range(0, len(inputs["attention_mask"]), BATCH):
            part = slice(begin, begin + BATCH)
            mask = inputs["attention_mask"][part]
            output = self.stt.generate(
                input_features=inputs["input_features"][part].to(
                    self.stt.device, dtype=self.stt.dtype
                ),
                attention_mask=mask.to(self.stt.device),
                decoder_input_ids=inputs["decoder_input_ids"][part].to(self.stt.device),
                return_alignment_logits=True,
            )
            texts = self.stt_reader.decode(output.sequences, skip_special_tokens=True)
            rows = self.stt_reader.align_word_timestamps(
                texts, output.alignment_logits, mask, language="ko"
            )
            for row, frames in zip(rows, mask.sum(-1).tolist()):
                for word in row["chunks"]:
                    start, end = word["timestamp"]
                    words.append((offset + start, offset + end, word["text"].strip()))
                offset += frames * frame

        return words


def folder(model: tuple[str, str, str]) -> str:
    """버전을 고정해 받는다. 이미 받았으면 인터넷 없이 그 폴더를 쓴다."""
    name, revision, _ = model
    # 모델·토크나이저 데이터만 받으며 예제 오디오나 원격 Python 코드는 받지 않는다.
    allowed = ["*.json", "*.safetensors", "*.txt", "*.model", "*.tiktoken", "*.vocab", "*.merges", "*.jinja"]

    try:
        cached = snapshot_download(
            name, revision=revision, allow_patterns=allowed, local_files_only=True
        )
        if name == STT[0] and not (Path(cached) / "chat_template.jinja").exists():
            return snapshot_download(name, revision=revision, allow_patterns=allowed)
        return cached
    except FileNotFoundError:
        return snapshot_download(name, revision=revision, allow_patterns=allowed)


def describe(step: str, model: tuple[str, str, str]) -> dict[str, str]:
    name, revision, params = model

    return {
        "step": step,
        "provider": "local",
        "model": name,
        "version": revision[:7],
        "params": params,
    }


def read_audio(path: Path) -> Any:
    """ffmpeg로 16kHz 한 채널로 바꿔 읽는다."""
    with tempfile.TemporaryDirectory() as temp:
        wav = Path(temp) / "audio.wav"
        command = [
            "ffmpeg", "-nostdin", "-v", "error",
            "-protocol_whitelist", "file",  # 파일 안에 적힌 인터넷 주소를 열지 않는다
            "-i", str(path), "-vn", "-ac", "1", "-ar", str(RATE),
            "-t", str(MAX_HOURS * 3600 + 1), str(wav),
        ]  # fmt: skip
        try:
            subprocess.run(command, check=True, timeout=600, capture_output=True)
            audio = load_audio(str(wav), sampling_rate=RATE)
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            raise AudioError("녹음 파일을 읽을 수 없습니다. 다른 형식으로 저장해 주세요.") from e

    if len(audio) > MAX_HOURS * 3600 * RATE:
        raise AudioError(f"녹음이 너무 깁니다. {MAX_HOURS}시간까지 처리할 수 있습니다.")
    if len(audio) < RATE:
        raise AudioError("녹음이 1초도 안 됩니다.")

    return audio


def join(
    words: list[tuple[float, float, str]], turns: list[dict[str, float]]
) -> list[dict[str, Any]]:
    """단어에 화자를 붙이고, 같은 사람이 이어 말한 것을 한 발언으로 합친다."""
    utterances: list[dict[str, Any]] = []

    for start, end, text in words:
        speaker = who(start, end, turns)
        if utterances and utterances[-1]["speaker"] == speaker:
            utterances[-1]["text"] += f" {text}"
            utterances[-1]["end"] = end
        else:
            utterances.append({"start": start, "end": end, "speaker": speaker, "text": text})

    return [{**u, "start": round(u["start"], 2), "end": round(u["end"], 2)} for u in utterances]


def who(start: float, end: float, turns: list[dict[str, float]]) -> int:
    """가장 많이 겹치는 화자. 겹치는 사람이 없으면 가장 가까운 사람이다."""
    if not turns:  # 화자 분리가 아무도 찾지 못했다
        return 0

    turn = max(turns, key=lambda t: min(end, t["End"]) - max(start, t["Start"]))

    return int(turn["Speaker"])
