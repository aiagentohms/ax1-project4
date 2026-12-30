"""음성 입력의 명시적 활성화와 파일 한도."""

from pathlib import PurePath

from dotenv import dotenv_values

from .workflow import MEMBER

AUDIO_SUFFIXES = {".m4a", ".mp3", ".wav", ".flac", ".ogg", ".webm", ".mp4"}
MAX_AUDIO_BYTES = 500_000_000


def is_audio(name: str) -> bool:
    return PurePath(name).suffix.lower() in AUDIO_SUFFIXES


def enabled() -> bool:
    return (
        dotenv_values(MEMBER / ".env", interpolate=False).get("STT_ENABLED") or "false"
    ).lower() == "true"


def supported(name: str) -> bool:
    return PurePath(name).suffix.lower() in {".txt", ".md"} or (enabled() and is_audio(name))


def maximum(name: str) -> int:
    return MAX_AUDIO_BYTES if is_audio(name) else 5_000_000
