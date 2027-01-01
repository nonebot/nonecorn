from __future__ import annotations

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock, call, Mock, patch

import pytest
from h2.connection import H2Connection
from h2.errors import ErrorCodes
from h2.events import (
    ConnectionTerminated,
    DataReceived,
    InformationalResponseReceived,
    PushedStreamReceived,
    RemoteSettingsChanged,
    ResponseReceived,
    StreamEnded,
    StreamReset,
    TrailersReceived,
)
from h2.settings import SettingCodes
from wsproto import Connection as WSConnection, ConnectionType
from wsproto.events import CloseConnection, Ping, Pong, TextMessage

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.asyncio.task_group import TaskGroup
from hypercorn.asyncio.worker_context import EventWrapper, WorkerContext
from hypercorn.config import Config
from hypercorn.events import Closed, Event, RawData, Updated
from hypercorn.protocol.events import Body, EndBody, Response, StreamClosed, TrailerHeadersSend
from hypercorn.protocol.h2 import (
    BUFFER_HIGH_WATER,
    BUFFER_LOW_WATER,
    BufferCompleteError,
    H2Protocol,
    StreamBuffer,
)
from hypercorn.typing import ConnectionState, Scope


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
async def test_automatic_pong_at_high_water() -> None:
    buffer = StreamBuffer(EventWrapper)
    prefix = b"x" * (BUFFER_HIGH_WATER - 2)
    await buffer.push(prefix)
    async with asyncio.timeout(2):
        for i in range(256):
            await buffer.push(b"\x8a\x01" + bytes([i]), automatic_pong=True)
        assert len(buffer.buffer) == len(prefix) + 3

        # Once any bytes of a Pong have been sent, its remainder must not change.
        assert await buffer.pop(len(prefix) + 1) == prefix + b"\x8a"
        await buffer.push(b"\x8a\x01p", automatic_pong=True)
        buffer.set_complete(b"\x88\x02\x03\xe8")
        assert await buffer.pop(32) == b"\x01\xff\x8a\x01p\x88\x02\x03\xe8"
        assert buffer.complete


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
@pytest.mark.parametrize(
    "mode", ["default", "headers", "early", "same_batch", "override", "upgrade"]
)
async def test_priority_snapshot(mode: str) -> None:
    client = H2Connection()
    tasks = Mock()
    snapshots = []

    async def spawn_app(app: object, config: Config, scope: Scope, send: Callable) -> AsyncMock:
        assert scope["type"] == "http"
        # Capture the value before _create_stream returns, as an eager app would.
        snapshots.append(scope["extensions"]["http.response.priority"].copy())
        return AsyncMock()

    tasks.spawn_app = AsyncMock(side_effect=spawn_app)
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        tasks,
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    headers = [
        (b":method", b"GET"),
        (b":scheme", b"http"),
        (b":authority", b"test"),
        (b":path", b"/"),
    ]
    if mode == "upgrade":
        await protocol.initiate(headers, client.initiate_upgrade_connection())
        stream_id = 1
    else:
        client.initiate_connection()
        stream_id = 3
        if mode in {"early", "same_batch", "override"}:
            client.prioritize(3, weight=1)
            client.prioritize(3, weight=256, depends_on=1)
            if mode != "same_batch":
                await protocol.handle(RawData(client.data_to_send()))
        if mode in {"headers", "override"}:
            client.send_headers(
                3,
                headers,
                end_stream=True,
                priority_weight=101,
                priority_depends_on=1,
                priority_exclusive=True,
            )
        else:
            client.send_headers(3, headers, end_stream=True)
        await protocol.handle(RawData(client.data_to_send()))

    if mode in {"headers", "override"}:
        expected = {"weight": 101, "depends_on": 1}
    elif mode in {"early", "same_batch"}:
        expected = {"weight": 256, "depends_on": 1}
    else:
        expected = {"weight": 16, "depends_on": 0}
    assert snapshots == [expected]
    scope = tasks.spawn_app.await_args.args[2]
    with patch.object(
        protocol.priority, "reprioritize", wraps=protocol.priority.reprioritize
    ) as update:
        client.prioritize(stream_id, weight=42)
        await protocol.handle(RawData(client.data_to_send()))
        update.assert_called_once_with(
            stream_id=stream_id, depends_on=None, weight=42, exclusive=False
        )
    assert scope["extensions"]["http.response.priority"] == expected
    assert not protocol._pending_priorities
    client.send_headers(stream_id + 2, headers, end_stream=True)
    await protocol.handle(RawData(client.data_to_send()))
    assert snapshots == [expected, {"weight": 16, "depends_on": 0}]
    await protocol.handle(Closed())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["default", "placeholder", "early", "many_priorities", "during_promise"]
)
async def test_push_priority(mode: str) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.send_headers(
        7,
        [(":method", "GET"), (":scheme", "https"), (":authority", "test"), (":path", "/")],
        end_stream=True,
    )
    if mode in {"early", "many_priorities"}:
        client.prioritize(2, weight=101, depends_on=0)
        if mode == "many_priorities":
            # Cross the old 256-entry snapshot limit before promising stream 2.
            for stream_id in range(9, 9 + 2 * 256, 2):
                client.prioritize(stream_id, weight=32)
    elif mode == "placeholder":
        # A dependency can create a tree node for 2 without prioritizing 2 itself.
        client.prioritize(9, weight=32, depends_on=2)
    promises = []

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, PushedStreamReceived):
                    promises.append((frame.parent_stream_id, frame.pushed_stream_id))
                    if mode == "during_promise":
                        client.prioritize(2, weight=101, depends_on=0)
                        await protocol.handle(RawData(client.data_to_send()))

    tasks = Mock(spawn_app=AsyncMock(return_value=AsyncMock()))
    protocol = H2Protocol(
        Mock(), Config(), WorkerContext(None), tasks, ConnectionState({}), True, None, None, send
    )
    await protocol.handle(RawData(client.data_to_send()))
    await protocol.streams[7].app_send(
        {"type": "http.response.push", "path": "/asset", "headers": []}
    )
    assert promises == [(7, 2)]
    scope = tasks.spawn_app.await_args.args[2]
    assert scope["path"] == "/asset"
    explicit = mode in {"early", "many_priorities", "during_promise"}
    expected = {"weight": 101, "depends_on": 0} if explicit else {"weight": 16, "depends_on": 7}
    assert 2 not in protocol._pending_priorities

    # A dependent push cannot run while its parent is ready to send.
    protocol.priority.unblock(7)
    protocol.priority.unblock(2)
    ready = [next(protocol.priority) for _ in range(8)]
    if explicit:
        # Root siblings with weights 101 and 16 must both run, favoring stream 2.
        assert ready.count(2) > ready.count(7) > 0
    else:
        assert set(ready) == {7}
    protocol.priority.block(7)
    assert next(protocol.priority) == 2
    assert scope["extensions"]["http.response.priority"] == expected
    client.prioritize(2, weight=42, depends_on=7)
    await protocol.handle(RawData(client.data_to_send()))
    assert 2 not in protocol._pending_priorities
    assert scope["extensions"]["http.response.priority"] == expected
    await protocol.handle(Closed())


