from __future__ import annotations

from unittest.mock import AsyncMock, call, Mock, patch

import pytest
from aioquic.h3.connection import ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived, ResetReceived, StopReceived
from aioquic.h3.exceptions import NoAvailablePushIDError
from aioquic.quic.events import StopSendingReceived, StreamDataReceived, StreamReset

from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.protocol.events import (
    Body,
    EndBody,
    EndData,
    Request,
    Response,
    StreamClosed,
    TrailerHeadersSend,
)
from hypercorn.protocol.h3 import H3Protocol
from hypercorn.protocol.http_stream import HTTPStream
from hypercorn.typing import ConnectionState


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event, expected_trailers",
    [
        (EndBody(0), None),
        (EndData(0), None),
        (EndData(0, wait_for_flush=False, data=b"\x88\x02\x03\xe8"), None),
        (EndBody(0, headers=[(b"grpc-status", b"0")]), [(b"grpc-status", b"0")]),
    ],
)
async def test_stream_end_sends_one_final_frame(
    event: EndBody | EndData, expected_trailers: list[tuple[bytes, bytes]] | None
) -> None:
    send = AsyncMock()
    with patch("hypercorn.protocol.h3.H3Connection", autospec=True) as connection:
        protocol = H3Protocol(
            AsyncMock(),
            Config(),
            WorkerContext(None),
            Mock(),
            ConnectionState({}),
            None,
            None,
            Mock(),
            send,
        )
        await protocol.stream_send(event)

    h3 = connection.return_value
    if expected_trailers is None:
        h3.send_headers.assert_not_called()
        data = event.data if isinstance(event, EndData) else b""
        h3.send_data.assert_called_once_with(0, data, end_stream=True)
    else:
        h3.send_data.assert_not_called()
        h3.send_headers.assert_called_once_with(0, expected_trailers, end_stream=True)
    send.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("end_stream", [False, True])
async def test_informational_before_final_response(end_stream: bool) -> None:
    # Exercise aioquic's actual HEADERS state machine in both directions.
    server_quic, client_quic = Mock(), Mock()
    for quic, is_client in [(server_quic, False), (client_quic, True)]:
        quic.configuration.is_client = is_client
        quic.is_closing.return_value = False
        quic.get_next_available_stream_id.side_effect = [2, 6, 10] if is_client else [3, 7, 11]
    put = AsyncMock()
    protocol = H3Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        Mock(spawn_app=AsyncMock(return_value=put)),
        ConnectionState({}),
        None,
        None,
        server_quic,
        AsyncMock(),
    )
    client = H3Connection(client_quic)
    client.send_headers(
        0,
        [
            (b":method", b"POST"),
            (b":path", b"/"),
            (b":authority", b"test"),
            (b":scheme", b"https"),
            (b"expect", b"100-continue"),
        ],
        end_stream=end_stream,
    )

    def packet(stream_id: int, data: bytes, end_stream: bool = False) -> StreamDataReceived:
        return StreamDataReceived(data=data, end_stream=end_stream, stream_id=stream_id)

    for sent in client_quic.send_stream_data.call_args_list:
        await protocol.handle(packet(*sent.args, **sent.kwargs))
    interim = []
    for sent in server_quic.send_stream_data.call_args_list:
        interim.extend(client.handle_event(packet(*sent.args, **sent.kwargs)))
    server_quic.send_stream_data.reset_mock()
    statuses = [
        dict(event.headers)[b":status"] for event in interim if isinstance(event, HeadersReceived)
    ]
    if end_stream:
        assert not statuses
    else:
        assert statuses == [b"100"]
        client.send_data(0, b"upload", end_stream=True)
        sent = client_quic.send_stream_data.call_args
        await protocol.handle(packet(*sent.args, **sent.kwargs))
        put.assert_any_await({"type": "http.request", "body": b"upload", "more_body": True})
    stream = protocol.streams[0]
    assert "http.response.priority" not in stream.scope["extensions"]
    await stream.app_send({"type": "http.response.informational", "status": 100})
    await stream.app_send({"type": "http.response.informational", "status": 102})
    await stream.app_send({"type": "http.response.early_hint", "links": [b"</a>"]})
    await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
    await stream.app_send({"type": "http.response.body", "body": b"ok", "more_body": False})
    received = []
    for sent in server_quic.send_stream_data.call_args_list:
        received.extend(client.handle_event(packet(*sent.args, **sent.kwargs)))
    headers = [event.headers for event in received if isinstance(event, HeadersReceived)]
    assert [dict(fields)[b":status"] for fields in headers] == [b"102", b"103", b"200"]
    assert (b"link", b"</a>") in headers[1]
    assert b"".join(event.data for event in received if isinstance(event, DataReceived)) == b"ok"
    assert received[-1].stream_ended


