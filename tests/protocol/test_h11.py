from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, call, Mock

import h11
import pytest
import pytest_asyncio
from _pytest.monkeypatch import MonkeyPatch
from h2.connection import H2Connection

import hypercorn.protocol.h11
from hypercorn.asyncio.worker_context import EventWrapper, WorkerContext
from hypercorn.config import Config
from hypercorn.events import Closed, RawData, Updated, ZeroCopySend
from hypercorn.protocol import ProtocolWrapper
from hypercorn.protocol.events import (
    Body,
    Data,
    EndBody,
    EndData,
    Request,
    Response,
    StreamClosed,
    ZeroCopySend as StreamZeroCopySend,
)
from hypercorn.protocol.h2 import H2Protocol
from hypercorn.protocol.h11 import H2CProtocolRequiredError, H2ProtocolAssumedError, H11Protocol
from hypercorn.protocol.http_stream import HTTPStream
from hypercorn.protocol.ws_stream import WSStream
from hypercorn.typing import ConnectionState, Event as IOEvent

BASIC_HEADERS = [("Host", "hypercorn"), ("Connection", "close")]


@pytest_asyncio.fixture(name="protocol")  # type: ignore[untyped-decorator]
async def _protocol(monkeypatch: MonkeyPatch) -> H11Protocol:
    monkeypatch.setattr(HTTPStream, "handle", AsyncMock())
    context = Mock()
    context.event_class.return_value = AsyncMock(spec=IOEvent)
    context.mark_request = AsyncMock()
    context.terminate = context.event_class()
    context.terminated = context.event_class()
    context.terminated.is_set.return_value = False
    return H11Protocol(
        AsyncMock(),
        Config(),
        context,
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("websocket", [False, True])
@pytest.mark.parametrize("sized", [False, True])
async def test_zero_copy_file_range(protocol: H11Protocol, websocket: bool, sized: bool) -> None:
    upgrade = (
        b"Connection: Upgrade\r\nUpgrade: websocket\r\n"
        b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: UnQ3lpJAH6j2PslA993iKQ==\r\n"
        if websocket
        else b""
    )
    await protocol.handle(RawData(b"GET / HTTP/1.1\r\nHost: test\r\n" + upgrade + b"\r\n"))
    headers = [(b"content-length", b"5")] if sized else []
    await protocol.stream_send(Response(stream_id=1, status_code=403, headers=headers))
    wire = bytearray()

    async def send(event: object) -> None:
        if isinstance(event, RawData):
            wire.extend(event.data)
        elif isinstance(event, ZeroCopySend):
            event.file.seek(event.offset)
            wire.extend(event.file.read(event.count))

    protocol.send = send
    path = Path("tests/assets/config.toml")
    size = path.stat().st_size
    with path.open("rb") as file:
        file.seek(size - 3)
        fd = file.fileno()
        await protocol.stream_send(StreamZeroCopySend(1, fd, count=500))
        assert file.tell() == size - 3
        await protocol.stream_send(StreamZeroCopySend(1, fd, offset=size + 1))
        await protocol.stream_send(StreamZeroCopySend(1, fd, offset=0, count=0))
        await protocol.stream_send(StreamZeroCopySend(1, fd, offset=0, count=1))
        assert file.tell() == size - 3
    await protocol.stream_send(Body(1, b"!"))
    await protocol.stream_send(EndBody(1))
    data = path.read_bytes()
    if sized:
        assert wire == data[-3:] + data[:1] + b"!"
    else:
        assert wire == b"3\r\n" + data[-3:] + b"\r\n1\r\n" + data[:1] + b"\r\n1\r\n!\r\n0\r\n\r\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [b"1", b"10"])
async def test_zero_copy_content_length_mismatch(protocol: H11Protocol, length: bytes) -> None:
    await protocol.handle(RawData(b"GET / HTTP/1.1\r\nHost: test\r\n\r\n"))
    await protocol.stream_send(Response(1, [(b"content-length", length)], 200))
    with open(__file__, "rb") as file, pytest.raises(h11.LocalProtocolError):
        file.seek(-2, 2)
        await protocol.stream_send(StreamZeroCopySend(1, file.fileno(), count=10))
        await protocol.stream_send(EndBody(1))
    assert protocol.send.await_args == call(Closed())  # type: ignore


@pytest.mark.asyncio
async def test_zero_copy_negative_range(protocol: H11Protocol) -> None:
    with open(__file__, "rb") as file:
        for offset, count in [(-1, 2), (0, -1)]:
            with pytest.raises(ValueError):
                await protocol.stream_send(StreamZeroCopySend(1, file.fileno(), offset, count))
    protocol.send.assert_not_called()  # type: ignore


@pytest.mark.asyncio
async def test_protocol_send_response(protocol: H11Protocol) -> None:
    await protocol.stream_send(Response(stream_id=1, status_code=201, headers=[]))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list == [  # type: ignore
        call(
            RawData(
                data=(
                    b"HTTP/1.1 201 \r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\n"
                    b"server: hypercorn-h11\r\nConnection: close\r\n\r\n"
                )
            )
        )
    ]


@pytest.mark.asyncio
async def test_protocol_preserve_headers(protocol: H11Protocol) -> None:
    await protocol.stream_send(
        Response(stream_id=1, status_code=201, headers=[(b"X-Special", b"Value")])
    )
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list == [  # type: ignore
        call(
            RawData(
                data=(
                    b"HTTP/1.1 201 \r\nX-Special: Value\r\n"
                    b"date: Thu, 01 Jan 1970 01:23:20 GMT\r\n"
                    b"server: hypercorn-h11\r\nConnection: close\r\n\r\n"
                )
            )
        )
    ]


@pytest.mark.asyncio
async def test_protocol_send_data(protocol: H11Protocol) -> None:
    await protocol.stream_send(Data(stream_id=1, data=b"hello"))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list == [call(RawData(data=b"hello"))]  # type: ignore


@pytest.mark.asyncio
async def test_protocol_send_body(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(data=b"GET / HTTP/1.1\r\nHost: hypercorn\r\nConnection: close\r\n\r\n")
    )
    await protocol.stream_send(
        Response(stream_id=1, status_code=200, headers=[(b"content-length", b"5")])
    )
    await protocol.stream_send(Body(stream_id=1, data=b"hello"))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list == [  # type: ignore
        call(Updated(idle=False)),
        call(
            RawData(
                data=b"HTTP/1.1 200 \r\ncontent-length: 5\r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\nConnection: close\r\n\r\n"  # noqa: E501
            )
        ),
        call(RawData(data=b"hello")),
    ]


@pytest.mark.asyncio
async def test_protocol_keep_alive_max_requests(protocol: H11Protocol) -> None:
    data = b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n"
    protocol.config.keep_alive_max_requests = 0
    await protocol.handle(RawData(data=data))
    await protocol.stream_send(Response(stream_id=1, status_code=200, headers=[]))
    await protocol.stream_send(EndBody(stream_id=1))
    await protocol.stream_send(StreamClosed(stream_id=1))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list[3] == call(Closed())  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_alive, expected", [(True, Updated(idle=True)), (False, Closed())])
async def test_protocol_send_stream_closed(
    keep_alive: bool, expected: Any, protocol: H11Protocol
) -> None:
    data = b"GET / HTTP/1.1\r\nHost: hypercorn\r\n"
    if keep_alive:
        data += b"\r\n"
    else:
        data += b"Connection: close\r\n\r\n"
    await protocol.handle(RawData(data=data))
    await protocol.stream_send(Response(stream_id=1, status_code=200, headers=[]))
    await protocol.stream_send(EndBody(stream_id=1))
    await protocol.stream_send(StreamClosed(stream_id=1))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list[3] == call(expected)  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_http10_eof_before_app_exit(protocol: H11Protocol, shutdown: bool) -> None:
    send = AsyncMock()
    protocol.send = send
    await protocol.handle(RawData(b"GET / HTTP/1.0\r\n\r\n"))
    if shutdown:
        protocol.context.terminated = EventWrapper()
        await protocol.context.terminated.set()
    await protocol.stream_send(Response(1, [], 200))
    await protocol.stream_send(Body(1, b"hello"))
    assert call(Closed()) not in send.await_args_list
    await protocol.stream_send(EndBody(1))
    assert send.await_args_list[-1] == call(Closed())
    await protocol.stream_send(StreamClosed(1))
    assert send.await_args_list.count(call(Closed())) == 1


@pytest.mark.asyncio
async def test_http10_rejected_upload_does_not_wait_for_body(protocol: H11Protocol) -> None:
    send = AsyncMock()
    protocol.send = send
    await protocol.handle(RawData(b"POST / HTTP/1.0\r\nContent-Length: 100\r\n\r\nabc"))
    await protocol.stream_send(Response(1, [], 413))
    await protocol.stream_send(Body(1, b"too large"))
    assert call(Closed()) not in send.await_args_list
    await protocol.stream_send(EndBody(1))
    assert send.await_args_list[-1] == call(Closed())
    await protocol.stream_send(StreamClosed(1))
    assert send.await_args_list.count(call(Closed())) == 1


@pytest.mark.asyncio
async def test_shutdown_during_upload_waits_for_response(protocol: H11Protocol) -> None:
    send = AsyncMock()
    protocol.send = send
    await protocol.handle(
        RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 5\r\n\r\n")
    )
    protocol.context.terminated = EventWrapper()
    await protocol.context.terminated.set()
    await protocol.handle(RawData(data=b"hello"))
    send.assert_awaited_once_with(Updated(idle=False))
    await protocol.stream_send(Response(stream_id=1, status_code=200, headers=[]))
    await protocol.stream_send(EndBody(stream_id=1))
    await protocol.stream_send(StreamClosed(stream_id=1))
    assert send.await_args_list[-1] == call(Closed())


@pytest.mark.asyncio
async def test_protocol_instant_recycle(protocol: H11Protocol) -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    # This test task acts as the asgi app, spawned tasks act as the
    # server.
    data = b"GET / HTTP/1.1\r\nHost: hypercorn\r\n\r\n"
    # This test requires a real event as the handling should pause on
    # the instant receipt
    protocol.can_read = EventWrapper()
    task = event_loop.create_task(protocol.handle(RawData(data=data)))
    await asyncio.sleep(0)  # Switch to task
    assert protocol.stream is not None
    assert task.done()
    await protocol.stream_send(Response(stream_id=1, status_code=200, headers=[]))
    await protocol.stream_send(EndBody(stream_id=1))
    task = event_loop.create_task(protocol.handle(RawData(data=data)))
    await asyncio.sleep(0)  # Switch to task
    await protocol.stream_send(StreamClosed(stream_id=1))
    await asyncio.sleep(0)  # Switch to task
    # Should have recycled, i.e. a stream should exist
    assert protocol.stream is not None
    assert task.done()


@pytest.mark.asyncio
async def test_protocol_send_end_data(protocol: H11Protocol) -> None:
    protocol.stream = AsyncMock()
    await protocol.stream_send(EndData(stream_id=1))
    assert protocol.stream is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        b"Content-Length: 10\r\n",
        b"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
        b"Sec-WebSocket-Key: UnQ3lpJAH6j2PslA993iKQ==\r\n",
    ],
)
async def test_eof_during_upload_or_websocket(protocol: H11Protocol, headers: bytes) -> None:
    await protocol.handle(RawData(b"GET / HTTP/1.1\r\nHost: hypercorn\r\n" + headers + b"\r\n"))
    assert protocol.stream is not None
    await protocol.handle(RawData(b""))
    assert protocol.stream is None


