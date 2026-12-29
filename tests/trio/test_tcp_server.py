from __future__ import annotations

import socket
from typing import cast

import pytest
import trio

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.trio.run import worker_serve
from hypercorn.trio.tcp_server import TCPServer
from hypercorn.trio.worker_context import WorkerContext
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
    server_stream.socket = MockSocket()
    config = Config.from_mapping(keep_alive_timeout=10 if mode == "shutdown" else 0.1)
    server = TCPServer(
        ASGIWrapper(echo_framework),
        config,
        WorkerContext(None),
        {},
        cast("trio.SSLStream[trio.SocketStream]", server_stream),
    )
    with trio.fail_after(2):
        async with trio.open_nursery() as nursery:
            nursery.start_soon(server.run)
            await assert_http2_idle_close(
                mode, server.context, client_stream.send_all, client_stream.receive_some
            )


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