@pytest.mark.asyncio
async def test_pending_priority_updates_and_cleanup() -> None:
    client = H2Connection()
    client.initiate_connection()
    tasks = Mock(spawn_app=AsyncMock(return_value=AsyncMock()))
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        tasks,
        ConnectionState({}),
        False,
        None,
        None,
        AsyncMock(),
    )
    for stream_id in range(1, 11, 2):
        client.prioritize(stream_id, weight=10)
    client.prioritize(1, weight=20)
    await protocol.handle(RawData(client.data_to_send()))
    assert len(protocol._pending_priorities) == 5
    assert protocol._pending_priorities[1] == (20, 0)
    client.send_headers(
        7,
        [(":method", "GET"), (":scheme", "http"), (":authority", "test"), (":path", "/")],
        end_stream=True,
    )
    await protocol.handle(RawData(client.data_to_send()))
    assert protocol._pending_priorities == {9: (10, 0)}
    await protocol.handle(Closed())
    assert not protocol._pending_priorities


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
    tasks = Mock()
    tasks.spawn_app = AsyncMock(return_value=AsyncMock())
    protocol = H2Protocol(
        Mock(),
        Config.from_mapping(h2_initial_window_size=16384),
        WorkerContext(None),
        tasks,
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
    async with asyncio.TaskGroup() as group:
        tasks.spawn.side_effect = lambda func, *args: group.create_task(func(*args))
        await protocol.handle(RawData(data=client.data_to_send()))
    assert connection.streams[stream_id].inbound_flow_control_window == 65535 - 16385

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
@pytest.mark.parametrize("early_size", [0, 5, 65534, 65535])
async def test_zero_initial_window(early_size: int) -> None:
    client = H2Connection()
    client.initiate_connection()
    headers = [(":method", "POST"), (":path", "/"), (":authority", "test"), (":scheme", "http")]
    if early_size:
        client.send_headers(1, headers)
        for offset in range(0, early_size, client.max_outbound_frame_size):
            size = min(early_size - offset, client.max_outbound_frame_size)
            client.send_data(1, b"e" * size)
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
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        tasks.spawn.side_effect = lambda func, *args: group.create_task(func(*args))
        await protocol.initiate()
        assert client.remote_settings.initial_window_size == 0
        await protocol.handle(RawData(data=initial))
        if not early_size:
            client.send_headers(1, headers)
            assert client.local_flow_control_window(1) == 0
        await protocol.handle(RawData(data=client.data_to_send()))
        # The SETTINGS ACK can arrive before the stream task delivers any DATA.
        assert client.streams[1].outbound_flow_control_window == 65535 - early_size
        await asyncio.sleep(0)
        # Delivery must restore usable credit even if the initial grant left
        # only one byte or no space at all. h2 batches updates at half a window.
        assert client.outbound_flow_control_window >= 32768
        assert client.local_flow_control_window(1) >= 32768
        # Send more than one window so both the initial grant and replenishment matter.
        remaining = 150000
        while remaining:
            size = min(
                remaining, client.local_flow_control_window(1), client.max_outbound_frame_size
            )
            assert size > 0
            remaining -= size
            client.send_data(1, b"x" * size, end_stream=remaining == 0)
            await protocol.handle(RawData(data=client.data_to_send()))
            await asyncio.sleep(0)  # Allow the stream to deliver data and return credit.
        messages = [c.args[0] for c in tasks.spawn_app.return_value.await_args_list]
        await protocol.handle(Closed())
    assert b"".join(m["body"] for m in messages) == b"e" * early_size + b"x" * 150000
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
async def test_transport_failure_does_not_write_goaway() -> None:
    send = AsyncMock()
    protocol = H2Protocol(
        Mock(), Config(), WorkerContext(None), Mock(), ConnectionState({}), False, None, None, send
    )
    await protocol.initiate()
    send.reset_mock()
    await protocol.handle(Closed())
    assert protocol.closed
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
async def test_protocol_handle_ordinary_connect(active: bool) -> None:
    send = AsyncMock()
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
    client = H2Connection()
    client.initiate_connection()
    if active:
        client.send_headers(
            1,
            [(":method", "GET"), (":scheme", "https"), (":authority", "test"), (":path", "/")],
            end_stream=True,
        )
    headers = [
        (":method", "CONNECT"),
        (":authority", "hypercorn"),
    ]
    client.send_headers(3, headers, end_stream=True)
    await protocol.handle(RawData(data=client.data_to_send()))
    frames = [c.args[0].data for c in send.await_args_list if isinstance(c.args[0], RawData)]
    events = client.receive_data(b"".join(frames))
    assert isinstance(events[-1], StreamReset)
    assert events[-1].stream_id == 3
    assert send.await_args == call(Updated(idle=not active))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit, mode", [(0, "h2"), (1, "h2"), (2, "h2"), (1, "upgrade"), (1, "before_ack")]
)
async def test_protocol_keep_alive_max_requests(limit: int, mode: str) -> None:
    client = H2Connection()
    headers = [
        (":method", "GET"),
        (":path", "/reqinfo"),
        (":authority", "hypercorn"),
        (":scheme", "https"),
    ]
    accepted = [1, 3] if limit == 2 else [1]
    events = []
    closed = asyncio.Event()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            events.extend(client.receive_data(event.data))
        elif isinstance(event, Closed):
            closed.set()

    tasks = Mock()
    tasks.spawn_app = AsyncMock(return_value=AsyncMock())
    protocol = H2Protocol(
        Mock(),
        Config.from_mapping(keep_alive_max_requests=limit),
        WorkerContext(None),
        tasks,
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        tasks.spawn.side_effect = lambda func: group.create_task(func())
        if mode == "upgrade":
            await protocol.initiate(
                [(k.encode(), v.encode()) for k, v in headers], client.initiate_upgrade_connection()
            )
        elif mode == "before_ack":
            client.initiate_connection()
            client.send_headers(1, headers, end_stream=True)
            early_request = client.data_to_send()
            await protocol.initiate()
            await protocol.handle(RawData(early_request))
            assert client.remote_settings.max_concurrent_streams > 0
        else:
            client.initiate_connection()
            await protocol.initiate()
            for stream_id in accepted:
                client.send_headers(stream_id, headers, end_stream=True)
        initial_data = client.data_to_send()
        # This request was already on the wire when the server announced the limit.
        client.send_headers(5, headers, end_stream=True)
        await protocol.handle(RawData(initial_data))
        assert client.remote_settings.max_concurrent_streams == 0
        assert not any(isinstance(e, ConnectionTerminated) for e in events)
        # Refuse the extra request before processing the ACK of the new limit.
        await protocol.handle(RawData(client.data_to_send()))
        assert tasks.spawn_app.await_count == len(accepted)
        assert [(e.stream_id, e.error_code) for e in events if isinstance(e, StreamReset)] == [
            (5, ErrorCodes.REFUSED_STREAM)
        ]
        for stream_id in reversed(accepted):
            assert not closed.is_set()
            stream = protocol.streams[stream_id]
            await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
            await stream.app_send({"type": "http.response.body", "body": b"ok", "more_body": False})
            await stream.app_send(None)
        await closed.wait()
    setting = SettingCodes.MAX_CONCURRENT_STREAMS
    limits = [
        e.changed_settings[setting].new_value
        for e in events
        if isinstance(e, RemoteSettingsChanged) and setting in e.changed_settings
    ]
    assert limits.count(0) == 1
    assert [e.stream_id for e in events if isinstance(e, StreamEnded)] == accepted[::-1]
    assert b"".join(e.data for e in events if isinstance(e, DataReceived)) == b"ok" * len(accepted)
    assert isinstance(events[-1], ConnectionTerminated)
    assert events[-1].last_stream_id == accepted[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_reset", [True, False])
async def test_request_limit_releases_abandoned_stream(peer_reset: bool) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.send_headers(
        1,
        [(":method", "GET"), (":authority", "test"), (":scheme", "https"), (":path", "/")],
        end_stream=True,
    )
    events = []

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            events.extend(client.receive_data(event.data))

    protocol = H2Protocol(
        Mock(),
        Config.from_mapping(keep_alive_max_requests=1),
        WorkerContext(None),
        AsyncMock(),
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    await protocol.handle(RawData(client.data_to_send()))
    stream = protocol.streams[1]
    await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
    if peer_reset:
        client.reset_stream(1)
        await protocol.handle(RawData(client.data_to_send()))
    await stream.app_send(None)
    assert protocol.idle and protocol.closed
    if not peer_reset:
        assert isinstance(events[-2], StreamReset)
        assert events[-2].error_code == ErrorCodes.INTERNAL_ERROR
    assert isinstance(events[-1], ConnectionTerminated)


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [0, 65535])
async def test_shutdown_flushes_websocket_close_before_goaway(window: int) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: window})
    client.send_headers(
        1,
        [
            (":method", "CONNECT"),
            (":protocol", "websocket"),
            (":authority", "test"),
            (":scheme", "https"),
            (":path", "/"),
            ("sec-websocket-version", "13"),
        ],
    )
    ws = WSConnection(ConnectionType.CLIENT)
    events = []
    closed = asyncio.Event()
    idle_updates = []

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            events.extend(client.receive_data(event.data))
        elif isinstance(event, Closed):
            closed.set()
        elif isinstance(event, Updated):
            idle_updates.append(event.idle)

    context = WorkerContext(None)
    tasks = Mock()
    tasks.spawn_app = AsyncMock(return_value=AsyncMock())
    protocol = H2Protocol(
        Mock(), Config(), context, tasks, ConnectionState({}), False, None, None, send
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        tasks.spawn.side_effect = lambda func, *args: group.create_task(func(*args))
        group.create_task(protocol.send_task())
        await protocol.handle(RawData(client.data_to_send()))
        await protocol.streams[1].app_send(
            {"type": "websocket.accept", "subprotocol": None, "headers": []}
        )
        await context.terminated.set()
        close = CloseConnection(code=1000, reason="bye")
        client.send_data(1, ws.send(close), end_stream=True)
        await protocol.handle(RawData(client.data_to_send()))
        if not window:
            await asyncio.sleep(0)
            assert not protocol.closed
            client.increment_flow_control_window(32, stream_id=1)
            await protocol.handle(RawData(client.data_to_send()))
        await closed.wait()
    ws.receive_data(b"".join(e.data for e in events if isinstance(e, DataReceived)))
    assert list(ws.events()) == [close]
    assert not any(idle_updates)
    assert isinstance(events[-2], StreamEnded)
    assert isinstance(events[-1], ConnectionTerminated)


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [0, 65535])
async def test_websocket_close_timeout_resets_only_that_stream(window: int) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: window})
    headers = [(":authority", "test"), (":scheme", "https"), (":path", "/")]
    client.send_headers(
        1,
        [
            (":method", "CONNECT"),
            (":protocol", "websocket"),
            *headers,
            ("sec-websocket-version", "13"),
        ],
    )
    reset, disconnected, get_ok = (asyncio.Event() for _ in range(3))
    received = []

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        await receive()
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.close", "code": 1000})
        received.append(await receive())
        disconnected.set()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, StreamReset):
                    assert frame.stream_id == 1 and frame.error_code == ErrorCodes.CANCEL
                    reset.set()
                elif isinstance(frame, ResponseReceived) and frame.stream_id == 3:
                    assert (b":status", b"200") in frame.headers
                    get_ok.set()

    async with asyncio.timeout(2), TaskGroup(asyncio.get_running_loop()) as tasks:
        protocol = H2Protocol(
            ASGIWrapper(app),
            Config.from_mapping(websocket_close_timeout=0.02),
            WorkerContext(None),
            tasks,
            ConnectionState({}),
            False,
            None,
            None,
            send,
        )
        await protocol.initiate()
        await protocol.handle(RawData(client.data_to_send()))
        await reset.wait()
        await disconnected.wait()
        assert protocol.idle and not protocol.closed
        assert 1 not in protocol._stream_credit
        client.send_headers(3, [(":method", "GET"), *headers], end_stream=True)
        await protocol.handle(RawData(client.data_to_send()))
        await get_ok.wait()
        await protocol.handle(Closed())
    assert received == [{"type": "websocket.disconnect", "code": 1006, "reason": None}]


