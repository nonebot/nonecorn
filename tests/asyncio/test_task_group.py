from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import TaskGroup
from hypercorn.config import Config
from hypercorn.typing import HTTPScope, Scope


@pytest.mark.asyncio
async def test_spawn_app(http_scope: HTTPScope) -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    async def _echo_app(scope: Scope, receive: Callable, send: Callable) -> None:
        while True:
            message = await receive()
            await send(message)
            if message["type"] == "http.disconnect":
                return

    app_queue: asyncio.Queue = asyncio.Queue()
    async with TaskGroup(event_loop) as task_group:
        put = await task_group.spawn_app(
            ASGIWrapper(_echo_app), Config(), http_scope, app_queue.put
        )
        await put({"type": "http.disconnect"})
        assert (await app_queue.get()) == {"type": "http.disconnect"}
        assert await app_queue.get() is None


@pytest.mark.asyncio
async def test_http_disconnect_wakes_blocked_upload(http_scope: HTTPScope) -> None:
    ready = asyncio.Event()
    received = []

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        await ready.wait()
        received.extend([await receive(), await receive()])

    async with asyncio.timeout(2), TaskGroup(asyncio.get_running_loop()) as tasks:
        put = await tasks.spawn_app(
            ASGIWrapper(app),
            Config.from_mapping(max_app_queue_size=1),
            http_scope,
            AsyncMock(),
        )
        await put({"type": "http.request", "body": b"x", "more_body": True})
        blocked = asyncio.ensure_future(
            put({"type": "http.request", "body": b"y", "more_body": True})
        )
        await asyncio.sleep(0)
        assert not blocked.done()
        await put({"type": "http.disconnect"})
        await blocked
        ready.set()
    assert received == [{"type": "http.disconnect"}, {"type": "http.disconnect"}]


@pytest.mark.asyncio
async def test_spawn_app_error(http_scope: HTTPScope) -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    async def _error_app(scope: Scope, receive: Callable, send: Callable) -> None:
        raise Exception()

    app_queue: asyncio.Queue = asyncio.Queue()
    async with TaskGroup(event_loop) as task_group:
        await task_group.spawn_app(ASGIWrapper(_error_app), Config(), http_scope, app_queue.put)
    assert (await app_queue.get()) is None