@pytest.mark.asyncio
async def test_protocol_handle_closed(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(data=b"GET / HTTP/1.1\r\nHost: hypercorn\r\nConnection: close\r\n\r\n")
    )
    stream = protocol.stream
    await protocol.handle(Closed())
    stream.handle.assert_called()  # type: ignore
    assert stream.handle.call_args_list == [  # type: ignore
        call(
            Request(
                stream_id=1,
                headers=[(b"host", b"hypercorn"), (b"connection", b"close")],
                http_version="1.1",
                method="GET",
                raw_path=b"/",
                state=ConnectionState({}),
            )
        ),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]


@pytest.mark.asyncio
async def test_protocol_handle_request(protocol: H11Protocol) -> None:
    client = h11.Connection(h11.CLIENT)
    await protocol.handle(
        RawData(data=client.send(h11.Request(method="GET", target="/?a=b", headers=BASIC_HEADERS)))
    )
    protocol.stream.handle.assert_called()  # type: ignore
    assert protocol.stream.handle.call_args_list == [  # type: ignore
        call(
            Request(
                stream_id=1,
                headers=[(b"host", b"hypercorn"), (b"connection", b"close")],
                http_version="1.1",
                method="GET",
                raw_path=b"/?a=b",
                state=ConnectionState({}),
            )
        ),
        call(EndBody(stream_id=1)),
    ]


