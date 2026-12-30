from __future__ import annotations

from unittest.mock import AsyncMock, call, Mock, patch

import pytest
from aioquic.h3.connection import ErrorCode
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.events import QuicEvent, StopSendingReceived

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
from hypercorn.protocol.h3 import H3Protocol, StopReceived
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
    stop = StopReceived(stream_id=0, error_code=0)
    connection.handle_event.return_value = [] if isinstance(stop, QuicEvent) else [stop]
    await protocol.context.terminated.set()
    await protocol.handle(StopSendingReceived(stream_id=0, error_code=0))
    first.handle.assert_awaited_once_with(StreamClosed(0))
    if hasattr(connection, "send_goaway"):
        connection.send_goaway.assert_not_called()
    await protocol.stream_send(StreamClosed(4))
    await protocol.stream_send(StreamClosed(4))
    second.handle.assert_awaited_once_with(StreamClosed(4))
    if hasattr(connection, "terminate_request"):
        assert connection.terminate_request.call_args_list == [call(0), call(4)]
    if hasattr(connection, "send_goaway"):
        connection.send_goaway.assert_called_once_with()
    assert not protocol.streams


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_websocket_timeout_stops_only_its_request(
    h3: tuple[H3Protocol, Mock], legacy: bool
) -> None:
    protocol, connection = h3
    quic = Mock()
    protocol.quic = quic
    if legacy:
        del connection.terminate_request
    else:
        connection.terminate_request = Mock()
    stream, other = AsyncMock(), AsyncMock()
    protocol.streams.update({0: stream, 4: other})
    await protocol.stream_send(StreamClosed(0, abort=True))
    assert protocol.streams == {4: other}
    stream.handle.assert_awaited_once_with(StreamClosed(0))
    if legacy:
        quic.stop_stream.assert_called_once_with(0, ErrorCode.H3_REQUEST_CANCELLED)
    else:
        connection.terminate_request.assert_called_once_with(0)
        quic.stop_stream.assert_not_called()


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
async def test_server_push(h3: tuple[H3Protocol, Mock]) -> None:
    protocol, connection = h3
    connection.send_push_promise.return_value = 3
    headers = [(b":scheme", b"https"), (b":authority", b"test")]
    with patch("hypercorn.protocol.h3.HTTPStream", autospec=True) as stream:
        await protocol.stream_send(Request(0, headers, "3", "GET", b"/asset", ConnectionState({})))
        connection.send_push_promise.assert_called_once()
        assert stream.return_value.handle.await_args_list[-1] == call(EndBody(3))
        assert 3 in protocol.streams