@pytest.mark.asyncio
async def test_automatic_pong_does_not_block_window_update() -> None:
    client = H2Connection()
    client.initiate_connection()
    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
    headers = [(":authority", "hypercorn"), (":scheme", "https"), (":path", "/")]
    client.send_headers(
        1,
        [
            (":method", "CONNECT"),
            (":protocol", "websocket"),
            *headers,
            ("sec-websocket-version", "13"),
        ],
    )
    ws = WSConnection(ConnectionType.CLIENT)
    payload = "a" * BUFFER_HIGH_WATER
    accepted, resumed, get_ok, pong = (asyncio.Event() for _ in range(4))
    messages = []

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        await receive()
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await send({"type": "websocket.accept"})
        accepted.set()
        await send({"type": "websocket.send", "text": payload})
        resumed.set()
        await receive()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, ResponseReceived) and frame.stream_id == 3:
                    if (b":status", b"200") in frame.headers:
                        get_ok.set()
                elif isinstance(frame, DataReceived) and frame.stream_id == 1:
                    ws.receive_data(frame.data)
                    for message in ws.events():
                        messages.append(message)
                        if isinstance(message, Pong):
                            pong.set()

    async with asyncio.timeout(2), TaskGroup(asyncio.get_running_loop()) as tasks:
        protocol = H2Protocol(
            ASGIWrapper(app),
            Config(),
            WorkerContext(None),
            tasks,
            ConnectionState({}),
            False,
            None,
            None,
            send,
        )
        await protocol.initiate()
        await protocol.handle(RawData(client.data_to_send()))
        await accepted.wait()
        assert len(protocol.stream_buffers[1].buffer) >= BUFFER_HIGH_WATER
        client.send_data(1, ws.send(Ping(payload=b"probe")))
        client.send_headers(3, [(":method", "GET"), *headers], end_stream=True)
        await protocol.handle(RawData(client.data_to_send()))
        await get_ok.wait()
        assert not resumed.is_set() and not messages
        client.increment_flow_control_window(65535, stream_id=1)
        await protocol.handle(RawData(client.data_to_send()))
        await resumed.wait()
        await pong.wait()
        assert messages[-1] == Pong(payload=b"probe")
        assert "".join(m.data for m in messages if isinstance(m, TextMessage)) == payload
        await protocol.handle(Closed())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "exit", "flow_control"])