@pytest.mark.asyncio
async def test_close_frame_and_fin_in_same_event() -> None:
    with patch("hypercorn.protocol.h3.H3Connection", autospec=True) as connection:
        protocol = H3Protocol(
            AsyncMock(),
            Config(),
            WorkerContext(None),
            Mock(),
            ConnectionState({}),
            None,
            None,
            Mock(),
            AsyncMock(),
        )
        connection.return_value.handle_event.return_value = [
            DataReceived(data=b"close", stream_id=0, stream_ended=True)
        ]

        async def close_on_data(event: Body | StreamClosed) -> None:
            if isinstance(event, Body):
                await protocol.stream_send(StreamClosed(event.stream_id))

        stream = AsyncMock()
        stream.handle.side_effect = close_on_data
        protocol.streams[0] = stream
        await protocol.handle(Mock())
        assert stream.handle.await_args_list == [call(Body(0, b"close")), call(StreamClosed(0))]
        assert 0 not in protocol.streams


@pytest.fixture
def h3() -> tuple[H3Protocol, Mock]:
    with patch("hypercorn.protocol.h3.H3Connection", autospec=True) as connection:
        protocol = H3Protocol(
            AsyncMock(),
            Config(),
            WorkerContext(None),
            Mock(),
            ConnectionState({}),
            None,
            None,
            Mock(),
            AsyncMock(),
        )
        return protocol, connection.return_value


