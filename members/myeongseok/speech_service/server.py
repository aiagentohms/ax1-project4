"""전사 서버. 녹음을 받아 하나씩 처리한다.

    PUT    /jobs/{id}   녹음을 맡긴다. 같은 ID로 다시 보내도 한 번만 처리한다
                        ?voices=true면 화자마다 목소리 특징도 만든다
    GET    /jobs/{id}   상태와 결과
    DELETE /jobs/{id}   결과를 지운다
    GET    /health      모델과 GPU 이름

녹음 파일은 전사가 끝나면 지우고, 전사 내용은 메모리에만 두며 로그에 남기지 않는다.
서버가 꺼지면 작업이 사라지지만, 회의 서버가 404를 받고 다시 맡긴다.
"""

import hmac
import logging
import os
import shutil
import tempfile
import time
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request

MAX_BYTES = 500_000_000
MAX_JOBS = 20  # 받아 가지 않은 결과가 쌓이지 않게 한다
logger = logging.getLogger("uvicorn.error")


class Transcriber(Protocol):
    info: dict[str, Any]

    def transcribe(
        self, path: Path, voices: bool
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]: ...


@dataclass
class Job:
    status: str = "waiting"  # receiving, waiting, running, done, failed
    utterances: list[dict[str, Any]] = field(default_factory=list)
    voices: dict[str, Any] = field(default_factory=dict)  # model, speakers(화자 번호 → 특징)
    seconds: float | None = None
    error: str | None = None


def create_app(load: Callable[[], Transcriber], token: str) -> FastAPI:
    if not token:
        raise SystemExit("SPEECH_TOKEN이 없습니다.")

    jobs: dict[UUID, Job] = {}
    receiving: set[UUID] = set()
    worker = ThreadPoolExecutor(1)  # GPU는 한 번에 하나만 쓴다

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.state.engine = load()
        app.state.folder = Path(tempfile.mkdtemp(prefix="speech-"))
        yield
        worker.shutdown(cancel_futures=True)
        shutil.rmtree(app.state.folder, ignore_errors=True)

    def check_token(request: Request) -> None:
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "토큰이 맞지 않습니다.")

    app = FastAPI(
        lifespan=lifespan, dependencies=[Depends(check_token)], docs_url=None, openapi_url=None
    )

    def find(job_id: UUID) -> Job:
        if job_id in receiving:
            return Job("receiving")
        if job_id not in jobs:
            raise HTTPException(404, "없는 작업입니다.")
        return jobs[job_id]

    def show(job: Job) -> dict[str, Any]:
        return {**vars(job), **app.state.engine.info}

    def work(job: Job, path: Path, voices: bool) -> None:
        job.status, began = "running", time.perf_counter()
        try:
            job.utterances, job.voices = app.state.engine.transcribe(path, voices)
            job.seconds = round(time.perf_counter() - began, 2)
            job.status = "done"
        except Exception as e:
            # ValueError(AudioError)만 이유를 그대로 보여 줘도 되게 쓴 것이다
            job.error = str(e) if type(e).__name__ == "AudioError" else "전사하다가 오류가 났습니다."
            job.status = "failed"
            logger.error("전사 실패: %s", type(e).__name__)
        finally:
            path.unlink(missing_ok=True)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return app.state.engine.info

    @app.put("/jobs/{job_id}")
    async def put_job(job_id: UUID, request: Request, voices: bool = False) -> dict[str, Any]:
        if job_id in jobs:
            return show(jobs[job_id])
        if job_id in receiving:
            raise HTTPException(409, "같은 작업을 받고 있습니다.")
        if len(jobs) + len(receiving) >= MAX_JOBS and not forget_oldest(jobs):
            raise HTTPException(503, "작업이 너무 많습니다.")

        path = app.state.folder / str(job_id)
        receiving.add(job_id)
        try:
            await save(request, path)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        finally:
            receiving.discard(job_id)

        jobs[job_id] = Job()
        worker.submit(work, jobs[job_id], path, voices)

        return show(jobs[job_id])

    @app.get("/jobs/{job_id}")
    def get_job(job_id: UUID) -> dict[str, Any]:
        return show(find(job_id))

    @app.delete("/jobs/{job_id}")
    def delete_job(job_id: UUID) -> dict[str, Any]:
        if find(job_id).status in ("receiving", "waiting", "running"):
            raise HTTPException(409, "아직 처리하는 중입니다.")
        del jobs[job_id]
        return {}

    return app


async def save(request: Request, path: Path) -> None:
    size = 0
    with path.open("wb") as file:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BYTES:
                raise HTTPException(413, "녹음 파일이 너무 큽니다.")
            file.write(chunk)
    if size == 0:
        raise HTTPException(400, "녹음이 비어 있습니다.")


def forget_oldest(jobs: dict[UUID, Job]) -> bool:
    """끝났는데 받아 가지 않은 가장 오래된 결과를 버린다."""
    for job_id, job in jobs.items():
        if job.status in ("done", "failed"):
            del jobs[job_id]
            return True

    return False


if __name__ == "__main__":
    import uvicorn

    from engine import Engine

    # 다른 컴퓨터에서 쓰려면 SPEECH_HOST에 Tailscale 주소를 넣는다. 0.0.0.0은 쓰지 않는다
    uvicorn.run(
        create_app(Engine, os.environ.get("SPEECH_TOKEN", "")),
        host=os.environ.get("SPEECH_HOST", "127.0.0.1"),
        port=int(os.environ.get("SPEECH_PORT", "8100")),
        access_log=False,
    )
