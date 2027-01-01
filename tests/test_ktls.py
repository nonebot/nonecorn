from __future__ import annotations

import asyncio
import http.client
import os
import socket
import ssl
import sys
from pathlib import Path
from tempfile import TemporaryFile
from unittest.mock import AsyncMock, Mock, patch

import pytest

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.ktls import AsyncioKTLSStream
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.events import RawData, ZeroCopySend
from hypercorn.ktls import enable_ktls, SOL_TLS, TLS_TX
from hypercorn.protocol import ProtocolWrapper
from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, ConnectionState, Scope

ASSETS = Path(__file__).parent / "assets"


def test_unsupported_ktls() -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    original = context.options
    with patch.object(ssl, "OP_ENABLE_KTLS", None, create=True):
        assert not enable_ktls(context)
    with patch.object(sys, "platform", "win32"):
        assert not enable_ktls(context)
    assert context.options == original


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [True, False])
async def test_sendfile_requires_confirmed_tx(active: bool) -> None:
    context = Mock(spec=ssl.SSLContext)
    sock = context.wrap_socket.return_value
    sock.fileno.return_value = 123
    sock.do_handshake.side_effect = [ssl.SSLWantReadError(), ssl.SSLWantWriteError(), None]
    sock.send.return_value = 3
    if active:
        sock.getsockopt.return_value = b"\x04\x03\x34\x00"
    else:
        sock.getsockopt.side_effect = OSError()

    stream = AsyncioKTLSStream(Mock(spec=socket.socket), context)
    assert not stream.ktls_tx
    sock.getsockopt.assert_not_called()
    with patch.object(stream, "_wait", new_callable=AsyncMock) as wait:
        await stream.do_handshake()
        assert [call.args for call in wait.await_args_list] == [(False,), (True,)]
    sock.getsockopt.assert_called_once_with(SOL_TLS, TLS_TX, 4)
    assert stream.ktls_tx is active
    with TemporaryFile() as file, patch("os.sendfile", create=True, return_value=3) as native:
        file.write(b"abcdef")
        file.flush()
        await stream.send_file(ZeroCopySend(file, 1, 3), WorkerContext(None))
        if active:
            native.assert_called_once_with(123, file.fileno(), 1, 3)
            sock.send.assert_not_called()
        else:
            native.assert_not_called()
            sock.send.assert_called_once_with(b"bcd")


@pytest.mark.asyncio
@pytest.mark.parametrize("websocket", [True, False])
async def test_ktls_extension_is_per_connection(websocket: bool) -> None:
    context = WorkerContext(None)
    request = b"GET / HTTP/1.1\r\nHost: localhost\r\n"
    extension = "http.response.zerocopysend"
    if websocket:
        request += (
            b"Connection: Upgrade\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: UnQ3lpJAH6j2PslA993iKQ==\r\n"
        )
        extension = "websocket." + extension

    for active in (True, False):
        tasks = AsyncMock()
        protocol = ProtocolWrapper(
            AsyncMock(),
            Config(),
            context,
            tasks,
            ConnectionState({}),
            True,
            None,
            None,
            AsyncMock(),
            ktls_tx=active,
        )
        await protocol.handle(RawData(request + b"\r\n"))
        scope = tasks.spawn_app.await_args.args[2]
        assert (extension in scope["extensions"]) is active


@pytest.mark.parametrize("backend", ["asyncio", "uvloop", "trio"])
def test_ktls_https(backend: str, tmp_path: Path) -> None:
    if sys.platform != "linux":
        pytest.skip("Linux kTLS")
    if backend == "trio":
        trio = pytest.importorskip("trio")
    factory = pytest.importorskip("uvloop").new_event_loop if backend == "uvloop" else None
    config = Config.from_mapping(
        use_ktls=True,
        bind=["127.0.0.1:0"],
        certfile=str(ASSETS / "cert.pem"),
        keyfile=str(ASSETS / "key.pem"),
        ssl_handshake_timeout=5,
    )
    path = tmp_path / "body"
    data = bytes(range(256)) * 2048
    path.write_bytes(data)

    async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        elif scope["type"] == "http":
            extensions = scope["extensions"]
            assert scope["scheme"] == "https" and extensions["tls"]["tls_version"]
            native = b"yes" if "http.response.zerocopysend" in extensions else b"no"
            await send(
                {"type": "http.response.start", "status": 200, "headers": [(b"x-z", native)]}
            )
            await send({"type": "http.response.pathsend", "path": str(path)})

    sockets = config.create_sockets()
    listener = sockets.secure_sockets[0]
    listener.listen(config.backlog)
    address = listener.getsockname()

    def client() -> None:
        with socket.create_connection(address, timeout=3) as bad:
            bad.sendall(b"not a TLS handshake")
        conn = http.client.HTTPSConnection(
            *address, context=ssl._create_unverified_context(), timeout=5
        )
        try:
            for _ in range(2):
                conn.request("GET", "/")
                response = conn.getresponse()
                assert response.status == 200
                assert response.read() == data
                assert (response.getheader("x-z") == "yes") == native.called
        finally:
            conn.close()

    async def serve_asyncio() -> None:
        from hypercorn.asyncio.run import worker_serve

        async def shutdown() -> None:
            await asyncio.to_thread(client)

        await worker_serve(ASGIWrapper(app), config, sockets=sockets, shutdown_trigger=shutdown)

    async def serve_trio() -> None:
        from hypercorn.trio.run import worker_serve

        async def shutdown() -> None:
            await trio.to_thread.run_sync(client)

        await worker_serve(ASGIWrapper(app), config, sockets=sockets, shutdown_trigger=shutdown)

    with listener, patch("os.sendfile", wraps=os.sendfile) as native:
        if backend == "trio":
            trio.run(serve_trio)
        else:
            asyncio.run(serve_asyncio(), loop_factory=factory)