@pytest.mark.asyncio
async def test_protocol_handle_request_with_raw_headers(protocol: H11Protocol) -> None:
    protocol.config.h11_pass_raw_headers = True
    client = h11.Connection(h11.CLIENT)
    headers = BASIC_HEADERS + [("FOO_BAR", "foobar")]
    await protocol.handle(
        RawData(data=client.send(h11.Request(method="GET", target="/?a=b", headers=headers)))
    )
    protocol.stream.handle.assert_called()  # type: ignore
    assert protocol.stream.handle.call_args_list == [  # type: ignore
        call(
            Request(
                stream_id=1,
                headers=[
                    (b"Host", b"hypercorn"),
                    (b"Connection", b"close"),
                    (b"FOO_BAR", b"foobar"),
                ],
                http_version="1.1",
                method="GET",
                raw_path=b"/?a=b",
                state=ConnectionState({}),
            )
        ),
        call(EndBody(stream_id=1)),
    ]


@pytest.mark.asyncio
async def test_protocol_handle_protocol_error(protocol: H11Protocol) -> None:
    await protocol.handle(RawData(data=b"broken nonsense\r\n\r\n"))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list == [  # type: ignore
        call(
            RawData(
                data=b"HTTP/1.1 400 \r\ncontent-length: 0\r\nconnection: close\r\n"
                b"date: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n"
            )
        ),
        call(RawData(data=b"")),
        call(Closed()),
    ]


