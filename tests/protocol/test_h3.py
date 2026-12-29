from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from aioquic.h3.events import DataReceived

from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.protocol.events import Body, EndBody, EndData, StreamClosed
from hypercorn.protocol.h3 import H3Protocol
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

        async def close_on_data(event: Body) -> None:
            await protocol.stream_send(StreamClosed(event.stream_id))

        stream = AsyncMock()
        stream.handle.side_effect = close_on_data
        protocol.streams[0] = stream
        await protocol.handle(Mock())
        stream.handle.assert_awaited_once_with(Body(0, b"close"))
        assert 0 not in protocol.streams
