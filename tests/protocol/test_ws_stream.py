from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, call, Mock

import pytest
import pytest_asyncio
from wsproto import Connection as WSConnection, ConnectionType
from wsproto.events import BytesMessage, CloseConnection, Ping, Pong, TextMessage

from hypercorn.asyncio.task_group import TaskGroup
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.logging import Logger
from hypercorn.protocol.events import (
    Body,
    Data,
    EndBody,
    EndData,
    Request,
    Response,
    StreamClosed,
    TrailerHeadersSend,
    ZeroCopySend,
)
from hypercorn.protocol.ws_stream import (
    AppState,
    FrameTooLargeError,
    Handshake,
    WebsocketBuffer,
    WSStream,
)
from hypercorn.typing import (
    ConnectionState,
    TaskGroup as TaskGroupProtocol,
    WebsocketAcceptEvent,
    WebsocketCloseEvent,
    WebsocketResponseBodyEvent,
    WebsocketResponseStartEvent,
    WebsocketSendEvent,
    WorkerContext as WorkerContextProtocol,
)
from hypercorn.utils import ClientDisconnectedError, UnexpectedMessageError
from tests.helpers import as_async_mock


def test_buffer() -> None:
    buffer_ = WebsocketBuffer(10)
    buffer_.extend(TextMessage(data="abc", frame_finished=False, message_finished=True))
    assert buffer_.to_message() == {  # type: ignore
        "type": "websocket.receive",
        "bytes": None,
        "text": "abc",
    }
    buffer_.clear()
    buffer_.extend(BytesMessage(data=b"abc", frame_finished=False, message_finished=True))
    assert buffer_.to_message() == {"type": "websocket.receive", "bytes": b"abc", "text": None}


def test_buffer_frame_too_large() -> None:
    buffer_ = WebsocketBuffer(2)
    with pytest.raises(FrameTooLargeError):
        buffer_.extend(TextMessage(data="abc", frame_finished=False, message_finished=True))


@pytest.mark.parametrize(
    "data",
    [
        (
            TextMessage(data="abc", frame_finished=False, message_finished=True),
            BytesMessage(data=b"abc", frame_finished=False, message_finished=True),
        ),
        (
            BytesMessage(data=b"abc", frame_finished=False, message_finished=True),
            TextMessage(data="abc", frame_finished=False, message_finished=True),
        ),
    ],
)
def test_buffer_mixed_types(data: list) -> None:
    buffer_ = WebsocketBuffer(10)
    buffer_.extend(data[0])
    with pytest.raises(TypeError):
        buffer_.extend(data[1])