@pytest.mark.asyncio
async def test_protocol_handle_send_client_error(protocol: H11Protocol) -> None:
    client = h11.Connection(h11.CLIENT)
    await protocol.handle(
        RawData(data=client.send(h11.Request(method="GET", target="/?a=b", headers=BASIC_HEADERS)))
    )
    await protocol.handle(RawData(data=b"some body"))
    # This next line should not cause an error
    await protocol.stream_send(Response(stream_id=1, status_code=200, headers=[]))


@pytest.mark.asyncio
async def test_late_app_exit_does_not_close_next_request() -> None:
    tasks = AsyncMock()
    first_put = AsyncMock()
    second_put = AsyncMock()
    tasks.spawn_app.side_effect = [first_put, second_put]
    protocol = H11Protocol(
        AsyncMock(),
        Config(),
        WorkerContext(None),
        tasks,
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    await protocol.handle(
        RawData(b"POST /first HTTP/1.1\r\nHost: test\r\nContent-Length: 1\r\n\r\n")
    )
    first = protocol.stream
    assert isinstance(first, HTTPStream)
    await first.app_send({"type": "http.response.start", "status": 200, "headers": []})
    await first.app_send({"type": "http.response.body", "body": b"first", "more_body": False})
    # The first app is doing background work while the request body finishes.
    await protocol.handle(RawData(b"xGET /second HTTP/1.1\r\nHost: test\r\n\r\n"))
    second = protocol.stream
    assert isinstance(second, HTTPStream) and second is not first
    await first.app_send(None)
    assert protocol.stream is second
    assert not second.closed
    second_put.assert_awaited_once_with({"type": "http.request", "body": b"", "more_body": False})
    await second.app_send({"type": "http.response.start", "status": 200, "headers": []})
    await second.app_send({"type": "http.response.body", "body": b"second", "more_body": False})
    await second.app_send(None)


@pytest.mark.asyncio
async def test_protocol_handle_pipelining(protocol: H11Protocol) -> None:
    protocol.can_read.wait.side_effect = Exception()  # type: ignore
    with pytest.raises(Exception):
        await protocol.handle(
            RawData(
                data=b"GET / HTTP/1.1\r\nHost: hypercorn\r\nConnection: keep-alive\r\n\r\n"
                b"GET / HTTP/1.1\r\nHost: hypercorn\r\nConnection: close\r\n\r\n"
            )
        )
    protocol.can_read.clear.assert_called()  # type: ignore
    protocol.can_read.wait.assert_called()  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize("eager", [None, 100, 103])
async def test_informational_with_expect_continue(eager: int | None) -> None:
    client = h11.Connection(h11.CLIENT)
    task_group = AsyncMock()

    async def send(event: object) -> None:
        if isinstance(event, RawData):
            client.receive_data(event.data)

    protocol = H11Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        task_group,
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )

    async def spawn_app(*args: Any) -> AsyncMock:
        app_send = args[-1]
        if eager == 100:
            await app_send(
                {
                    "type": "http.response.informational",
                    "status": 100,
                    "headers": [(b"x-app", b"1")],
                }
            )
        elif eager == 103:
            await app_send({"type": "http.response.early_hint", "links": [b"</a>"]})
        return AsyncMock()

    task_group.spawn_app.side_effect = spawn_app
    request = h11.Request(
        method="POST",
        target="/",
        headers=[("host", "test"), ("expect", "100-continue"), ("content-length", "1")],
    )
    await protocol.handle(RawData(client.send(request)))
    stream = protocol.stream
    assert isinstance(stream, HTTPStream)
    await stream.app_send({"type": "http.response.informational", "status": 100})
    response = client.next_event()
    assert isinstance(response, h11.InformationalResponse) and response.status_code == 100
    assert ((b"x-app", b"1") in response.headers) == (eager == 100)
    if eager != 103:
        await stream.app_send({"type": "http.response.early_hint", "links": [b"</a>"]})
    response = client.next_event()
    assert isinstance(response, h11.InformationalResponse) and response.status_code == 103
    assert (b"link", b"</a>") in response.headers
    await protocol.handle(RawData(client.send(h11.Data(data=b"x"))))
    client.send(h11.EndOfMessage())
    await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
    await stream.app_send({"type": "http.response.body", "body": b"ok", "more_body": False})
    final = client.next_event()
    assert isinstance(final, h11.Response) and final.status_code == 200
    body = client.next_event()
    assert isinstance(body, h11.Data) and body.data == b"ok"
    assert isinstance(client.next_event(), h11.EndOfMessage)