async def test_websocket_close_does_not_block_other_streams(mode: str) -> None:
    client = H2Connection()
    client.initiate_connection()
    ws = WSConnection(ConnectionType.CLIENT)
    headers = [(":authority", "hypercorn"), (":scheme", "https"), (":path", "/")]
    if mode == "flow_control":
        client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
    client.send_headers(
        1,
        [
            (":method", "CONNECT"),
            (":protocol", "websocket"),
            *headers,
            ("sec-websocket-version", "13"),
        ],
    )
    accepted, release, get_ok, ended = (asyncio.Event() for _ in range(4))
    received = []
    payload = "a" * BUFFER_HIGH_WATER
    response = bytearray()

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        await receive()
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await send({"type": "websocket.accept"})
        accepted.set()
        if mode == "flow_control":
            await send({"type": "websocket.send", "text": payload})
        else:
            await release.wait()
            if mode == "exit":
                return
            received.append(await receive())
        received.append(await receive())

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, ResponseReceived) and frame.stream_id == 3:
                    if (b":status", b"200") in frame.headers:
                        get_ok.set()
                elif isinstance(frame, DataReceived) and frame.stream_id == 1:
                    response.extend(frame.data)
                elif isinstance(frame, StreamEnded) and frame.stream_id == 1:
                    ended.set()

    async with asyncio.timeout(2), TaskGroup(asyncio.get_running_loop()) as tasks:
        protocol = H2Protocol(
            ASGIWrapper(app),
            Config.from_mapping(max_app_queue_size=1),
            WorkerContext(None),
            tasks,
            ConnectionState({}),
            False,
            None,
            None,
            send,
        )
        await protocol.initiate()
        await protocol.handle(RawData(client.data_to_send()))
        await accepted.wait()
        if mode == "flow_control":
            assert len(protocol.stream_buffers[1].buffer) >= BUFFER_HIGH_WATER
            message = CloseConnection(code=1000, reason="bye")
        else:
            message = TextMessage(data="queued")
        client.send_data(1, ws.send(message), end_stream=True)
        client.send_headers(3, [(":method", "GET"), *headers], end_stream=True)
        if mode == "exit":
            asyncio.get_running_loop().call_soon(release.set)
        await protocol.handle(RawData(client.data_to_send()))
        await get_ok.wait()
        release.set()
        if mode == "flow_control":
            client.increment_flow_control_window(65535, stream_id=1)
            await protocol.handle(RawData(client.data_to_send()))
        await ended.wait()
        await protocol.handle(Closed())
    if mode == "flow_control":
        assert received == [{"type": "websocket.disconnect", "code": 1000, "reason": "bye"}]
        assert response == b"\x81\x7e\x80\x00" + payload.encode() + b"\x88\x05\x03\xe8bye"
    elif mode == "full":
        assert received == [
            {"type": "websocket.receive", "text": "queued", "bytes": None},
            {"type": "websocket.disconnect", "code": 1006, "reason": None},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("end_on_headers", [False, True])
async def test_websocket_end_stream_without_close(end_on_headers: bool) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
    client.send_headers(
        1,
        [
            (":method", "CONNECT"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
            (":path", "/"),
            (":protocol", "websocket"),
            ("sec-websocket-version", "13"),
        ],
        end_stream=end_on_headers,
    )
    ended = asyncio.Event()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, StreamEnded):
                    ended.set()

    tasks = AsyncMock()
    put = AsyncMock()
    tasks.spawn_app.return_value = put
    protocol = H2Protocol(
        Mock(), Config(), WorkerContext(None), tasks, ConnectionState({}), False, None, None, send
    )
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        sender = group.create_task(protocol.send_task())
        await protocol.handle(RawData(client.data_to_send()))
        stream = protocol.streams[1]
        assert "http.response.priority" not in stream.scope["extensions"]
        await stream.app_send({"type": "websocket.accept", "subprotocol": None, "headers": []})
        if not end_on_headers:
            # Pending data must not block the reader that processes WINDOW_UPDATE.
            await stream.app_send({"type": "websocket.send", "text": "hello", "bytes": None})
            client.end_stream(1)
            await protocol.handle(RawData(client.data_to_send()))
            client.increment_flow_control_window(32, stream_id=1)
            await protocol.handle(RawData(client.data_to_send()))
        assert put.await_args_list == [
            call({"type": "websocket.connect"}),
            call({"type": "websocket.disconnect", "code": 1006, "reason": None}),
        ]
        await stream.app_send(None)
        await ended.wait()
        assert 1 not in protocol.streams
        assert 1 not in protocol.stream_buffers
        sender.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [65535, 0])