@pytest.mark.parametrize(
    "headers, http_version, valid",
    [
        ([], "1.0", False),
        (
            [
                (b"connection", b"upgrade, keep-alive"),
                (b"sec-websocket-version", b"13"),
                (b"upgrade", b"websocket"),
                (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
            ],
            "1.1",
            True,
        ),
        (
            [
                (b"connection", b"keep-alive"),
                (b"sec-websocket-version", b"13"),
                (b"upgrade", b"websocket"),
                (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
            ],
            "1.1",
            False,
        ),
        (
            [
                (b"connection", b"upgrade, keep-alive"),
                (b"sec-websocket-version", b"13"),
                (b"upgrade", b"h2c"),
                (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
            ],
            "1.1",
            False,
        ),
        ([(b"sec-websocket-version", b"13")], "2", True),
        ([(b"sec-websocket-version", b"12")], "2", False),
    ],
)
def test_handshake_validity(
    headers: list[tuple[bytes, bytes]], http_version: str, valid: bool
) -> None:
    handshake = Handshake(headers, http_version, enable_per_message_deflate=True)
    assert handshake.is_valid() is valid


def test_handshake_accept_http1() -> None:
    handshake = Handshake(
        [
            (b"connection", b"upgrade, keep-alive"),
            (b"sec-websocket-version", b"13"),
            (b"upgrade", b"websocket"),
            (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
        ],
        "1.1",
        enable_per_message_deflate=True,
    )
    status_code, headers, _ = handshake.accept(None, [])
    assert status_code == 101
    assert headers == [
        (b"sec-websocket-accept", b"1BpNk/3ah1huDGgcuMJBcjcMbEA="),
        (b"upgrade", b"WebSocket"),
        (b"connection", b"Upgrade"),
    ]


def test_handshake_accept_http2() -> None:
    handshake = Handshake([(b"sec-websocket-version", b"13")], "2", enable_per_message_deflate=True)
    status_code, headers, _ = handshake.accept(None, [])
    assert status_code == 200
    assert headers == []


def test_handshake_accept_additional_headers() -> None:
    handshake = Handshake(
        [
            (b"connection", b"upgrade, keep-alive"),
            (b"sec-websocket-version", b"13"),
            (b"upgrade", b"websocket"),
            (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
        ],
        "1.1",
        enable_per_message_deflate=True,
    )
    status_code, headers, _ = handshake.accept(None, [(b"additional", b"header")])
    assert status_code == 101
    assert headers == [
        (b"sec-websocket-accept", b"1BpNk/3ah1huDGgcuMJBcjcMbEA="),
        (b"upgrade", b"WebSocket"),
        (b"connection", b"Upgrade"),
        (b"additional", b"header"),
    ]


@pytest_asyncio.fixture(name="stream")
async def _stream() -> WSStream:
    stream = WSStream(
        AsyncMock(), Config(), WorkerContext(None), AsyncMock(), False, None, None, AsyncMock(), 1
    )
    stream.task_group.spawn_app.return_value = AsyncMock()  # type: ignore
    stream.task_group.spawn = Mock()  # type: ignore[method-assign]
    stream.app_put = AsyncMock()
    stream.config._log = AsyncMock(spec=Logger)
    return stream


@pytest.mark.asyncio
async def test_handle_request(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    stream.task_group.spawn_app.assert_called()  # type: ignore
    scope = stream.task_group.spawn_app.call_args[0][2]  # type: ignore
    assert scope == {
        "type": "websocket",
        "asgi": {"spec_version": "2.5", "version": "3.0"},
        "scheme": "ws",
        "http_version": "2",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"a=b",
        "root_path": "",
        "headers": [(b"sec-websocket-version", b"13")],
        "client": None,
        "server": None,
        "subprotocols": [],
        "extensions": {
            "websocket.http.response": {},
            "websocket.http.response.trailers": {},
            "websocket.multiframe": {},
        },
        "state": ConnectionState({}),
    }


@pytest.mark.asyncio
async def test_handle_data_before_acceptance(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.handle(Data(stream_id=1, data=b"X"))
    assert stream.send.call_args_list == [  # type: ignore
        call(
            Response(
                stream_id=1,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=400,
            )
        ),
        call(EndBody(stream_id=1)),
    ]


@pytest.mark.asyncio
async def test_handle_connection(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
    stream.app_put = AsyncMock()
    await stream.handle(Data(stream_id=1, data=b"\x81\x85&`\x13\x0eN\x05\x7fbI"))
    stream.app_put.assert_called()
    assert stream.app_put.call_args_list == [
        call({"type": "websocket.receive", "bytes": None, "text": "hello"})
    ]


@pytest.mark.asyncio
async def test_handle_closed(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="1.1",
            headers=[
                (b"connection", b"upgrade, keep-alive"),
                (b"sec-websocket-version", b"13"),
                (b"upgrade", b"websocket"),
                (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
            ],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    stream.connection = WSConnection(ConnectionType.SERVER)
    await stream.handle(StreamClosed(stream_id=1))
    stream.app_put.assert_called()  # type: ignore
    assert stream.app_put.call_args_list == [  # type: ignore
        call({"type": "websocket.connect"}),
        call({"type": "websocket.disconnect", "code": 1006, "reason": None}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("code, reason", [(1000, ""), (4001, "session expired")])
async def test_handle_client_close(stream: WSStream, code: int, reason: str) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
    stream.app_put = AsyncMock()
    client = WSConnection(ConnectionType.CLIENT)
    await stream.handle(Data(1, client.send(CloseConnection(code=code, reason=reason))))
    assert stream.app_state == AppState.CLOSED
    client.receive_data(as_async_mock(stream.send).await_args_list[-2].args[0].data)
    assert list(client.events()) == [CloseConnection(code=code, reason=reason)]
    await stream.handle(StreamClosed(stream_id=1))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": code, "reason": reason}
    )
    assert as_async_mock(stream.send).await_args_list.count(call(StreamClosed(1))) == 1
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_frame_closes_once(stream: WSStream) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    await stream.app_send({"type": "websocket.accept"})
    stream.app_put = AsyncMock()
    stream.send = AsyncMock()

    # A client frame without a mask triggers a protocol error in wsproto.
    await stream.handle(Data(1, b"\x81\x00"))
    assert stream.app_state == AppState.CLOSED
    await stream.handle(StreamClosed(1))
    await stream.app_send(None)
    assert as_async_mock(stream.send).await_args_list == [
        call(EndData(1, wait_for_flush=False, data=b"\x88\x02\x03\xea")),
        call(StreamClosed(1)),
    ]
    stream.app_put.assert_awaited_once()
    message = stream.app_put.await_args.args[0]
    assert message["type"] == "websocket.disconnect"
    assert message["code"] == 1002
    assert message["reason"]
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnect_during_close_reply(stream: WSStream) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    await stream.app_send({"type": "websocket.accept"})
    stream.app_put = AsyncMock()

    async def disconnect(event: EndData) -> None:
        await stream.handle(StreamClosed(event.stream_id))

    stream.send = AsyncMock(side_effect=disconnect)
    client = WSConnection(ConnectionType.CLIENT)
    await stream.handle(Data(1, client.send(CloseConnection(code=1001, reason="leaving"))))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1001, "reason": "leaving"}
    )
    as_async_mock(stream.send).assert_awaited_once()
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_incoming_control_frames(stream: WSStream, automatic: bool) -> None:
    stream.config.handle_ws_ping = automatic
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    await stream.app_send({"type": "websocket.accept"})
    stream.app_put = AsyncMock()
    stream.send = AsyncMock()
    client = WSConnection(ConnectionType.CLIENT)
    await stream.handle(Data(1, client.send(Ping(payload=b"p")) + client.send(Pong(payload=b"q"))))
    if automatic:
        as_async_mock(stream.send).assert_awaited_once_with(
            Data(1, b"\x8a\x01p", automatic_pong=True)
        )
        stream.app_put.assert_not_awaited()
    else:
        as_async_mock(stream.send).assert_not_awaited()
        assert stream.app_put.await_args_list == [
            call({"type": "websocket.ping", "data": b"p"}),
            call({"type": "websocket.pong", "data": b"q"}),
        ]


@pytest.mark.asyncio
async def test_send_accept(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
    assert stream.app_state == AppState.CONNECTED
    stream.send.assert_called()  # type: ignore
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=[], status_code=200))
    ]


@pytest.mark.asyncio
async def test_send_accept_with_additional_headers(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(
        cast(
            WebsocketAcceptEvent,
            {"type": "websocket.accept", "headers": [(b"additional", b"header")]},
        )
    )
    assert stream.app_state == AppState.CONNECTED
    stream.send.assert_called()  # type: ignore
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=[(b"additional", b"header")], status_code=200))
    ]


@pytest.mark.asyncio
async def test_send_reject(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    stream.app_put = AsyncMock()
    await stream.app_send(
        cast(
            WebsocketResponseStartEvent,
            {"type": "websocket.http.response.start", "status": 200, "headers": []},
        ),
    )
    assert stream.app_state == AppState.RESPONSE
    await stream.app_send(
        cast(WebsocketResponseBodyEvent, {"type": "websocket.http.response.body", "body": b"Body"})
    )
    assert stream.app_state == AppState.CLOSED  # type: ignore
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1005, "reason": None}
    )
    stream.send.assert_called()
    assert stream.send.call_args_list == [
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Body(stream_id=1, data=b"Body")),
        call(EndBody(stream_id=1)),
    ]
    stream.config._log.access.assert_called()


@pytest.mark.asyncio
async def test_reject_during_spawn(stream: WSStream) -> None:
    stream.app_put = None
    put = AsyncMock()

    async def spawn_app(*args: Any) -> AsyncMock:
        await stream.app_send({"type": "websocket.close", "code": 1000, "reason": None})
        return put

    stream.task_group.spawn_app.side_effect = spawn_app  # type: ignore
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "CONNECT", b"/", ConnectionState({}))
    )
    await stream.handle(StreamClosed(1))
    assert put.await_args_list == [
        call({"type": "websocket.connect"}),
        call({"type": "websocket.disconnect", "code": 1005, "reason": None}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("trailers", [False, True])
@pytest.mark.parametrize("version", ["1.1", "2"])
async def test_rejection_closes_after_last_part(
    stream: WSStream, trailers: bool, version: str
) -> None:
    headers = [
        (b"connection", b"upgrade"),
        (b"upgrade", b"websocket"),
        (b"sec-websocket-version", b"13"),
        (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
    ]
    if version == "2":
        headers = [(b"sec-websocket-version", b"13")]
    await stream.handle(Request(1, headers, version, "GET", b"/", ConnectionState({})))
    stream.app_put = AsyncMock()
    await stream.app_send(
        {
            "type": "websocket.http.response.start",
            "status": 403,
            "reason": "Denied",
            "headers": [],
            "trailers": trailers,
        }
    )
    await stream.app_send(
        {"type": "websocket.http.response.body", "body": b"first", "more_body": True}
    )
    assert not stream.idle
    await stream.app_send(
        {"type": "websocket.http.response.zerocopysend", "file": 42, "offset": 3, "count": 7}
    )
    expected = [
        call(Response(stream_id=1, headers=[], status_code=403, reason="Denied")),
        call(Body(stream_id=1, data=b"first")),
        call(ZeroCopySend(stream_id=1, file=42, offset=3, count=7)),
    ]
    if trailers:
        await stream.app_send(
            {
                "type": "websocket.http.response.trailers",
                "headers": [(b"x-a", b"1")],
                "more_trailers": True,
            }
        )
        assert not stream.idle
        stream.app_put.assert_not_awaited()
        assert as_async_mock(stream.send).await_args_list == expected
        await stream.app_send(
            {"type": "websocket.http.response.trailers", "headers": [(b"x-b", b"2")]}
        )
        expected.append(call(TrailerHeadersSend(1, [(b"x-a", b"1"), (b"x-b", b"2")])))
    else:
        expected.append(call(EndBody(stream_id=1)))
    assert as_async_mock(stream.send).await_args_list == expected
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1005, "reason": None}
    )
    await stream.app_send(None)
    await stream.app_send(None)
    assert stream.app_state == AppState.CLOSED
    assert as_async_mock(stream.send).await_args_list == [
        *expected,
        call(StreamClosed(stream_id=1)),
    ]
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
async def test_fragmented_message_with_control_frames(stream: WSStream) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
    await stream.app_send(
        {"type": "websocket.send", "text": "a", "bytes": None, "message_finished": False}
    )
    await stream.app_send({"type": "websocket.ping", "data": b"p"})
    await stream.app_send({"type": "websocket.pong", "data": b"q"})
    await stream.app_send({"type": "websocket.send", "text": "b", "bytes": None})
    await stream.app_send({"type": "websocket.close", "code": 1000, "reason": None})
    await stream.app_send(None)
    assert stream.app_state == AppState.CLOSING
    client = WSConnection(ConnectionType.CLIENT)
    await stream.handle(Data(1, client.send(CloseConnection(code=1000))))
    assert as_async_mock(stream.send).await_args_list == [
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Data(1, b"\x01\x01a")),
        call(Data(1, b"\x89\x01p")),
        call(Data(1, b"\x8a\x01q")),
        call(Data(1, b"\x80\x01b")),
        call(EndData(1, data=b"\x88\x02\x03\xe8")),
        call(StreamClosed(stream_id=1)),
    ]
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_server_name(stream: WSStream) -> None:
    stream.config.server_names = ["hypercorn"]
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"host", b"example.com"), (b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    assert stream.send.call_args_list == [  # type: ignore
        call(
            Response(
                stream_id=1,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=404,
            )
        ),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]
    # This shouldn't error
    await stream.handle(Data(stream_id=1, data=b"Body"))


@pytest.mark.asyncio
async def test_send_app_error_handshake(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(None)
    stream.send.assert_called()  # type: ignore
    assert stream.send.call_args_list == [  # type: ignore
        call(
            Response(
                stream_id=1,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=500,
            )
        ),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]
    stream.config._log.access.assert_called()  # type: ignore


@pytest.mark.asyncio
async def test_send_app_error_connected(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
    await stream.app_send(None)
    stream.send.assert_called()  # type: ignore
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(EndData(1, wait_for_flush=False, data=b"\x88\x02\x03\xf3")),
        call(StreamClosed(stream_id=1)),
    ]
    stream.config._log.access.assert_called()  # type: ignore


@pytest.mark.asyncio
async def test_peer_ends_stream_without_websocket_close(stream: WSStream) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "CONNECT", b"/", ConnectionState({}))
    )
    await stream.app_send({"type": "websocket.accept"})
    stream.app_put = AsyncMock()
    await stream.handle(EndBody(1))
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1006, "reason": None}
    )
    await stream.handle(StreamClosed(1))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once()
    assert as_async_mock(stream.send).await_args_list.count(call(StreamClosed(1))) == 1
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [True, False])
async def test_close_timeout_asyncio(reply: bool) -> None:
    async with asyncio.timeout(2), TaskGroup(asyncio.get_running_loop()) as tasks:
        await check_close_timeout(WorkerContext(None), tasks, reply)