@pytest.mark.asyncio
async def test_protocol_handle_continue_request(protocol: H11Protocol) -> None:
    client = h11.Connection(h11.CLIENT)
    await protocol.handle(
        RawData(
            data=client.send(
                h11.Request(
                    method="POST",
                    target="/?a=b",
                    headers=BASIC_HEADERS
                    + [("transfer-encoding", "chunked"), ("expect", "100-continue")],
                )
            )
        )
    )
    assert protocol.send.call_args[0][0] == RawData(  # type: ignore
        data=b"HTTP/1.1 100 \r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n"  # noqa: E501
    )


@pytest.mark.asyncio
async def test_protocol_handle_max_incomplete(monkeypatch: MonkeyPatch) -> None:
    config = Config()
    config.h11_max_incomplete_size = 5
    MockHTTPStream = AsyncMock()  # noqa: N806
    MockHTTPStream.return_value = AsyncMock(spec=HTTPStream)
    monkeypatch.setattr(hypercorn.protocol.h11, "HTTPStream", MockHTTPStream)
    context = Mock()
    context.event_class.return_value = AsyncMock(spec=IOEvent)
    protocol = H11Protocol(
        AsyncMock(),
        config,
        context,
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    await protocol.handle(RawData(data=b"GET / HTTP/1.1\r\nHost: hypercorn\r\n"))
    protocol.send.assert_called()  # type: ignore
    assert protocol.send.call_args_list == [  # type: ignore
        call(
            RawData(
                data=b"HTTP/1.1 431 \r\ncontent-length: 0\r\nconnection: close\r\n"
                b"date: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n"
            )
        ),
        call(RawData(data=b"")),
        call(Closed()),
    ]


@pytest.mark.asyncio
async def test_websocket_upgrade_with_repeated_headers(protocol: H11Protocol) -> None:
    protocol.context.can_sendfile.return_value = True  # type: ignore
    await protocol.handle(
        RawData(
            b"GET / HTTP/1.1\r\nHost: test\r\n"
            b"Connection: Upgrade\r\nConnection: keep-alive\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: UnQ3lpJAH6j2PslA993iKQ==\r\n"
            b"Sec-WebSocket-Protocol: chat, events\r\nSec-WebSocket-Protocol: other\r\n"
            b"Sec-WebSocket-Extensions: permessage-deflate\r\n"
            b"Sec-WebSocket-Extensions: unknown\r\n\r\n"
        )
    )
    stream = protocol.stream
    assert isinstance(stream, WSStream)
    assert stream.scope["subprotocols"] == ["chat", "events", "other"]
    assert stream.handshake.extensions == ["permessage-deflate", "unknown"]
    assert {
        "websocket.http.response",
        "websocket.multiframe",
        "websocket.http.response.trailers",
        "websocket.http.response.zerocopysend",
    } <= stream.scope["extensions"].keys()
    await stream.app_send({"type": "websocket.accept", "subprotocol": "chat", "headers": []})
    response = protocol.send.await_args.args[0].data.lower()  # type: ignore
    assert response.startswith(b"http/1.1 101 ")
    assert b"sec-websocket-protocol: chat\r\n" in response
    assert b"sec-websocket-extensions: permessage-deflate" in response


@pytest.mark.asyncio
async def test_protocol_handle_h2c_upgrade(protocol: H11Protocol) -> None:
    with pytest.raises(H2CProtocolRequiredError) as exc_info:
        await protocol.handle(
            RawData(
                data=(
                    b"GET / HTTP/1.1\r\nHost: hypercorn\r\n"
                    b"connection: Upgrade, HTTP2-Settings\r\n"
                    b"upgrade: h2c\r\nhttp2-settings: abcd\r\n\r\nbbb"
                )
            )
        )
    assert protocol.send.call_args_list == [  # type: ignore
        call(Updated(idle=False)),
        call(
            RawData(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"date: Thu, 01 Jan 1970 01:23:20 GMT\r\n"
                b"server: hypercorn-h11\r\n"
                b"connection: upgrade\r\n"
                b"upgrade: h2c\r\n"
                b"\r\n"
            )
        ),
    ]
    assert exc_info.value.data == b"bbb"
    assert exc_info.value.headers == [
        (b":method", b"GET"),
        (b":path", b"/"),
        (b":authority", b"hypercorn"),
        (b"host", b"hypercorn"),
        (b"connection", b"Upgrade, HTTP2-Settings"),
        (b"upgrade", b"h2c"),
        (b"http2-settings", b"abcd"),
    ]
    assert exc_info.value.settings == b"abcd"
    assert not exc_info.value.eof


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [b"0", b"00", b"1", b"01"])
async def test_h2c_upgrade_content_length(protocol: H11Protocol, length: bytes) -> None:
    protocol.connection.receive_data(
        b"GET / HTTP/1.1\r\nHost: test\r\nConnection: Upgrade\r\nConnection: HTTP2-Settings\r\n"
        b"Upgrade: h2c\r\nHTTP2-Settings: abcd\r\nContent-Length: " + length + b"\r\n\r\n"
    )
    request = protocol.connection.next_event()
    assert isinstance(request, h11.Request)
    if int(length) == 0:
        with pytest.raises(H2CProtocolRequiredError):
            await protocol._check_protocol(request)
    else:
        assert await protocol._check_protocol(request)
        protocol.send.assert_not_called()  # type: ignore


