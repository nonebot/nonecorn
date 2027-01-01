from __future__ import annotations

import asyncio
import socket
import ssl
from unittest.mock import AsyncMock

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.run import worker_serve
from hypercorn.asyncio.udp_server import UDPServer
from hypercorn.config import Config, Sockets
from ..helpers import sanity_framework, STREAM_REQUESTS, streaming_framework


@pytest.mark.asyncio
async def test_prebound_quic_rejects_client_auth_before_startup() -> None:
    app = AsyncMock()
    config = Config.from_mapping(verify_mode=ssl.CERT_REQUIRED)
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        with pytest.raises(ValueError, match="HTTP/3 .*CERT_REQUIRED"):
            await worker_serve(app, config, sockets=Sockets([], [], [sock]))
    app.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sse", "ws"])
async def test_shutdown_with_blocked_writer(kind: str) -> None:
    config = Config.from_mapping(bind=["127.0.0.1:0"], graceful_timeout=0.1)
    sockets = config.create_sockets()
    listener = sockets.insecure_sockets[0]
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
    address = listener.getsockname()
    ready = asyncio.Event()
    stop = asyncio.Event()

    async def shutdown() -> None:
        ready.set()
        await stop.wait()

    async with asyncio.TaskGroup() as tasks:
        worker = tasks.create_task(
            worker_serve(
                ASGIWrapper(streaming_framework), config, sockets=sockets, shutdown_trigger=shutdown
            )
        )
        await asyncio.wait_for(ready.wait(), 5)
        reader, writer = await asyncio.open_connection(*address, limit=8192)
        try:
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
            writer.write(STREAM_REQUESTS[kind])
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert headers.startswith(b"HTTP/1.1 101" if kind == "ws" else b"HTTP/1.1 200")
            assert isinstance(writer.transport, asyncio.ReadTransport)
            writer.transport.pause_reading()
            start = asyncio.get_running_loop().time()
            stop.set()
            done, _ = await asyncio.wait({worker}, timeout=2)
            assert worker in done
            assert asyncio.get_running_loop().time() - start >= config.graceful_timeout * 0.9
        finally:
            writer.transport.abort()


@pytest.mark.asyncio
async def test_worker_serve_closes_datagram_transports() -> None:
    pytest.importorskip("aioquic")
    event_loop = asyncio.get_running_loop()
    config = Config()
    config.bind = []
    config.quic_bind = ["127.0.0.1:0"]
    config.certfile = "tests/assets/cert.pem"
    config.keyfile = "tests/assets/key.pem"
    config.graceful_timeout = 0.1
    sockets = config.create_sockets()

    transports: list[asyncio.BaseTransport] = []
    checks: list[asyncio.Task[None]] = []
    create_datagram_endpoint = event_loop.create_datagram_endpoint

    async def _check_during_shutdown(protocol: UDPServer) -> None:
        await protocol.context.terminated.wait()
        assert protocol.transport is not None
        assert not protocol.transport.is_closing()

    async def _capturing(*args: object, **kwargs: object) -> tuple:
        transport, protocol = await create_datagram_endpoint(*args, **kwargs)  # type: ignore
        transports.append(transport)
        checks.append(event_loop.create_task(_check_during_shutdown(protocol)))
        return transport, protocol

    async def _shutdown() -> None:
        return None

    event_loop.create_datagram_endpoint = _capturing  # type: ignore
    try:
        await worker_serve(
            ASGIWrapper(sanity_framework), config, sockets=sockets, shutdown_trigger=_shutdown
        )
    finally:
        event_loop.create_datagram_endpoint = create_datagram_endpoint  # type: ignore

    await asyncio.gather(*checks)
    assert transports != []
    assert all(transport.is_closing() for transport in transports)