@pytest.mark.trio
@pytest.mark.parametrize("reply", [True, False])
async def test_close_timeout_trio(reply: bool) -> None:
    import trio

    from hypercorn.trio.task_group import TaskGroup as TrioTasks
    from hypercorn.trio.worker_context import WorkerContext as TrioContext

    with trio.fail_after(2):
        async with TrioTasks() as tasks:
            await check_close_timeout(TrioContext(None), tasks, reply)


async def check_close_timeout(
    context: WorkerContextProtocol, tasks: TaskGroupProtocol, reply: bool
) -> None:
    # A real reply must release the timer without delaying task group exit.
    config = Config.from_mapping(websocket_close_timeout=60 if reply else 0.02)
    put, send = AsyncMock(), AsyncMock()
    stream = WSStream(AsyncMock(), config, context, AsyncMock(), False, None, None, send, 1)
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "CONNECT", b"/", ConnectionState({}))
    )
    stream.task_group = tasks
    stream.app_put = put
    await stream.app_send({"type": "websocket.accept", "headers": [], "subprotocol": None})
    await stream.app_send({"type": "websocket.close", "code": 1000, "reason": "done"})
    put.assert_not_awaited()
    client = WSConnection(ConnectionType.CLIENT)
    frame = Data(1, client.send(CloseConnection(code=1001, reason="bye")))
    if reply:
        await stream.handle(frame)
    else:
        await stream._finished.wait()
        await stream.handle(frame)  # Late reply after the deadline.
    await stream.handle(StreamClosed(1))
    await stream.app_send(None)
    put.assert_awaited_once_with(
        {
            "type": "websocket.disconnect",
            "code": 1001 if reply else 1006,
            "reason": "bye" if reply else None,
        }
    )
    assert send.await_args_list[-1] == call(StreamClosed(1, abort=not reply))
    assert len(send.await_args_list) == 3


