from __future__ import annotations

import asyncio
import os
import socket
from io import BytesIO
from tempfile import TemporaryFile
from unittest.mock import AsyncMock, call, patch

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.tcp_server import TCPServer
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.events import Closed, RawData, ZeroCopySend
from hypercorn.utils import ClientDisconnectedError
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
async def test_zero_copy_short_write_and_fallback() -> None:
    loop = asyncio.get_running_loop()
    writer = MemoryWriter()
    server = TCPServer(
        ASGIWrapper(echo_framework),
        loop,
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        writer,  # type: ignore
    )
    file = BytesIO(b"abcdef")
    event = ZeroCopySend(file, offset=1, count=4)
    with patch.object(loop, "sendfile", side_effect=[2, 2]) as sendfile:
        await server.protocol_send(event)
        assert sendfile.await_args_list == [
            call(writer.transport, file, 1, 4),
            call(writer.transport, file, 3, 2),
        ]
    with patch.object(loop, "sendfile", side_effect=NotImplementedError):
        with patch.object(writer, "drain") as drain:
            await server.protocol_send(event)
            assert drain.await_count == 2
        assert await writer.receive() == b"bcde"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [True, False])
async def test_zero_copy_incomplete_transfer(cancelled: bool) -> None:
    loop = asyncio.get_running_loop()
    writer = MemoryWriter()
    server = TCPServer(
        ASGIWrapper(echo_framework),
        loop,
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        writer,  # type: ignore
    )
    server.protocol = AsyncMock()
    with patch.object(
        loop, "sendfile", side_effect=[2, asyncio.CancelledError() if cancelled else 0]
    ):
        with pytest.raises(asyncio.CancelledError if cancelled else OSError):
            await server.protocol_send(ZeroCopySend(BytesIO(b"ab"), offset=0, count=4))
    assert writer.is_closing()
    server.protocol.handle.assert_awaited_once_with(Closed())
    with patch.object(writer, "write") as write:
        await server.protocol_send(RawData(b"next response"))
        write.assert_not_called()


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


@pytest.mark.asyncio
async def test_uvloop_zero_copy_tls_fallback() -> None:
    writer = MemoryWriter(http2=True)
    server = TCPServer(
        ASGIWrapper(echo_framework),
        asyncio.get_running_loop(),
        Config(),
        WorkerContext(None),
        {},
        MemoryReader(),  # type: ignore
        writer,  # type: ignore
    )
    with (
        patch("hypercorn.asyncio.tcp_server.check_uvloop", return_value=True),
        patch("os.sendfile", create=True) as native,
    ):
        await server.protocol_send(ZeroCopySend(BytesIO(b"abcdef"), 1, 4))
    native.assert_not_called()
    assert await writer.receive() == b"bcde"


@pytest.mark.parametrize("action", ["resume", "cancel", "close"])
def test_uvloop_zero_copy(action: str) -> None:
    uvloop = pytest.importorskip("uvloop")

    async def run() -> None:
        if not hasattr(os, "sendfile"):
            pytest.skip("Requires os.sendfile")
        loop = asyncio.get_running_loop()
        context = WorkerContext(None)
        assert context.can_sendfile(False)
        assert not context.can_sendfile(True)
        sender, receiver = socket.socketpair()
        receiver.setblocking(False)
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
        reader, writer = await asyncio.open_connection(sock=sender)
        server = TCPServer(ASGIWrapper(echo_framework), loop, Config(), context, {}, reader, writer)
        server.protocol = AsyncMock()
        with receiver, TemporaryFile() as file:
            body = bytes(range(256)) * 4096
            file.write(body)
            file.flush()
            await server.protocol_send(RawData(b"header"))
            with patch("os.sendfile", wraps=os.sendfile) as native:
                event = ZeroCopySend(file, 1, len(body) - 1)
                task = asyncio.create_task(server.protocol_send(event))
                while server._writable is None and not task.done():
                    await asyncio.sleep(0)
                native.assert_called()
                assert not task.done()
                if action != "resume":
                    if action == "cancel":
                        task.cancel()
                    else:
                        await server.protocol_send(Closed())
                    with pytest.raises(
                        asyncio.CancelledError if action == "cancel" else ClientDisconnectedError
                    ):
                        await task
                    assert writer.is_closing()
                    server.protocol.handle.assert_awaited_once_with(Closed())
                else:
                    data = bytearray()
                    expected = b"header" + body[1:]
                    while len(data) < len(expected):
                        part = await loop.sock_recv(receiver, 65536)
                        assert part
                        data.extend(part)
                    await task
                    assert data == expected
                assert server._writable is None
            writer.close()
            await writer.wait_closed()

    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        runner.run(asyncio.wait_for(run(), 5))
