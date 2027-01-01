from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from json import dumps, loads
from socket import AF_INET
from typing import cast
from unittest.mock import AsyncMock

from h2.connection import H2Connection
from h2.events import ConnectionTerminated, SettingsAcknowledged, StreamEnded, StreamReset

from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope, WorkerContext, WWWScope

SANITY_BODY = b"Hello Hypercorn"

STREAM_REQUESTS = {
    "sse": b"GET / HTTP/1.1\r\nHost: localhost\r\nAccept: text/event-stream\r\n\r\n",
    "ws": (
        b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
        b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n"
    ),
}


async def streaming_framework(
    scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable
) -> None:
    await receive()
    if scope["type"] == "lifespan":
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return

    # Fill the socket buffer when the peer stops reading.
    chunk = b"data: " + b"x" * 65536 + b"\n\n"
    if scope["type"] == "websocket":
        await send({"type": "websocket.accept", "subprotocol": None, "headers": []})
        for _ in range(128):
            await send({"type": "websocket.send", "bytes": chunk, "text": None})
    else:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        for _ in range(128):
            await send({"type": "http.response.body", "body": chunk, "more_body": True})


def as_async_mock(callback: object) -> AsyncMock:
    assert isinstance(callback, AsyncMock)
    return callback


async def assert_http2_idle_close(
    mode: str,
    context: WorkerContext,
    send: Callable[[bytes], Awaitable[None]],
    receive: Callable[[], Awaitable[bytes | bytearray]],
) -> None:
    client = H2Connection()
    client.initiate_connection()
    if mode == "connect":
        client.send_headers(
            1, [(":method", "CONNECT"), (":authority", "test:443")], end_stream=True
        )
    elif mode == "timeout":
        client.send_headers(
            1,
            [(":method", "GET"), (":scheme", "https"), (":authority", "test"), (":path", "/")],
            end_stream=True,
        )
    await send(client.data_to_send())
    events = []
    while data := await receive():
        frames = client.receive_data(bytes(data))
        events.extend(frames)
        if mode == "shutdown" and any(isinstance(e, SettingsAcknowledged) for e in frames):
            await context.terminated.set()

    if mode == "connect":
        assert any(isinstance(e, StreamReset) for e in events)
    elif mode == "timeout":
        assert any(isinstance(e, StreamEnded) for e in events)
    assert sum(isinstance(e, ConnectionTerminated) for e in events) == 1
    goaway = events[-1]
    assert isinstance(goaway, ConnectionTerminated)
    assert goaway.error_code == 0
    assert goaway.last_stream_id == (1 if mode == "timeout" else 0)


class MockSSLObject:
    def get_unverified_chain(self) -> list[bytes]:
        return []

    def getpeercert(self, binary_form: bool = False) -> None:
        return None

    def version(self) -> str:
        return "TLSv1.3"

    def cipher(self) -> None:
        return None

    def selected_alpn_protocol(self) -> str:
        return "h2"


class MockSocket:
    family = AF_INET

    def getsockname(self) -> tuple[str, int]:
        return ("162.1.1.1", 80)

    def getpeername(self) -> tuple[str, int]:
        return ("127.0.0.1", 80)


async def empty_framework(scope: Scope, receive: Callable, send: Callable) -> None:
    pass


class SlowLifespanFramework:
    def __init__(self, delay: float, sleep: Callable) -> None:
        self.delay = delay
        self.sleep = sleep

    async def __call__(
        self, scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable
    ) -> None:
        await self.sleep(self.delay)


async def echo_framework(
    input_scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable
) -> None:
    input_scope = cast(WWWScope, input_scope)
    scope = dict(deepcopy(input_scope))
    scope["query_string"] = input_scope["query_string"].decode()
    scope["raw_path"] = input_scope["raw_path"].decode()
    scope["headers"] = [(name.decode(), value.decode()) for name, value in input_scope["headers"]]

    body = bytearray()
    while True:
        event = await receive()
        if event["type"] in {"http.disconnect", "websocket.disconnect"}:
            break
        elif event["type"] == "http.request":
            body.extend(event.get("body", b""))
            if not event.get("more_body", False):
                response = dumps({"scope": scope, "request_body": body.decode()}).encode()
                content_length = len(response)
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-length", str(content_length).encode())],
                    }
                )
                await send({"type": "http.response.body", "body": response, "more_body": False})
                break
        elif event["type"] == "websocket.connect":
            await send({"type": "websocket.accept"})
        elif event["type"] == "websocket.receive":
            await send({"type": "websocket.send", "text": event["text"], "bytes": event["bytes"]})


def assert_half_close_response(data: bytes) -> None:
    headers, body = data.split(b"\r\n\r\n", 1)
    assert headers == (
        b"HTTP/1.1 200 \r\ncontent-length: "
        + str(len(body)).encode()
        + b"\r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11"
    )
    extensions = loads(body)["scope"]["extensions"]
    assert "http.response.trailers" in extensions
    assert "http.response.pathsend" in extensions


async def sanity_framework(
    scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable
) -> None:
    body = b""
    if scope["type"] == "websocket":
        await send({"type": "websocket.accept"})

    while True:
        event = await receive()
        if event["type"] in {"http.disconnect", "websocket.disconnect"}:
            break
        elif event["type"] == "lifespan.startup":
            assert "state" in scope
            await send({"type": "lifspan.startup.complete"})  # type: ignore
        elif event["type"] == "lifespan.shutdown":
            await send({"type": "lifspan.shutdown.complete"})  # type: ignore
        elif event["type"] == "http.request" and event.get("more_body", False):
            body += event["body"]
        elif event["type"] == "http.request" and not event.get("more_body", False):
            body += event["body"]
            assert body == SANITY_BODY
            response = b"Hello & Goodbye"
            content_length = len(response)
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", str(content_length).encode())],
                }
            )
            await send({"type": "http.response.body", "body": response, "more_body": False})
            break
        elif event["type"] == "websocket.receive":
            assert event["bytes"] == SANITY_BODY
            await send({"type": "websocket.send", "text": "Hello & Goodbye"})  # type: ignore
