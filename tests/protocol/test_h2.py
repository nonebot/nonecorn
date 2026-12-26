from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, call, Mock, patch

import pytest
from h2.connection import H2Connection
from h2.events import ConnectionTerminated, DataReceived, StreamEnded, StreamReset, TrailersReceived
from h2.settings import SettingCodes

from hypercorn.asyncio.worker_context import EventWrapper, WorkerContext
from hypercorn.config import Config
from hypercorn.events import Closed, Event, RawData
from hypercorn.protocol.events import Body, EndBody, Response, StreamClosed, TrailerHeadersSend
from hypercorn.protocol.h2 import BUFFER_HIGH_WATER, BufferCompleteError, H2Protocol, StreamBuffer
from hypercorn.typing import ConnectionState


@pytest.mark.asyncio
async def test_stream_buffer_push_and_pop() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    stream_buffer = StreamBuffer(EventWrapper)

    async def _push_over_limit() -> bool:
        await stream_buffer.push(b"a" * (BUFFER_HIGH_WATER + 1))
        return True

    task = event_loop.create_task(_push_over_limit())
    assert not task.done()  # Blocked as over high water
    await stream_buffer.pop(BUFFER_HIGH_WATER // 4)
    assert not task.done()  # Blocked as over low water
    await stream_buffer.pop(BUFFER_HIGH_WATER // 4)
    assert (await task) is True


@pytest.mark.asyncio
async def test_stream_buffer_drain() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.push(b"a" * 10)

    async def _drain() -> bool:
        await stream_buffer.drain()
        return True

    task = event_loop.create_task(_drain())
    assert not task.done()  # Blocked
    await stream_buffer.pop(20)
    assert (await task) is True


@pytest.mark.asyncio
async def test_stream_buffer_closed() -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.close()
    await stream_buffer._is_empty.wait()
    await stream_buffer._paused.wait()
    assert True
    with pytest.raises(BufferCompleteError):
        await stream_buffer.push(b"a")


@pytest.mark.asyncio
async def test_stream_buffer_complete() -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.push(b"a" * 10)
    assert not stream_buffer.complete
    stream_buffer.set_complete()
    assert not stream_buffer.complete
    await stream_buffer.pop(20)
    assert stream_buffer.complete


@pytest.mark.asyncio
async def test_protocol_handle_protocol_error() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    await protocol.handle(RawData(data=b"broken nonsense\r\n\r\n"))
    protocol.send.assert_awaited()  # type: ignore
    assert protocol.send.call_args_list == [call(Closed())]  # type: ignore


@pytest.mark.asyncio
async def test_protocol_handle_ordinary_connect() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    client = H2Connection()
    client.initiate_connection()
    headers = [
        (":method", "CONNECT"),
        (":authority", "hypercorn"),
    ]
    client.send_headers(1, headers, end_stream=True)
    await protocol.handle(RawData(data=client.data_to_send()))
    protocol.send.assert_awaited()  # type: ignore
    events = client.receive_data(protocol.send.call_args_list[1].args[0].data)  # type: ignore
    assert isinstance(events[1], StreamReset)


@pytest.mark.asyncio
async def test_protocol_keep_alive_max_requests() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    protocol.config.keep_alive_max_requests = 0
    client = H2Connection()
    client.initiate_connection()
    headers = [
        (":method", "GET"),
        (":path", "/reqinfo"),
        (":authority", "hypercorn"),
        (":scheme", "https"),
    ]
    client.send_headers(1, headers, end_stream=True)
    await protocol.handle(RawData(data=client.data_to_send()))
    protocol.send.assert_awaited()  # type: ignore
    events = client.receive_data(protocol.send.call_args_list[1].args[0].data)  # type: ignore
    assert isinstance(events[-1], ConnectionTerminated)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["inline", "trailers", "reset", "disconnect"])
async def test_trailers_wait_for_flow_control(mode: str) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 3})
    client.send_headers(
        1,
        [
            (":method", "POST"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
            ("te", "trailers"),
        ],
        end_stream=True,
    )
    received: list[DataReceived | TrailersReceived | StreamEnded] = []
    first_chunk = asyncio.Event()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, (DataReceived, TrailersReceived, StreamEnded)):
                    received.append(frame)
                if isinstance(frame, DataReceived):
                    first_chunk.set()

    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(1, [(b"content-type", b"application/grpc")], 200))
    await protocol.stream_send(Body(1, b"abcdef"))
    headers = [(b"grpc-status", b"0")]
    final = EndBody(1, headers) if mode == "inline" else TrailerHeadersSend(1, headers)
    with patch.object(
        protocol.connection, "end_stream", wraps=protocol.connection.end_stream
    ) as end:
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            finish = tasks.create_task(protocol.stream_send(final))
            sender = tasks.create_task(protocol.send_task())
            await first_chunk.wait()
            assert len(received) == 1
            assert isinstance(received[0], DataReceived)
            assert received[0].data == b"abc"
            assert not finish.done()
            if mode == "disconnect":
                await protocol.handle(Closed())
            else:
                if mode == "reset":
                    client.reset_stream(1)
                else:
                    client.increment_flow_control_window(3, stream_id=1)
                await protocol.handle(RawData(data=client.data_to_send()))
            await finish
            sender.cancel()
        end.assert_not_called()

    assert 1 not in protocol.stream_buffers
    if mode in ("reset", "disconnect"):
        assert len(received) == 1
        return
    assert [type(frame) for frame in received] == [
        DataReceived,
        DataReceived,
        TrailersReceived,
        StreamEnded,
    ]
    assert isinstance(received[1], DataReceived)
    assert received[1].data == b"def"
    assert isinstance(received[2], TrailersReceived)
    assert received[2].headers == headers
    assert received[2].stream_ended is received[3]


@pytest.mark.asyncio
async def test_protocol_early_response() -> None:
    async with asyncio.TaskGroup() as task_group:
        protocol = H2Protocol(
            Mock(),
            Config(),
            WorkerContext(None),
            AsyncMock(),
            ConnectionState({}),
            False,
            None,
            None,
            AsyncMock(),
        )
        send_task = task_group.create_task(protocol.send_task())
        client = H2Connection()
        client.initiate_connection()
        stream_id = client.get_next_available_stream_id()
        headers = [
            (":method", "POST"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
            ("content-length", "5"),
        ]
        client.send_headers(stream_id, headers)
        await protocol.handle(RawData(data=client.data_to_send()))
        await protocol.stream_send(
            Response(stream_id=stream_id, status_code=400, headers=[(b"content-length", b"0")])
        )
        await protocol.stream_send(EndBody(stream_id=stream_id))
        await protocol.stream_send(StreamClosed(stream_id=stream_id))
        client.send_data(stream_id, b"Hello", end_stream=True)
        protocol.send.assert_awaited()  # type: ignore
        await protocol.handle(RawData(data=client.data_to_send()))
        protocol.send.assert_awaited()  # type: ignore
        send_task.cancel()
