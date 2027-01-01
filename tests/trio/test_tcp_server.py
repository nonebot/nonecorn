from __future__ import annotations

import errno
import os
import socket
import ssl
from tempfile import TemporaryFile
from typing import cast
from unittest.mock import AsyncMock, call, patch

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config, Sockets
from hypercorn.events import Closed, ZeroCopySend
from hypercorn.trio.run import worker_serve
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
from hypercorn.utils import ClientDisconnectedError
from ..helpers import (
    assert_half_close_response,
    assert_http2_idle_close,
    echo_framework,
    MockSocket,
    STREAM_REQUESTS,
    streaming_framework,
)


@pytest.mark.trio
@pytest.mark.parametrize("mode", ["timeout", "shutdown", "connect"])
async def test_http2_idle_close(mode: str) -> None:
    client_stream, server_stream = trio.testing.memory_stream_pair()
    server_stream = cast("trio.SSLStream[trio.SocketStream]", server_stream)
    server_stream.socket = MockSocket()
    config = Config.from_mapping(keep_alive_timeout=10 if mode == "shutdown" else 0.1)
    server = TCPServer(
        ASGIWrapper(echo_framework),
        config,
        WorkerContext(None),
        {},
        server_stream,
    )
    with trio.fail_after(2):
        async with trio.open_nursery() as nursery:
            nursery.start_soon(server.run)
            await assert_http2_idle_close(
                mode, server.context, client_stream.send_all, client_stream.receive_some
            )


@pytest.mark.trio
async def test_prebound_quic_rejects_client_auth_before_startup() -> None:
    app = AsyncMock()
    config = Config.from_mapping(verify_mode=ssl.CERT_OPTIONAL)
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        with pytest.raises(ValueError, match="HTTP/3 .*CERT_OPTIONAL"):
            await worker_serve(app, config, sockets=Sockets([], [], [sock]))
    app.assert_not_awaited()


@pytest.mark.trio
@pytest.mark.parametrize("kind", ["sse", "ws"])
async def test_shutdown_with_blocked_writer(kind: str) -> None:
    config = Config.from_mapping(bind=["127.0.0.1:0"], graceful_timeout=0.1)
    sockets = config.create_sockets()
    listener = sockets.insecure_sockets[0]
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
    listener.listen(config.backlog)
    address = listener.getsockname()
    ready = trio.Event()
    stop = trio.Event()
    done = trio.Event()

    async def shutdown() -> None:
        ready.set()
        await stop.wait()

    async def serve() -> None:
        await worker_serve(
            ASGIWrapper(streaming_framework), config, sockets=sockets, shutdown_trigger=shutdown
        )
        done.set()

    async with trio.open_nursery() as nursery:
        nursery.start_soon(serve)
        with trio.fail_after(5):
            await ready.wait()
            async with await trio.open_tcp_stream(*address) as client:
                await client.send_all(STREAM_REQUESTS[kind])
                headers = bytearray()
                while b"\r\n\r\n" not in headers:
                    data = await client.receive_some(1024)
                    assert data
                    headers.extend(data)
                assert headers.startswith(b"HTTP/1.1 101" if kind == "ws" else b"HTTP/1.1 200")
                start = trio.current_time()
                stop.set()
                with trio.fail_after(2):
                    await done.wait()
                assert trio.current_time() - start >= config.graceful_timeout * 0.9


@pytest.mark.trio
async def test_complets_on_half_close(nursery: trio._core._run.Nursery) -> None:
    client_stream, server_stream = trio.testing.memory_stream_pair()
    server_stream = cast("trio.SSLStream[trio.SocketStream]", server_stream)
    server_stream.socket = MockSocket()
    server = TCPServer(
        ASGIWrapper(echo_framework), Config(), WorkerContext(None), {}, server_stream
    )
    nursery.start_soon(server.run)
    await client_stream.send_all(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n")
    await client_stream.send_eof()
    data = bytearray()
    while part := await client_stream.receive_some(1024):
        data.extend(part)
    assert_half_close_response(bytes(data))


@pytest.mark.trio
async def test_zero_copy_short_write_and_fallback() -> None:
    context = WorkerContext(None)
    assert context.can_sendfile(False) == hasattr(os, "sendfile")
    assert not context.can_sendfile(True)
    sender, receiver = trio.socket.socketpair()
    async with trio.SocketStream(sender) as stream, trio.SocketStream(receiver) as client:
        server = TCPServer(ASGIWrapper(echo_framework), Config(), context, {}, stream)
        with TemporaryFile() as file, trio.fail_after(2):
            file.write(b"abcdef")
            file.flush()
            errors = [BlockingIOError(), 2, OSError(errno.EINVAL, "unsupported")]
            with (
                patch("os.sendfile", create=True, side_effect=errors) as native,
                patch.object(stream, "wait_send_all_might_not_block") as wait_writable,
            ):
                await server.protocol_send(ZeroCopySend(file, 1, 4))
            wait_writable.assert_awaited_once()
            assert native.call_args_list == [
                call(sender.fileno(), file.fileno(), 1, 4),
                call(sender.fileno(), file.fileno(), 1, 4),
                call(sender.fileno(), file.fileno(), 3, 2),
            ]
            assert await client.receive_some(10) == b"de"


@pytest.mark.trio
@pytest.mark.parametrize("action", ["cancel", "reset", "eof"])
async def test_zero_copy_incomplete_transfer(action: str) -> None:
    sender, receiver = trio.socket.socketpair()
    async with trio.SocketStream(sender) as stream, trio.SocketStream(receiver) as client:
        server = TCPServer(ASGIWrapper(echo_framework), Config(), WorkerContext(None), {}, stream)
        server.protocol = AsyncMock()
        with TemporaryFile() as file, trio.fail_after(2):
            event = ZeroCopySend(file, offset=0, count=4)
            if action == "cancel":
                with (
                    patch("os.sendfile", create=True, side_effect=BlockingIOError),
                    patch.object(stream, "wait_send_all_might_not_block", trio.sleep_forever),
                    trio.move_on_after(0.05) as scope,
                ):
                    await server.protocol_send(event)
                assert scope.cancelled_caught
            elif action == "reset":
                with (
                    patch("os.sendfile", create=True, side_effect=BrokenPipeError),
                    pytest.raises(ClientDisconnectedError),
                ):
                    await server.protocol_send(event)
                server.protocol.handle.assert_awaited_once_with(Closed())
            else:
                with (
                    patch("os.sendfile", create=True, return_value=0),
                    pytest.raises(OSError, match="Unexpected EOF"),
                ):
                    await server.protocol_send(event)
                server.protocol.handle.assert_awaited_once_with(Closed())
            assert await client.receive_some(10) == b""
