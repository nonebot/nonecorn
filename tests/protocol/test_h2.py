from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, call, Mock, patch

import pytest
from h2.connection import H2Connection
from h2.events import (
    ConnectionTerminated,
    DataReceived,
    ResponseReceived,
    StreamEnded,
    StreamReset,
    TrailersReceived,
)
from h2.settings import SettingCodes

from hypercorn.asyncio.worker_context import EventWrapper, WorkerContext
from hypercorn.config import Config
from hypercorn.events import Closed, Event, RawData
from hypercorn.protocol.events import Body, EndBody, Response, StreamClosed, TrailerHeadersSend
from hypercorn.protocol.h2 import (
    BUFFER_HIGH_WATER,
    BUFFER_LOW_WATER,
    BufferCompleteError,
    H2Protocol,
    StreamBuffer,
)
from hypercorn.typing import ConnectionState


@pytest.mark.asyncio
async def test_stream_buffer_push_and_pop() -> None:
    event_loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()

    stream_buffer = StreamBuffer(EventWrapper)

    async def _push_over_limit() -> bool:
        await stream_buffer.push(b"a" * (BUFFER_HIGH_WATER + 1))
        return True

    task = event_loop.create_task(_push_over_limit())
    await asyncio.sleep(0)  # Allow the push to run
    assert not task.done()  # Blocked as over high water
    await stream_buffer.pop(BUFFER_HIGH_WATER // 4)
    await asyncio.sleep(0)
    assert not task.done()  # Blocked as over low water
    await stream_buffer.pop(BUFFER_HIGH_WATER // 2)
    assert (await task) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("first_pop", [0, BUFFER_HIGH_WATER // 4, BUFFER_LOW_WATER - 1])
async def test_stream_buffer_push_blocks_until_below_low_water(first_pop: int) -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    task = asyncio.create_task(stream_buffer.push(b"a" * (BUFFER_HIGH_WATER + 1)))
    await asyncio.sleep(0)
    assert not task.done()  # Over high water

    await stream_buffer.pop(first_pop)
    await stream_buffer.pop(len(stream_buffer.buffer) - BUFFER_LOW_WATER)
    await asyncio.sleep(0)
    assert not task.done()  # Exactly at low water

    await stream_buffer.pop(1)
    await task  # Below low water


@pytest.mark.asyncio
async def test_stream_buffer_push_blocked_after_previous_drain() -> None:
    stream_buffer = StreamBuffer(EventWrapper)
    await stream_buffer.push(b"a" * 10)
    await stream_buffer.pop(10)  # Drained below low water with no producer waiting

    task = asyncio.create_task(stream_buffer.push(b"a" * (4 * BUFFER_HIGH_WATER)))
    await asyncio.sleep(0)
    assert not task.done()  # A stale resume signal must not bypass the high water mark
    await stream_buffer.pop(4 * BUFFER_HIGH_WATER)
    await task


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
async def test_initial_http2_limits() -> None:
    config = Config.from_mapping(
        h2_max_concurrent_streams=17,
        h2_max_header_list_size=32001,
        h2_max_inbound_frame_size=32769,
        h2_initial_window_size=131072,
    )
    send = AsyncMock()
    protocol = H2Protocol(
        Mock(), config, WorkerContext(None), Mock(), ConnectionState({}), False, None, None, send
    )
    client = H2Connection()
    client.initiate_connection()
    await protocol.initiate()
    client.receive_data(send.call_args.args[0].data)
    assert client.remote_settings.max_concurrent_streams == 17
    assert client.remote_settings.max_header_list_size == 32001
    assert client.max_outbound_frame_size == 32769
    assert client.remote_settings.initial_window_size == 131072
    connection = protocol.connection
    connection.receive_data(client.data_to_send())
    assert connection.decoder.max_header_list_size == 32001
    assert connection.max_inbound_frame_size == 32769
    client.send_headers(
        1, [(":method", "POST"), (":path", "/"), (":authority", "test"), (":scheme", "http")]
    )
    client.send_data(1, b"a" * 32769, end_stream=True)
    connection.receive_data(client.data_to_send())
    assert connection.streams[1].inbound_flow_control_window == 131072 - 32769


@pytest.mark.asyncio
@pytest.mark.parametrize("upgrade", [False, True])
async def test_reduced_window_before_settings_ack(upgrade: bool) -> None:
    send = AsyncMock()
    protocol = H2Protocol(
        Mock(),
        Config.from_mapping(h2_initial_window_size=16384),
        WorkerContext(None),
        Mock(),
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    client = H2Connection()
    if upgrade:
        await protocol.initiate(settings=client.initiate_upgrade_connection())
        stream_id = 3
    else:
        client.initiate_connection()
        await protocol.initiate()
        stream_id = 1
    settings = send.call_args.args[0].data
    headers = [(":method", "POST"), (":path", "/"), (":authority", "test"), (":scheme", "http")]
    client.send_headers(stream_id, headers)
    client.send_data(stream_id, b"a" * 16384)
    client.send_data(stream_id, b"b")
    connection = protocol.connection
    events = connection.receive_data(client.data_to_send())
    assert connection.streams[stream_id].inbound_flow_control_window == 65535 - 16385
    for event in events:
        if isinstance(event, DataReceived):
            connection.acknowledge_received_data(event.flow_controlled_length, event.stream_id)

    client.receive_data(settings)
    assert client.remote_settings.initial_window_size == 16384
    await protocol.handle(RawData(data=client.data_to_send()))
    assert connection.local_settings.initial_window_size == 16384
    if upgrade:
        assert connection.streams[1].inbound_flow_control_window == 16384
    # Processed bytes must be credited even if the old window's threshold wasn't reached.
    client.receive_data(send.call_args.args[0].data)
    assert client.local_flow_control_window(stream_id) == 16384
    client.send_data(stream_id, b"c", end_stream=True)
    client.send_headers(stream_id + 2, headers)
    connection.receive_data(client.data_to_send())
    assert connection.streams[stream_id + 2].inbound_flow_control_window == 16384


@pytest.mark.asyncio
@pytest.mark.parametrize("before_ack", [False, True])
async def test_zero_initial_window(before_ack: bool) -> None:
    client = H2Connection()
    client.initiate_connection()
    headers = [(":method", "POST"), (":path", "/"), (":authority", "test"), (":scheme", "http")]
    if before_ack:
        client.send_headers(1, headers)
        client.send_data(1, b"early")
    initial = client.data_to_send()

    async def send(event: Event) -> None:
        assert not isinstance(event, Closed)
        if isinstance(event, RawData):
            client.receive_data(event.data)

    tasks = Mock()
    tasks.spawn_app = AsyncMock(return_value=AsyncMock())
    protocol = H2Protocol(
        Mock(),
        Config.from_mapping(h2_initial_window_size=0),
        WorkerContext(None),
        tasks,
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    await protocol.initiate()
    assert client.remote_settings.initial_window_size == 0
    await protocol.handle(RawData(data=initial))
    if not before_ack:
        client.send_headers(1, headers)
        assert client.local_flow_control_window(1) == 0
    await protocol.handle(RawData(data=client.data_to_send()))
    # Send more than one window so both the initial grant and replenishment matter.
    remaining = 150000
    while remaining:
        size = min(remaining, client.local_flow_control_window(1), client.max_outbound_frame_size)
        assert size > 0
        remaining -= size
        client.send_data(1, b"x" * size, end_stream=remaining == 0)
        await protocol.handle(RawData(data=client.data_to_send()))
    messages = [c.args[0] for c in tasks.spawn_app.return_value.await_args_list]
    assert sum(len(m["body"]) for m in messages) == 150000 + (5 if before_ack else 0)
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
async def test_eof_stops_send_task() -> None:
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        Mock(),
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    await protocol.initiate()
    task = asyncio.create_task(protocol.send_task())
    await asyncio.sleep(0)
    await protocol.handle(RawData(b""))
    await asyncio.wait_for(task, 1)
    assert protocol.closed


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
    assert protocol.send.call_args_list[-1] == call(Closed())  # type: ignore
    assert protocol.closed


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
async def test_grpc_trailers_only_end_on_headers() -> None:
    client = H2Connection()
    client.initiate_connection()
    client.send_headers(
        1,
        [
            (":method", "POST"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
            ("content-type", "application/grpc"),
            ("te", "trailers"),
        ],
        end_stream=True,
    )
    received = []

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            received.extend(client.receive_data(event.data))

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
    await protocol.handle(RawData(client.data_to_send()))
    received.clear()
    stream = protocol.streams[1]
    await stream.app_send(
        {
            "type": "http.response.trailers",
            "headers": [(b"content-type", b"application/grpc")],
            "more_trailers": True,
        }
    )
    assert not received
    await stream.app_send({"type": "http.response.trailers", "headers": [(b"grpc-status", b"7")]})
    await stream.app_send(None)
    assert [type(frame) for frame in received] == [ResponseReceived, StreamEnded]
    assert received[0].stream_ended is received[1]
    assert (b"grpc-status", b"7") in received[0].headers
    assert not protocol.streams and not protocol.stream_buffers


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
        client.send_data(stream_id, b"Hello")
        client.send_headers(stream_id, [(b"x-trailer", b"value")], end_stream=True)
        protocol.send.assert_awaited()  # type: ignore
        await protocol.handle(RawData(data=client.data_to_send()))
        protocol.send.assert_awaited()  # type: ignore
        send_task.cancel()