async def test_eager_trailers_only_keeps_upload_window_open(window: int) -> None:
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
    )
    initial = client.data_to_send()
    received = []

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        await send(
            {
                "type": "http.response.trailers",
                "headers": [(b"content-type", b"application/grpc"), (b"grpc-status", b"7")],
            }
        )

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            received.extend(client.receive_data(event.data))

    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2), TaskGroup(loop) as tasks:
        protocol = H2Protocol(
            ASGIWrapper(app),
            Config.from_mapping(h2_initial_window_size=window),
            WorkerContext(None),
            tasks,
            ConnectionState({}),
            False,
            None,
            None,
            send,
        )
        await protocol.initiate()
        previous = loop.get_task_factory()
        try:
            loop.set_task_factory(asyncio.eager_task_factory)
            await protocol.handle(RawData(initial))
        finally:
            loop.set_task_factory(previous)
        assert 1 not in protocol.streams
        (response,) = [frame for frame in received if isinstance(frame, ResponseReceived)]
        assert response.stream_ended is not None
        assert (b"grpc-status", b"7") in response.headers

        # The client still has an open sending direction after the response.
        await protocol.handle(RawData(client.data_to_send()))  # SETTINGS ACK
        assert client.local_flow_control_window(1) == 65535
        for size in (16384, 16384, 16384, 16383):
            client.send_data(1, b"x" * size)
        await protocol.handle(RawData(client.data_to_send()))
        assert client.outbound_flow_control_window > 0
        assert client.local_flow_control_window(1) > 0
        client.send_data(1, b"last", end_stream=True)
        await protocol.handle(RawData(client.data_to_send()))
        assert not protocol._stream_credit and not protocol._pending_windows
        assert not any(isinstance(frame, StreamReset) for frame in received)
        await protocol.handle(Closed())


