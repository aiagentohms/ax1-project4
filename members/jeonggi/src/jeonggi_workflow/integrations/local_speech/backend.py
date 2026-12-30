"""전사와 화자 분리에 동일한 PCM을 전달하고 엔진 경계를 검증한다."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ...workflow.speech import (
    AUDIO_FORMATS, AsrChunk, AsrWord, SpeakerTurn, SpeechError, SpeechResult, StageTrace, valid_span,
)
from ...workflow.speech_alignment import align_transcript
from ...workflow.speaker_samples import make_samples

SAMPLE_RATE = 16_000
MAX_AUDIO_SECONDS = 7200
MAX_WORKER_JSON = 64 * 1024 * 1024
COHERE_MODEL = "CohereLabs/cohere-transcribe-2.0"
DIARIZEN_MODEL = "BUT-FIT/diarizen-wavlm-large-s80-md"
_WORKERS = Path(__file__).resolve().parent
_HOST_ENV_KEYS = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
    "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMDATA", "COMSPEC",
    "LD_LIBRARY_PATH", "CUDA_PATH", "CUDA_HOME",
}
_OFFLINE = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}


@dataclass(frozen=True, slots=True)
class LocalSpeechConfig:
    cohere_python: Path
    cohere_model: Path
    diarizen_root: Path
    diarizen_image: str
    ffmpeg: str = "ffmpeg"
    docker: str = "docker"
    language: str = "auto"
    model_timeout: int = 900

    def validate(self) -> None:
        if not self.cohere_python.is_file() or not (self.cohere_model / "config.json").is_file():
            raise SpeechError("cohere_setup_missing")
        assets = self.diarizen_root
        if not all((assets / name).is_file() for name in (
            "src/diarizen/pipelines/inference.py", "model/config.toml", "model/pytorch_model.bin",
            "embedding/pytorch_model.bin",
        )) or not (assets / "src/pyannote-audio/pyannote").is_dir():
            raise SpeechError("diarizen_setup_missing")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}", self.diarizen_image):
            raise SpeechError("invalid_diarizen_image")
        if not re.fullmatch(r"(?:auto|[a-z]{2})", self.language):
            raise SpeechError("invalid_asr_language")
        if type(self.model_timeout) is not int or not 1 <= self.model_timeout <= 7200:
            raise SpeechError("invalid_model_timeout")
        if not shutil.which(self.ffmpeg):
            raise SpeechError("ffmpeg_missing")
        if not shutil.which(self.docker):
            raise SpeechError("docker_missing")


def _exec(
    args: list[str], stage: str, timeout: int, workdir: Path, *, capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _HOST_ENV_KEYS}
    env.update(_OFFLINE)
    # Windows의 TorchInductor 기본값은 사용자 이름을 조회한다. 격리 실행은 자체 캐시 경로를 사용한다.
    env.update(HF_HOME=str(workdir / "hf-cache"), TORCH_HOME=str(workdir / "torch-cache"),
               TORCHINDUCTOR_CACHE_DIR=str(workdir / "inductor-cache"))
    try:
        completed = subprocess.run(
            args, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise SpeechError(f"{stage}_timeout") from error
    except OSError as error:
        raise SpeechError(f"{stage}_start_failed") from error
    if completed.returncode:
        raise SpeechError(f"{stage}_failed")
    return completed


def _rows(path: Path, key: str, stage: str) -> list[dict]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_WORKER_JSON:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data[key]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        raise SpeechError(f"invalid_{stage}_output") from error
    return rows


def _read_asr(path: Path, duration_ms: int) -> tuple[AsrChunk, ...]:
    chunks: list[AsrChunk] = []
    previous_end = 0
    try:
        for row in _rows(path, "chunks", "asr"):
            start, end, text, words = row["start_ms"], row["end_ms"], row["text"], row["words"]
            if (not valid_span(start, end, duration_ms) or start < previous_end
                    or not isinstance(text, str) or not isinstance(words, list)):
                raise ValueError
            parsed_words: list[AsrWord] = []
            for word in words:
                a, b, token = word["start_ms"], word["end_ms"], word["text"]
                if not valid_span(a, b, end) or a < start or not isinstance(token, str) or not token.strip():
                    raise ValueError
                parsed_words.append(AsrWord(a, b, token))
            chunks.append(AsrChunk(start, end, text, tuple(parsed_words)))
            previous_end = end
    except (KeyError, TypeError, ValueError) as error:
        raise SpeechError("invalid_asr_output") from error
    if not any(chunk.text.strip() for chunk in chunks):
        raise SpeechError("no_transcribed_speech")
    return tuple(chunks)


def _read_turns(path: Path, duration_ms: int) -> tuple[SpeakerTurn, ...]:
    turns: list[SpeakerTurn] = []
    try:
        for row in _rows(path, "turns", "diarize"):
            start, end, speaker = row["start_ms"], row["end_ms"], row["speaker"]
            if (not valid_span(start, end, duration_ms) or not isinstance(speaker, str)
                    or not re.fullmatch(r"Speaker [1-9][0-9]*", speaker)):
                raise ValueError
            turns.append(SpeakerTurn(start, end, speaker))
    except (KeyError, TypeError, ValueError) as error:
        raise SpeechError("invalid_diarize_output") from error
    if not turns:
        raise SpeechError("no_speaker_turns")
    return tuple(turns)


def _mount(source: Path, target: str, *, writable: bool = False) -> str:
    # https://docs.docker.com/engine/storage/bind-mounts/
    path = source.resolve().as_posix()
    if any(char in path for char in ',"\r\n'):
        raise SpeechError("unsupported_docker_mount_path")
    return f"type=bind,source={path},target={target}" + ("" if writable else ",readonly")


class LocalSpeechBackend:
    def __init__(self, config: LocalSpeechConfig, *, review_samples: bool = False) -> None:
        self.config = config
        self._review_samples = review_samples

    def _prepare(self, source: Path, normalized: Path) -> int:
        # 로컬 파일 한 건의 오디오 스트림만 읽는다. https://ffmpeg.org/ffmpeg-protocols.html
        _exec([
            self.config.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-xerror",
            "-protocol_whitelist", "file", "-f", AUDIO_FORMATS[source.suffix.lower()], "-i", str(source),
            "-map", "0:a:0", "-map_metadata", "-1", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-c:a", "pcm_s16le", "-t", str(MAX_AUDIO_SECONDS + 1), str(normalized),
        ], "audio_prepare", 180, normalized.parent)
        try:
            with wave.open(str(normalized), "rb") as wav:
                frames = wav.getnframes()
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
                    raise SpeechError("invalid_normalized_audio")
        except (OSError, wave.Error, EOFError) as error:
            raise SpeechError("invalid_normalized_audio") from error
        if frames > MAX_AUDIO_SECONDS * SAMPLE_RATE:
            raise SpeechError("audio_duration_limit")
        duration = round(frames * 1000 / SAMPLE_RATE)
        if duration <= 0:
            raise SpeechError("audio_empty")
        return duration

    def _transcribe(self, normalized: Path, workspace: Path, duration_ms: int) -> tuple[AsrChunk, ...]:
        output = workspace / "asr.json"
        _exec([
            str(self.config.cohere_python.resolve()), "-I", "-B", str(_WORKERS / "cohere_worker.py"),
            "--input", str(normalized), "--model", str(self.config.cohere_model.resolve()),
            "--output", str(output), "--language", self.config.language,
        ], "asr", self.config.model_timeout, workspace)
        return _read_asr(output, duration_ms)

    def _diarize(self, normalized: Path, workspace: Path, duration_ms: int) -> tuple[SpeakerTurn, ...]:
        # 원격 Docker context를 상속하지 않고 확인한 로컬 이미지 ID로 실행한다.
        host = "npipe:////./pipe/dockerDesktopLinuxEngine" if os.name == "nt" else "unix:///var/run/docker.sock"
        base = [self.config.docker, "--host", host, "--config", str(workspace)]
        inspected = _exec([*base, "image", "inspect", "--format", "{{.Id}}", self.config.diarizen_image],
                          "diarizen_image", 15, workspace, capture=True)
        image = (inspected.stdout or "").strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise SpeechError("invalid_diarizen_image_id")
        assets = self.config.diarizen_root
        output = workspace / "diarization"
        output.mkdir()
        name = f"jeonggi-speech-{uuid4().hex}"
        # https://docs.docker.com/reference/cli/docker/container/run/
        command = [
            *base, "run", "--rm", "--name", name, "--pull=never", "--network=none", "--gpus", "all",
            "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m", "--entrypoint", "python3",
            "--env", "XDG_CACHE_HOME=/tmp/cache", "--env", "HF_HOME=/tmp/hf", "--env", "TORCH_HOME=/tmp/torch",
        ]
        for key, value in _OFFLINE.items():
            command.extend(("--env", f"{key}={value}"))
        for path, target in (
            (_WORKERS / "diarizen_worker.py", "/worker.py"), (normalized, "/input.wav"),
            (assets / "src", "/src"), (assets / "model", "/assets/model"),
            (assets / "embedding", "/assets/embedding"),
        ):
            command.extend(("--mount", _mount(path, target)))
        command.extend(("--mount", _mount(output, "/out", writable=True), image, "-I", "-B", "/worker.py"))
        try:
            _exec(command, "diarize", self.config.model_timeout, workspace)
        except (SpeechError, KeyboardInterrupt):
            # 실패 시 이 호출의 컨테이너만 정리한다. 이미 --rm 처리됐다면 추가 작업은 없다.
            try:
                _exec([*base, "rm", "-f", name], "diarize_cleanup", 15, workspace)
            except SpeechError:
                pass
            raise
        return _read_turns(output / "turns.json", duration_ms)

    def produce(self, source: Path, workspace: Path, trace: StageTrace) -> SpeechResult:
        normalized = workspace / "normalized.wav"
        audio_ms = trace.step("preprocess", lambda: self._prepare(source, normalized))
        chunks = trace.step("asr", lambda: self._transcribe(normalized, workspace, audio_ms),
                            model=COHERE_MODEL, audio_ms=audio_ms)
        turns = trace.step("diarize", lambda: self._diarize(normalized, workspace, audio_ms),
                           model=DIARIZEN_MODEL, audio_ms=audio_ms)
        segments = trace.step("align", lambda: align_transcript(audio_ms, chunks, turns), audio_ms=audio_ms)
        samples = trace.step("speaker_samples", lambda: make_samples(normalized, turns, segments),
                             audio_ms=audio_ms) if self._review_samples else ()
        labels = tuple(dict.fromkeys(turn.speaker for turn in turns)) if self._review_samples else ()
        return SpeechResult(audio_ms, segments, samples, labels)
