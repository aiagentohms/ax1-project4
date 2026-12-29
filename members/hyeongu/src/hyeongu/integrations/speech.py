"""전사 서버(speech/) 호출. 녹음을 맡기고 결과를 받을 때까지 기다린다."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

from hyeongu.core import http
from hyeongu.core.config import settings
from hyeongu.core.db import Pool
from hyeongu.core.http import ExternalError
from hyeongu.core.voices import Voices, unit
from hyeongu.models import Segment
from hyeongu.transcript import TranscriptError

POLL_SECONDS = 3.0
# 다 보낸 뒤에도 전사 서버가 느린 회선으로 받는 동안은 응답이 없다
UPLOAD_TIMEOUT = httpx.Timeout(settings.external_timeout, write=60, read=600)
MAX_UPLOADS = 3  # 전사 서버가 꺼져 작업이 사라지면 다시 맡기는 횟수


@dataclass(frozen=True)
class Recording:
    segments: list[Segment]
    models: list[dict[str, str]]  # step, provider, model, version, params
    device: str
    load_seconds: float  # 전사 서버를 켤 때 모델을 불러온 시간
    voices: Voices | None = None  # 달라고 했을 때만 있다


def require_settings() -> tuple[str, str]:
    if not settings.speech_url or not settings.speech_token:
        raise TranscriptError("녹음을 처리할 전사 서버가 설정되지 않았습니다. 대본 파일을 올려 주세요.")

    return settings.speech_url.rstrip("/"), settings.speech_token.get_secret_value()


def transcribe(
    pool: Pool | None,
    run_id: UUID | None,
    job_id: UUID,
    data: bytes,
    on_sent: Callable[[], None] = lambda: None,
    voices: bool = False,
) -> Recording:
    """녹음을 글로 옮긴다. 전에 맡긴 작업이 있으면 다시 보내지 않고 그 결과를 쓴다 (T4, T6).

    서버가 녹음을 다 받으면 on_sent를 한 번 부른다.
    """
    deadline = time.monotonic() + settings.speech_timeout
    uploads = 0
    sent = False

    try:
        while True:
            job = find_job(pool, run_id, job_id)

            if job is None:
                if uploads == MAX_UPLOADS:
                    raise TranscriptError("전사 서버가 작업을 끝내지 못했습니다.")
                # 작업 ID가 같으면 서버가 한 번만 처리하므로, 다시 보내도 안전하다
                job = upload(pool, run_id, job_id, data, voices)
                uploads += job["status"] != "receiving"

            if not sent and job["status"] != "receiving":
                sent = True
                on_sent()

            if job["status"] == "done":
                return read_recording(job)
            if job["status"] == "failed":
                raise TranscriptError(job["error"])
            if time.monotonic() > deadline:
                raise TranscriptError("전사가 너무 오래 걸려 멈췄습니다.")

            time.sleep(POLL_SECONDS)
    except ExternalError as e:
        if e.status is None:
            raise TranscriptError("전사 서버에 연결하지 못했습니다. 켜져 있는지 확인해 주세요.") from e
        raise TranscriptError(f"전사 서버가 요청을 받지 않았습니다. (HTTP {e.status})") from e


def upload(
    pool: Pool | None, run_id: UUID | None, job_id: UUID, data: bytes, voices: bool
) -> dict[str, Any]:
    """녹음을 맡긴다. 전에 보낸 것을 서버가 아직 받는 중이면 실패가 아니라 기다린다."""
    try:
        return call(pool, run_id, "PUT", job_id, data, "?voices=true" if voices else "")
    except ExternalError as e:
        if e.status == 409:
            return {"status": "receiving"}
        raise


def find_job(pool: Pool | None, run_id: UUID | None, job_id: UUID) -> dict[str, Any] | None:
    try:
        return call(pool, run_id, "GET", job_id)
    except ExternalError as e:
        if e.status == 404:
            return None
        raise


def forget(pool: Pool | None, run_id: UUID | None, job_id: UUID) -> None:
    """전사 서버에 남은 내용을 지운다. 지우지 못해도 회의는 계속 처리한다."""
    try:
        call(pool, run_id, "DELETE", job_id)
    except ExternalError:
        pass  # 이유는 감사로그에 있다. 서버를 끄면 사라진다


def call(
    pool: Pool | None,
    run_id: UUID | None,
    method: str,
    job_id: UUID,
    data: bytes | None = None,
    query: str = "",
) -> dict[str, Any]:
    url, token = require_settings()
    headers = {"Authorization": f"Bearer {token}"}

    return http.call(
        pool,
        run_id,
        method,
        f"{url}/jobs/{job_id}{query}",
        headers=headers,
        content=data,
        timeout=UPLOAD_TIMEOUT if data else None,
        write=False,  # 모든 요청이 여러 번 보내도 결과가 같다
        read=read_answer,
    )


def read_answer(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("전사 서버의 응답이 아닙니다.")

    return body


def read_recording(job: dict[str, Any]) -> Recording:
    labels: dict[int, str] = {}  # 화자 번호 → 화자A. 먼저 말한 순서로 붙인다
    segments = []

    for spoken in job["utterances"]:
        text = " ".join(spoken["text"].split())
        if text:
            label = labels.setdefault(spoken["speaker"], label_of(len(labels)))
            segments.append(Segment(spoken["start"], label, text))

    if not segments:
        raise TranscriptError("녹음에서 말소리를 찾지 못했습니다.")

    return Recording(segments, job["models"], job["device"], job["load_seconds"], read_voices(job, labels))


def read_voices(job: dict[str, Any], labels: dict[int, str]) -> Voices | None:
    """목소리 특징. 없거나 모양이 다르면 None이고, 이름은 대화로 짐작한다."""
    try:
        given = job["voices"]
        by_label = {
            labels[int(speaker)]: unit([float(value) for value in vector])
            for speaker, vector in given["speakers"].items()
            if int(speaker) in labels  # 말로 옮긴 것이 없는 화자는 대본에도 없다
        }
        return Voices(str(given["model"]), by_label) if by_label else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def label_of(order: int) -> str:
    return f"화자{chr(ord('A') + order)}" if order < 26 else f"화자{order + 1}"