@pytest.mark.asyncio
@pytest.mark.parametrize("end_stream", [False, True])
async def test_informational_before_final_response(end_stream: bool) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.send_headers(
        1,
        [
            (":method", "POST"),
            (":path", "/"),
            (":authority", "test"),
            (":scheme", "https"),
            ("expect", "100-continue"),
        ],
        end_stream=end_stream,
    )
    received = []

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            received.extend(client.receive_data(event.data))

    put = AsyncMock()
    group = Mock(spawn_app=AsyncMock(return_value=put))
    protocol = H2Protocol(
        Mock(),
        Config(),
        WorkerContext(None),
        group,
        ConnectionState({}),
        False,
        None,
        None,
        send,
    )
    await protocol.handle(RawData(client.data_to_send()))
    interim = [frame for frame in received if isinstance(frame, InformationalResponseReceived)]
    if end_stream:
        assert not interim
    else:
        assert [frame.headers[0] for frame in interim] == [(b":status", b"100")]
        client.send_data(1, b"upload", end_stream=True)
        async with asyncio.TaskGroup() as delivery:
            group.spawn.side_effect = lambda func, *args: delivery.create_task(func(*args))
            await protocol.handle(RawData(client.data_to_send()))
        put.assert_any_await({"type": "http.request", "body": b"upload", "more_body": True})
    received.clear()
    stream = protocol.streams[1]
    await stream.app_send({"type": "http.response.informational", "status": 100})
    await stream.app_send({"type": "http.response.informational", "status": 102})
    await stream.app_send({"type": "http.response.early_hint", "links": [b"</a>"]})
    await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        sender = tasks.create_task(protocol.send_task())
        await stream.app_send({"type": "http.response.body", "body": b"ok", "more_body": False})
        sender.cancel()
    assert isinstance(received[0], InformationalResponseReceived)
    assert received[0].headers[0] == (b":status", b"102")
    assert isinstance(received[1], InformationalResponseReceived)
    assert received[1].headers[:2] == [(b":status", b"103"), (b"link", b"</a>")]
    assert isinstance(received[2], ResponseReceived)
    assert received[2].headers[0] == (b":status", b"200")
    assert isinstance(received[3], DataReceived) and received[3].data == b"ok"
    assert isinstance(received[-1], StreamEnded)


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
    assert isinstance(received[0], ResponseReceived)
    assert received[0].stream_ended is received[1]
    assert (b"grpc-status", b"7") in received[0].headers
    assert not protocol.streams and not protocol.stream_buffers


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["inline", "trailers", "reset", "disconnect", "cancel"])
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
            if mode == "cancel":
                sender.cancel()
            elif mode == "disconnect":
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
    if mode in ("reset", "disconnect", "cancel"):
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
            ("content-length", "32768"),
        ]
        client.send_headers(stream_id, headers)
        await protocol.handle(RawData(data=client.data_to_send()))
        await protocol.stream_send(
            Response(stream_id=stream_id, status_code=400, headers=[(b"content-length", b"0")])
        )
        await protocol.stream_send(EndBody(stream_id=stream_id))
        await protocol.stream_send(StreamClosed(stream_id=stream_id))
        # The peer can finish the upload in the same read that would return
        # stream credit. h2 has already closed the stream in that case.
        client.send_data(stream_id, b"x" * 16384)
        client.send_data(stream_id, b"y" * 16384)
        client.send_headers(stream_id, [(b"x-trailer", b"value")], end_stream=True)
        protocol.send.assert_awaited()  # type: ignore
        await protocol.handle(RawData(data=client.data_to_send()))
        protocol.send.assert_awaited()  # type: ignore
        send_task.cancel()


