"""입력 처리와 승인된 업무 처리를 독립 실행하고 오류는 비밀값 없이 기록한다."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

Cycle = Callable[[], Awaitable[bool]]
logger = logging.getLogger("dispatch.worker")


async def worker_loop(name: str, cycle: Cycle) -> None:
    last_logged = float("-inf")
    while True:
        try:
            processed = await cycle()
        except Exception as exc:
            # 예외 본문·스택·입력·키를 기록하지 않고, 반복 오류 로그는 1분 간격으로 제한한다.
            now = time.monotonic()
            if now - last_logged >= 60:
                logger.warning("운영 작업 오류: worker=%s kind=%s", name, type(exc).__name__)
                last_logged = now
            processed = False
        await asyncio.sleep(0.1 if processed else 1.0)


@asynccontextmanager
async def worker_group(cycles: Mapping[str, Cycle]) -> AsyncIterator[None]:
    tasks = [
        asyncio.create_task(worker_loop(name, cycle), name="dispatch-" + name)
        for name, cycle in cycles.items()
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