@pytest.mark.asyncio
async def test_protocol_does_not_upgrade_without_h2c_settings(protocol: H11Protocol) -> None:
    await protocol._check_protocol(
        h11.Request(
            method=b"GET",
            target=b"/",
            headers=[
                (b"host", b"hypercorn"),
                (b"connection", b"Upgrade, HTTP2-Settings"),
                (b"upgrade", b"h2c"),
            ],
        )
    )
    protocol.send.assert_not_called()  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "upgrade"])
async def test_h2_prior_disabled(protocol: H11Protocol, mode: str) -> None:
    protocol.config.http2_cleartext = mode
    await protocol.handle(RawData(data=b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"))
    assert protocol.stream is None
    assert protocol.send.call_args == call(Closed())  # type: ignore


@pytest.mark.asyncio
async def test_h2_prior_required(protocol: H11Protocol) -> None:
    protocol.config.http2_cleartext = "prior-knowledge"
    await protocol.handle(RawData(data=b"GET / HTTP/1.1\r\nHost: test\r\n\r\n"))
    assert protocol.stream is None
    assert protocol.send.call_args_list[1].args[0].data.startswith(b"HTTP/1.1 400")  # type: ignore
    assert protocol.send.call_args == call(Closed())  # type: ignore


@pytest.mark.asyncio
async def test_h2_upgrade_disabled(protocol: H11Protocol) -> None:
    protocol.config.http2_cleartext = "off"
    request = h11.Request(
        method=b"GET",
        target=b"/",
        headers=[
            (b"host", b"test"),
            (b"connection", b"Upgrade, HTTP2-Settings"),
            (b"upgrade", b"h2c"),
            (b"http2-settings", b"abcd"),
        ],
    )
    assert await protocol._check_protocol(request)
    protocol.send.assert_not_called()  # type: ignore


@pytest.mark.asyncio
async def test_protocol_handle_h2_prior(protocol: H11Protocol) -> None:
    with pytest.raises(H2ProtocolAssumedError) as exc_info:
        await protocol.handle(RawData(data=b"PRI * HTTP/2.0\r\n\r\nbbb"))

    assert exc_info.value.data == b"PRI * HTTP/2.0\r\n\r\nbbb"
    assert not exc_info.value.eof


@pytest.mark.asyncio
@pytest.mark.parametrize("upgrade", [True, False])
@pytest.mark.parametrize("eof", [True, False])
async def test_h2_switch_forwards_only_real_eof(upgrade: bool, eof: bool) -> None:
    client = H2Connection()
    if upgrade:
        settings = client.initiate_upgrade_connection()
        assert settings is not None
        request = (
            b"GET / HTTP/1.1\r\nHost: test\r\nConnection: Upgrade, HTTP2-Settings\r\n"
            b"Upgrade: h2c\r\nHTTP2-Settings: " + settings + b"\r\n\r\n"
        )
    else:
        client.initiate_connection()
        request = client.data_to_send()

    send = AsyncMock()
    tasks = Mock(spawn_app=AsyncMock(return_value=AsyncMock()))
    wrapper = ProtocolWrapper(
        Mock(), Config(), WorkerContext(None), tasks, ConnectionState({}), False, None, None, send
    )
    if eof:
        # h11 already has the complete request when the peer half-closes.
        http1 = wrapper.protocol
        assert isinstance(http1, H11Protocol)
        http1.connection.receive_data(request)
        await wrapper.handle(RawData(b""))
    else:
        await wrapper.handle(RawData(request))
    http2 = wrapper.protocol
    assert isinstance(http2, H2Protocol)
    assert http2.closed is eof
    if upgrade:
        tasks.spawn_app.assert_awaited_once()
        if not eof:
            # The client waited for 101 before sending the connection preface.
            await wrapper.handle(RawData(client.data_to_send()))
            assert not http2.closed
    else:
        assert call(Updated(idle=True)) in send.await_args_list
    await wrapper.handle(Closed())


@pytest.mark.asyncio
async def test_protocol_handle_websocket_upgrade_with_eof(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(
            data=(
                b"GET / HTTP/1.1\r\nHost: hypercorn\r\n"
                b"connection: Upgrade\r\n"
                b"sec-websocket-version: 13\r\n"
                b"sec-websocket-key: UnQ3lpJAH6j2PslA993iKQ==\r\n"
                b"upgrade: websocket\r\n\r\n"
            )
        )
    )
    assert protocol.stream is not None
    await protocol.handle(RawData(data=b""))
    assert protocol.stream is None


@pytest.mark.asyncio
async def test_websocket_upgrade_with_buffered_eof(protocol: H11Protocol) -> None:
    put = AsyncMock()
    protocol.task_group.spawn_app.return_value = put  # type: ignore
    protocol.connection.receive_data(
        b"GET / HTTP/1.1\r\nHost: test\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
        b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: UnQ3lpJAH6j2PslA993iKQ==\r\n\r\n"
    )
    await protocol.handle(RawData(b""))
    assert protocol.stream is None
    await protocol.handle(Closed())
    assert put.await_args_list == [
        call({"type": "websocket.connect"}),
        call({"type": "websocket.disconnect", "code": 1006, "reason": None}),
    ]


@pytest.mark.asyncio
async def test_protocol_handle_data_post_response(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 4\r\n\r\n")
    )
    await protocol.stream_send(Response(stream_id=1, status_code=201, headers=[]))
    await protocol.stream_send(EndBody(stream_id=1))
    await protocol.handle(RawData(data=b"abcd"))


@pytest.mark.asyncio
async def test_protocol_handle_data_post_end(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 10\r\n\r\n")
    )
    await protocol.stream_send(Response(stream_id=1, status_code=201, headers=[]))
    await protocol.stream_send(EndBody(stream_id=1))
    # Key is that this doesn't error
    await protocol.handle(RawData(data=b"abcdefghij"))


@pytest.mark.asyncio
async def test_protocol_handle_data_post_close(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 10\r\n\r\n")
    )
    await protocol.stream_send(StreamClosed(stream_id=1))
    assert protocol.stream is None
    # Key is that this doesn't error
    await protocol.handle(RawData(data=b"abcdefghij"))


@pytest.mark.asyncio
async def test_protocol_request_trailers(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(
            data=(
                b"POST / HTTP/1.1\r\nHost: hypercorn\r\nTransfer-Encoding: chunked\r\n"
                b"Trailer: X-Check\r\n\r\n4\r\nbody\r\n0\r\nX-Check: ok\r\n\r\n"
            )
        )
    )
    protocol.stream.handle.assert_awaited_with(  # type: ignore
        EndBody(stream_id=1, headers=[(b"x-check", b"ok")])
    )


@pytest.mark.asyncio
async def test_protocol_early_response(protocol: H11Protocol) -> None:
    await protocol.handle(
        RawData(data=b"POST / HTTP/1.1\r\nHost: hypercorn\r\nContent-Length: 4\r\n\r\n")
    )
    await protocol.stream_send(
        Response(stream_id=1, status_code=400, headers=[(b"content-length", b"0")])
    )
    await protocol.stream_send(EndBody(stream_id=1))
    await protocol.stream_send(StreamClosed(stream_id=1))
    assert protocol.send.call_args_list == [  # type: ignore
        call(Updated(idle=False)),
        call(
            RawData(
                data=b"HTTP/1.1 400 \r\ncontent-length: 0\r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n",  # noqa: E501
                address=None,
            )
        ),
        call(RawData(data=b"", address=None)),
    ]
    await protocol.handle(RawData(data=b"body"))
    assert protocol.send.call_args_list == [  # type: ignore
        call(Updated(idle=False)),
        call(
            RawData(
                data=b"HTTP/1.1 400 \r\ncontent-length: 0\r\ndate: Thu, 01 Jan 1970 01:23:20 GMT\r\nserver: hypercorn-h11\r\n\r\n",  # noqa: E501
                address=None,
            )
        ),
        call(RawData(data=b"", address=None)),
        call(Updated(idle=True)),
    ]