@pytest.mark.asyncio
async def test_protocol_stream_reset_wakes_pending_send_with_zero_window() -> None:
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
        client.update_settings({2: 0, 4: 0})  # disable push, INITIAL_WINDOW_SIZE=0
        stream_id = client.get_next_available_stream_id()
        client.send_headers(
            stream_id,
            [
                (":method", "GET"),
                (":path", "/"),
                (":authority", "hypercorn"),
                (":scheme", "https"),
            ],
            end_stream=True,
        )
        await protocol.handle(RawData(data=client.data_to_send()))
        await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))

        push_task = asyncio.create_task(
            protocol.stream_send(Body(stream_id=stream_id, data=b"a" * (BUFFER_HIGH_WATER + 1)))
        )
        await asyncio.sleep(0)
        assert not push_task.done()
        assert stream_id in protocol.stream_buffers

        client.reset_stream(stream_id, 8)
        await protocol.handle(RawData(data=client.data_to_send()))
        await asyncio.wait_for(push_task, timeout=1)
        assert stream_id not in protocol.stream_buffers
        send_task.cancel()


@pytest.mark.asyncio
async def test_protocol_close_wakes_pending_send_and_frees_buffer() -> None:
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
    stream_id = client.get_next_available_stream_id()
    client.send_headers(
        stream_id,
        [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ],
        end_stream=True,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))
    await protocol.stream_send(Body(stream_id=stream_id, data=b"a" * 1024))
    drain_task = asyncio.create_task(protocol.stream_send(EndBody(stream_id=stream_id)))
    await asyncio.sleep(0)
    assert not drain_task.done()

    await protocol.handle(Closed())
    await asyncio.wait_for(drain_task, timeout=1)
    assert stream_id not in protocol.stream_buffers


