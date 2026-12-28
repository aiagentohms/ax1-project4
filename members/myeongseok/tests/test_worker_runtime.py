"""긴 입력 처리·오류가 승인 업무 처리를 막지 않고 종료 시 작업을 정리하는지 검사한다."""

import asyncio

from members.myeongseok.src.worker_runtime import worker_group


def test_approval_operations_continue_while_input_waits():
    async def scenario():
        entered, released, registered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_input():
            entered.set()
            await released.wait()
            return False

        async def operations():
            registered.set()
            return False

        async with worker_group({"input": slow_input, "operations": operations}):
            await asyncio.wait_for(entered.wait(), 1)
            await asyncio.wait_for(registered.wait(), 1)
            assert not released.is_set()

    asyncio.run(scenario())


def test_input_exception_keeps_other_worker_running_and_does_not_log_raw_error(caplog):
    async def scenario():
        operated = asyncio.Event()

        async def broken_input():
            raise OSError("DO_NOT_LOG_TRANSCRIPT_OR_TOKEN")

        async def operations():
            operated.set()
            return False

        async with worker_group({"input": broken_input, "operations": operations}):
            await asyncio.wait_for(operated.wait(), 1)

    asyncio.run(scenario())
    assert "OSError" in caplog.text
    assert "DO_NOT_LOG_TRANSCRIPT_OR_TOKEN" not in caplog.text


def test_shutdown_cancels_all_workers():
    async def scenario():
        started, cancelled = set(), set()
        all_started = asyncio.Event()

        def cycle(name):
            async def wait():
                started.add(name)
                if len(started) == 2:
                    all_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.add(name)
                return False

            return wait

        async with worker_group({"input": cycle("input"), "operations": cycle("operations")}):
            await asyncio.wait_for(all_started.wait(), 1)
        assert cancelled == {"input", "operations"}

    asyncio.run(scenario())