@pytest.mark.asyncio
async def test_server_close_receives_peer_reply(stream: WSStream) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    await stream.app_send({"type": "websocket.accept"})
    stream.app_put = AsyncMock()
    await stream.app_send({"type": "websocket.close", "code": 1000, "reason": "finished"})
    # Report the peer's reply, which can differ from the local close frame.
    stream.app_put.assert_not_awaited()
    client = WSConnection(ConnectionType.CLIENT)
    client.receive_data(as_async_mock(stream.send).await_args_list[-1].args[0].data)
    assert list(client.events()) == [CloseConnection(code=1000, reason="finished")]
    await stream.handle(Data(1, client.send(CloseConnection(code=1001, reason="bye"))))
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1001, "reason": "bye"}
    )
    await stream.handle(StreamClosed(1))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once()
    assert as_async_mock(stream.send).await_args_list.count(call(StreamClosed(1))) == 1
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [EndBody(1), StreamClosed(1)])
async def test_server_close_without_reply(stream: WSStream, end: EndBody | StreamClosed) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    await stream.app_send({"type": "websocket.accept"})
    stream.app_put = AsyncMock()
    await stream.app_send({"type": "websocket.close", "code": 1000, "reason": None})
    await stream.handle(end)
    await stream.handle(StreamClosed(1))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1006, "reason": None}
    )
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
async def test_send_connection(stream: WSStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
    await stream.app_send(cast(WebsocketSendEvent, {"type": "websocket.send", "text": "hello"}))
    await stream.app_send(cast(WebsocketCloseEvent, {"type": "websocket.close"}))
    stream.send.assert_called()  # type: ignore
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Data(stream_id=1, data=b"\x81\x05hello")),
        call(EndData(1, data=b"\x88\x02\x03\xe8")),
    ]