@pytest.mark.asyncio
async def test_protocol_close_frees_buffer_after_stream_already_popped() -> None:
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
    stream_id = client.get_next_available_stream_id()
    client.send_headers(
        stream_id,
        [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ],
        end_stream=True,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))
    await protocol.stream_send(Body(stream_id=stream_id, data=b"a" * 1024))
    drain_task = asyncio.create_task(protocol.stream_send(EndBody(stream_id=stream_id)))
    await asyncio.sleep(0)
    await protocol._close_stream(stream_id)
    assert stream_id not in protocol.streams
    assert stream_id in protocol.stream_buffers

    await protocol.handle(Closed())
    await asyncio.wait_for(drain_task, timeout=1)
    assert stream_id not in protocol.stream_buffers


@pytest.mark.asyncio
async def test_protocol_stream_reset_wakes_pending_drain() -> None:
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
    stream_id = client.get_next_available_stream_id()
    client.send_headers(
        stream_id,
        [
            (":method", "GET"),
            (":path", "/"),
            (":authority", "hypercorn"),
            (":scheme", "https"),
        ],
        end_stream=True,
    )
    await protocol.handle(RawData(data=client.data_to_send()))
    await protocol.stream_send(Response(stream_id=stream_id, status_code=200, headers=[]))
    await protocol.stream_send(Body(stream_id=stream_id, data=b"a" * 1024))
    drain_task = asyncio.create_task(protocol.stream_send(EndBody(stream_id=stream_id)))
    await asyncio.sleep(0)
    assert not drain_task.done()

    client.reset_stream(stream_id, 8)
    await protocol.handle(RawData(data=client.data_to_send()))
    await asyncio.wait_for(drain_task, timeout=1)
    assert stream_id not in protocol.stream_buffers
