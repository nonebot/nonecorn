from __future__ import annotations

import asyncio
from io import BytesIO
from unittest.mock import patch

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.tcp_server import TCPServer
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.events import RawData, ZeroCopySend
from .helpers import MemoryReader, MemoryWriter
from ..helpers import assert_half_close_response, assert_http2_idle_close, echo_framework


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "shutdown", "connect"])
async def test_http2_idle_close(mode: str) -> None:
    reader, writer = MemoryReader(), MemoryWriter(http2=True)
    config = Config.from_mapping(keep_alive_timeout=10 if mode == "shutdown" else 0.1)
    server = TCPServer(
        ASGIWrapper(echo_framework),
        asyncio.get_running_loop(),
        config,
        WorkerContext(None),
        {},
        reader,  # type: ignore
        writer,  # type: ignore
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        tasks.create_task(server.run())
        try:
            await assert_http2_idle_close(mode, server.context, reader.send, writer.receive)
        finally:
            reader.close()


@pytest.mark.asyncio
async def test_completes_on_closed() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    server = TCPServer(
        ASGIWrapper(echo_framework),
        event_loop,
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        MemoryWriter(),  # type: ignore
    )
    server.reader.close()  # type: ignore
    await server.run()
    # Key is that this line is reached, rather than the above line
    # hanging.


@pytest.mark.asyncio
async def test_complets_on_half_close() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    server = TCPServer(
        ASGIWrapper(echo_framework),
        event_loop,
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        MemoryWriter(),  # type: ignore
    )
    task = event_loop.create_task(server.run())
    await server.reader.send(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")  # type: ignore
    server.reader.close()  # type: ignore
    await task
    data = bytearray()
    while part := await server.writer.receive():  # type: ignore
        data.extend(part)
    assert_half_close_response(bytes(data))


@pytest.mark.asyncio
@pytest.mark.parametrize("zero_copy", [False, True])
async def test_close_while_waiting_for_send_lock(zero_copy: bool) -> None:
    writer = MemoryWriter()
    server = TCPServer(
        ASGIWrapper(echo_framework),
        asyncio.get_running_loop(),
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        writer,  # type: ignore
    )
    event = ZeroCopySend(BytesIO(b"data")) if zero_copy else RawData(b"data")
    with patch.object(server, "zerocopysend") as sendfile, patch.object(writer, "write") as write:
        async with server.send_lock:
            task = asyncio.create_task(server.protocol_send(event))
            await asyncio.sleep(0)
            writer.close()
        await task
        write.assert_not_called()
        sendfile.assert_not_awaited()


@pytest.mark.asyncio
async def test_zero_copy_checks_for_close_after_drain() -> None:
    writer = MemoryWriter()
    server = TCPServer(
        ASGIWrapper(echo_framework),
        asyncio.get_running_loop(),
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        writer,  # type: ignore
    )
    event = ZeroCopySend(BytesIO(b"data"), offset=1, count=2)
    with patch.object(server, "zerocopysend") as sendfile:
        await server.protocol_send(event)
        sendfile.assert_awaited_once_with(event.file, 1, 2)
        with patch.object(writer, "drain", side_effect=writer.close):
            await server.protocol_send(event)
        sendfile.assert_awaited_once()