@pytest.mark.asyncio
async def test_pings(stream: WSStream) -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    stream.config.websocket_ping_interval = 0.1
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"sec-websocket-version", b"13")],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    async with TaskGroup(event_loop) as task_group:
        stream.task_group = task_group
        await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
        stream.app_put = AsyncMock()
        await asyncio.sleep(0.15)
        assert stream.send.call_args_list == [  # type: ignore
            call(Response(stream_id=1, headers=[], status_code=200)),
            call(Data(stream_id=1, data=b"\x89\x00")),
            call(Data(stream_id=1, data=b"\x89\x00")),
        ]
        await stream.handle(StreamClosed(stream_id=1))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, message_type",
    [
        (AppState.HANDSHAKE, "websocket.send"),
        (AppState.RESPONSE, "websocket.accept"),
        (AppState.RESPONSE, "websocket.send"),
        (AppState.CONNECTED, "websocket.http.response.start"),
        (AppState.CONNECTED, "websocket.http.response.body"),
        (AppState.CLOSED, "websocket.send"),
        (AppState.CLOSED, "websocket.http.response.start"),
        (AppState.CLOSED, "websocket.http.response.body"),
    ],
)
async def test_send_invalid_message_given_state(
    stream: WSStream, state: AppState, message_type: str
) -> None:
    stream.app_state = state
    with pytest.raises(UnexpectedMessageError):
        await stream.app_send({"type": message_type})  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, headers, body",
    [
        ("201 NO CONTENT", [], b""),  # Status should be int
        (200, [("X-Foo", "foo")], b""),  # Headers should be bytes
        (200, [], "Body"),  # Body should be bytes
    ],
)
async def test_send_invalid_http_message(
    stream: WSStream, status: Any, headers: Any, body: Any
) -> None:
    stream.connection = Mock()
    stream.app_state = AppState.HANDSHAKE
    stream.scope = {"method": "GET"}  # type: ignore
    with pytest.raises((TypeError, ValueError)):
        await stream.app_send(
            cast(
                WebsocketResponseStartEvent,
                {"type": "websocket.http.response.start", "headers": headers, "status": status},
            ),
        )
        await stream.app_send(
            cast(WebsocketResponseBodyEvent, {"type": "websocket.http.response.body", "body": body})
        )


