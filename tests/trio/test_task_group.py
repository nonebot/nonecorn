from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

import pytest
import trio
import trio.testing

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.task_group import TaskGroup
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, HTTPScope, Scope, WebsocketScope


@pytest.mark.trio
@pytest.mark.parametrize("blocked_upload", [False, True])
async def test_http_disconnect(http_scope: HTTPScope, blocked_upload: bool) -> None:
    ready = trio.Event()
    sent = trio.Event()
    received = []

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if blocked_upload:
            await ready.wait()
        received.extend([await receive(), await receive()])

    async def upload() -> None:
        await put({"type": "http.request", "body": b"y", "more_body": True})
        sent.set()

    with trio.fail_after(2):
        async with TaskGroup() as tasks:
            put = await tasks.spawn_app(
                ASGIWrapper(app), Config.from_mapping(max_app_queue_size=1), http_scope, AsyncMock()
            )
            if blocked_upload:
                await put({"type": "http.request", "body": b"x", "more_body": True})
                tasks.spawn(upload)
            await trio.testing.wait_all_tasks_blocked()
            assert not sent.is_set()
            await put({"type": "http.disconnect"})
            if blocked_upload:
                await sent.wait()
                ready.set()
    assert received == [{"type": "http.disconnect"}, {"type": "http.disconnect"}]


@pytest.mark.trio
@pytest.mark.parametrize("exit_early", [False, True])
async def test_websocket_full_queue(exit_early: bool) -> None:
    release = trio.Event()
    received = []

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        await release.wait()
        if not exit_early:
            received.extend([await receive(), await receive()])

    with trio.fail_after(2):
        async with TaskGroup() as tasks:
            put = await tasks.spawn_app(
                ASGIWrapper(app),
                Config.from_mapping(max_app_queue_size=1),
                cast(WebsocketScope, {"type": "websocket"}),
                AsyncMock(),
            )
            await put({"type": "websocket.receive", "text": "queued", "bytes": None})
            if exit_early:
                tasks.spawn(put, {"type": "websocket.receive", "text": "blocked", "bytes": None})
                await trio.testing.wait_all_tasks_blocked()
            else:
                await put({"type": "websocket.disconnect", "code": 1001, "reason": "bye"})
            release.set()
    if not exit_early:
        assert received == [
            {"type": "websocket.receive", "text": "queued", "bytes": None},
            {"type": "websocket.disconnect", "code": 1001, "reason": "bye"},
        ]


@pytest.mark.trio
async def test_repeated_disconnect_yields(http_scope: HTTPScope) -> None:
    other_ran = trio.Event()
    progress: list[bool] = []

    async def other() -> None:
        other_ran.set()

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        await receive()
        tasks.spawn(other)
        for _ in range(256):
            assert await receive() == {"type": "http.disconnect"}
        progress.append(other_ran.is_set())

    async with TaskGroup() as tasks:
        put = await tasks.spawn_app(ASGIWrapper(app), Config(), http_scope, AsyncMock())
        await put({"type": "http.disconnect"})
    assert progress == [True]
