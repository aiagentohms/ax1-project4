"""팀 로컬 전사 서버 어댑터. 동일 작업 ID를 사용하고 목소리 임베딩은 요청하지 않는다."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field

from .audio_config import MAX_AUDIO_BYTES
from .workflow import MEMBER


class Utterance(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    start: float = Field(ge=0, le=10800)
    end: float = Field(ge=0, le=10800)
    speaker: int = Field(ge=0, le=7, strict=True)
    text: str = Field(min_length=1, max_length=10000)


def validate_utterances(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 0 < len(value) <= 30000:
        raise ValueError("전사 발언 수가 범위를 벗어났습니다.")
    rows = [Utterance.model_validate(item).model_dump() for item in value]
    if any(item["end"] < item["start"] or "\x00" in item["text"] for item in rows):
        raise ValueError("전사 시각 또는 내용이 올바르지 않습니다.")
    if sum(len(item["text"].encode("utf-8")) for item in rows) > 500_000:
        raise ValueError("추출 가능한 전사 분량을 초과했습니다.")
    return rows


class SpeechAPI:
    def __init__(self, url: str, token: str):
        target = urlsplit(url)
        if (target.scheme != "http" or target.hostname != "127.0.0.1" or target.port != 8100
                or target.username or target.password or target.path not in {"", "/"}
                or target.query or target.fragment or not token):
            raise ValueError("전사 서버는 인증된 로컬 127.0.0.1:8100만 사용합니다.")
        self.url, self.token = url.rstrip("/"), token

    @classmethod
    def load(cls) -> "SpeechAPI":
        values = dotenv_values(MEMBER / ".env", interpolate=False)
        return cls(values.get("SPEECH_URL") or "http://127.0.0.1:8100", values.get("SPEECH_TOKEN") or "")

    def request(self, method: str, identity: str, path: Path | None = None) -> dict[str, Any]:
        identity = str(UUID(identity))
        with httpx.Client(timeout=httpx.Timeout(60, connect=5), follow_redirects=False) as client:
            headers = {"Authorization": "Bearer " + self.token}
            if path is not None:
                size = path.stat().st_size
                if not 0 < size <= MAX_AUDIO_BYTES:
                    raise ValueError("음성 파일은 500MB 이하만 지원합니다.")
                headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(size)})
                with path.open("rb") as stream:
                    response = client.request(method, self.url + "/jobs/" + identity,
                        headers=headers, content=iter(lambda: stream.read(1024 * 1024), b""))
            else:
                response = client.request(method, self.url + "/jobs/" + identity, headers=headers)
        if response.status_code == 404:
            return {"status": "missing"}
        if response.status_code == 429 or response.status_code >= 500:
            raise OSError("로컬 전사 서버 일시 오류")
        if response.status_code not in {200, 201, 202, 204}:
            raise ValueError("로컬 전사 서버 요청 실패")
        return response.json() if response.content else {}