@pytest.mark.parametrize(
    "state, idle",
    [(state, False) for state in AppState if state != AppState.CLOSED] + [(AppState.CLOSED, True)],
)
def test_stream_idle(stream: WSStream, state: AppState, idle: bool) -> None:
    stream.app_state = state
    assert stream.idle is idle


@pytest.mark.asyncio
async def test_socket_closure(stream: WSStream) -> None:
    stream.connection = WSConnection(ConnectionType.SERVER)
    await stream.handle(
        Request(
            stream_id=1,
            http_version="1.1",
            headers=[
                (b"connection", b"upgrade, keep-alive"),
                (b"sec-websocket-version", b"13"),
                (b"upgrade", b"websocket"),
                (b"sec-websocket-key", b"UnQ3lpJAH6j2PslA993iKQ=="),
            ],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    stream.app_put.reset_mock()  # type: ignore # Remove the connect event
    assert not stream.closed
    await stream.handle(StreamClosed(stream_id=1))
    assert stream.closed
    await stream.handle(StreamClosed(stream_id=1))
    assert stream.closed
    # It is important that the disconnect message has only been sent
    # once.
    assert stream.app_put.call_args_list == [
        call({"type": "websocket.disconnect", "code": 1006, "reason": None})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [AppState.HANDSHAKE, AppState.CONNECTED, AppState.RESPONSE])
async def test_cleanup_after_disconnect(stream: WSStream, state: AppState) -> None:
    await stream.handle(
        Request(1, [(b"sec-websocket-version", b"13")], "2", "GET", b"/", ConnectionState({}))
    )
    if state == AppState.CONNECTED:
        await stream.app_send({"type": "websocket.accept"})
    elif state == AppState.RESPONSE:
        await stream.app_send(
            {"type": "websocket.http.response.start", "status": 403, "headers": []}
        )
    assert stream.app_state == state
    stream.app_put = AsyncMock()
    stream.send.reset_mock()  # type: ignore
    await stream.handle(StreamClosed(stream_id=1))
    await stream.handle(StreamClosed(stream_id=1))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once_with(
        {"type": "websocket.disconnect", "code": 1006, "reason": None}
    )
    stream.send.assert_not_called()  # type: ignore
    as_async_mock(stream.config.log.access).assert_awaited_once()


@pytest.mark.asyncio
async def test_closed_app_send_raises(stream: WSStream) -> None:
    stream.closed = True
    with pytest.raises(ClientDisconnectedError):
        await stream.app_send(cast(WebsocketAcceptEvent, {"type": "websocket.accept"}))