@pytest.mark.asyncio
async def test_stop_and_shutdown(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    first, second = AsyncMock(), AsyncMock()
    protocol.streams.update({0: first, 4: second})
    connection.handle_event.return_value = [StopReceived(stream_id=0, error_code=0)]
    await protocol.context.terminated.set()
    await protocol.handle(StopSendingReceived(stream_id=0, error_code=0))
    first.handle.assert_awaited_once_with(StreamClosed(0))
    connection.send_goaway.assert_not_called()
    await protocol.stream_send(StreamClosed(4))
    await protocol.stream_send(StreamClosed(4))
    second.handle.assert_awaited_once_with(StreamClosed(4))
    assert connection.terminate_request.call_args_list == [call(0), call(4)]
    connection.send_goaway.assert_called_once_with()
    assert not protocol.streams


@pytest.mark.asyncio
@pytest.mark.parametrize("websocket", [False, True])
async def test_reset_disconnects_only_its_stream(
    h3: tuple[H3Protocol, Mock], websocket: bool
) -> None:
    protocol, connection = h3
    put = AsyncMock()
    protocol.task_group = Mock(spawn_app=AsyncMock(return_value=put))
    other = AsyncMock()
    protocol.streams[4] = other
    headers = [(b":method", b"CONNECT" if websocket else b"POST"), (b":path", b"/")]
    if websocket:
        headers.extend([(b":protocol", b"websocket"), (b"sec-websocket-version", b"13")])
    connection.handle_event.return_value = [
        HeadersReceived(stream_id=0, stream_ended=False, headers=headers)
    ]
    await protocol.handle(Mock())
    if websocket:
        await protocol.streams[0].app_send(
            {"type": "websocket.accept", "subprotocol": None, "headers": []}
        )
        put.reset_mock()

    code = ErrorCode.H3_REQUEST_CANCELLED
    connection.handle_event.return_value = [ResetReceived(stream_id=0, error_code=code)]
    await protocol.handle(StreamReset(stream_id=0, error_code=code))
    assert protocol.streams == {4: other}

    # The peer may also stop the response after resetting the upload.
    connection.handle_event.return_value = [StopReceived(stream_id=0, error_code=code)]
    await protocol.handle(StopSendingReceived(stream_id=0, error_code=code))
    connection.terminate_request.assert_called_once_with(0)
    other.handle.assert_not_awaited()
    if websocket:
        put.assert_awaited_once_with({"type": "websocket.disconnect", "code": 1006, "reason": None})
    else:
        put.assert_awaited_once_with({"type": "http.disconnect"})


@pytest.mark.asyncio
async def test_websocket_timeout_stops_only_its_request(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    stream, other = AsyncMock(), AsyncMock()
    protocol.streams.update({0: stream, 4: other})
    await protocol.stream_send(StreamClosed(0, abort=True))
    assert protocol.streams == {4: other}
    stream.handle.assert_awaited_once_with(StreamClosed(0))
    connection.terminate_request.assert_called_once_with(0)


@pytest.mark.asyncio
async def test_trailers_and_trailers_only(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    stream = Mock(spec=HTTPStream)
    protocol.streams[0] = stream
    headers = [(b"x-trailer", b"value")]
    connection.handle_event.return_value = [
        HeadersReceived(headers=headers, stream_id=0, stream_ended=True)
    ]
    await protocol.handle(Mock())
    assert stream.handle.await_args_list == [call(TrailerHeadersSend(0, headers)), call(EndBody(0))]
    await protocol.stream_send(TrailerHeadersSend(0, headers))
    connection.send_headers.assert_called_once_with(0, headers, True)
    await protocol.stream_send(Response(4, [(b"grpc-status", b"7")], 200, end_stream=True))
    assert connection.send_headers.call_args.kwargs["end_stream"]
    assert (b"grpc-status", b"7") in connection.send_headers.call_args.args[1]
    connection.send_data.assert_not_called()


@pytest.mark.asyncio
async def test_websocket_tls(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    protocol.tls = {"spec_version": "0.3", "client_cert_chain": (), "tls_version": 0x0304}
    protocol.task_group = AsyncMock()
    connection.handle_event.return_value = [
        HeadersReceived(
            stream_id=0,
            stream_ended=False,
            headers=[
                (b":method", b"CONNECT"),
                (b":protocol", b"websocket"),
                (b":scheme", b"https"),
                (b":authority", b"localhost"),
                (b":path", b"/ws"),
                (b"sec-websocket-version", b"13"),
            ],
        )
    ]
    await protocol.handle(Mock())
    scope = protocol.streams[0].scope
    assert scope["scheme"] == "wss"
    assert scope["extensions"]["tls"] == protocol.tls
    assert scope["extensions"]["tls"] is not protocol.tls


@pytest.mark.asyncio
async def test_server_push_when_supported(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    connection.send_push_promise.return_value = 3
    headers = [(b":scheme", b"https"), (b":authority", b"test")]
    with patch("hypercorn.protocol.h3.HTTPStream", autospec=True) as stream:
        await protocol.stream_send(Request(0, headers, "3", "GET", b"/asset", ConnectionState({})))
        connection.send_push_promise.assert_called_once()
        assert stream.return_value.handle.await_args_list[-1] == call(EndBody(3))
        assert 3 in protocol.streams


@pytest.mark.asyncio
async def test_unavailable_push_preserves_response(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    connection.send_push_promise.side_effect = NoAvailablePushIDError
    await protocol.stream_send(Request(0, [], "3", "GET", b"/asset", ConnectionState({})))
    assert not protocol.streams
    await protocol.stream_send(Body(0, b"main"))
    connection.send_data.assert_called_once_with(0, b"main", False)
