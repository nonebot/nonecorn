from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from h2.connection import H2Connection
from h2.events import DataReceived, ResponseReceived, StreamEnded
from h2.settings import SettingCodes
from wsproto import Connection, ConnectionType
from wsproto.events import BytesMessage

from hypercorn.app_wrappers import ASGIWrapper
from hypercorn.config import Config
from hypercorn.events import Closed, Event, RawData
from hypercorn.protocol.h2 import BUFFER_HIGH_WATER, H2Protocol
from hypercorn.typing import ConnectionState, Scope, TaskGroup, WorkerContext


async def check_backpressure(
    context: WorkerContext, tasks: TaskGroup, websocket: bool, *, unbuffered: bool = False
) -> None:
    client = H2Connection()
    client.initiate_connection()
    client.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 0})
    headers = [(":authority", "test"), (":scheme", "https"), (":path", "/")]
    ws = Connection(ConnectionType.CLIENT)
    if websocket:
        client.send_headers(
            1,
            [
                (":method", "CONNECT"),
                (":protocol", "websocket"),
                *headers,
                ("sec-websocket-version", "13"),
            ],
        )
    else:
        client.send_headers(1, [(":method", "POST"), *headers])

    started, other_done, resumed, finished, consumed = (context.event_class() for _ in range(5))
    received = []
    response = bytearray()
    payload = b"x" * BUFFER_HIGH_WATER
    chunks = [bytes([i]) for i in range(12)] + [b"y" * 16000] * 4

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        if scope["type"] == "websocket":
            if not unbuffered:
                await receive()
            await send({"type": "websocket.accept"})
        elif scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            if scope["method"] == "GET":
                await receive()
                await send({"type": "http.response.body", "body": b""})
                return
        await started.set()
        if websocket:
            await send({"type": "websocket.send", "bytes": payload})
        else:
            await send({"type": "http.response.body", "body": payload, "more_body": True})
        await resumed.set()
        if websocket and unbuffered:
            assert (await receive())["type"] == "websocket.connect"
        while True:
            message = await receive()
            received.append(message)
            if message["type"] == "websocket.disconnect":
                break
            if message["type"] == "http.request" and not message["more_body"]:
                await send({"type": "http.response.body", "body": b""})
                break
        await consumed.set()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            for frame in client.receive_data(event.data):
                if isinstance(frame, ResponseReceived) and frame.stream_id == 3:
                    assert (b":status", b"200") in frame.headers
                elif isinstance(frame, DataReceived) and frame.stream_id == 1:
                    response.extend(frame.data)
                elif isinstance(frame, StreamEnded):
                    await (other_done if frame.stream_id == 3 else finished).set()

    config = Config.from_mapping(max_app_queue_size=0) if unbuffered else Config()
    protocol = H2Protocol(
        ASGIWrapper(app), config, context, tasks, ConnectionState({}), False, None, None, send
    )
    await protocol.initiate()
    await protocol.handle(RawData(client.data_to_send()))
    await started.wait()
    assert len(protocol.stream_buffers[1].buffer) >= BUFFER_HIGH_WATER
    for index, chunk in enumerate(chunks, start=1):
        client.send_data(1, ws.send(BytesMessage(data=chunk)) if websocket else chunk)
        if index == config.max_app_queue_size + 1:
            # Deliver the rest in another batch while the first consumer is blocked.
            await protocol.handle(RawData(client.data_to_send()))
            await context.sleep(0)
    await protocol.handle(RawData(client.data_to_send()))
    client.send_headers(3, [(":method", "GET"), *headers], end_stream=True)
    await protocol.handle(RawData(client.data_to_send()))
    await other_done.wait()
    assert not resumed.is_set()
    # The stalled stream must not consume the connection's entire upload window.
    assert client.outbound_flow_control_window >= 32768
    assert client.local_flow_control_window(1) < 32768
    client.increment_flow_control_window(65535, stream_id=1)
    if websocket:
        client.end_stream(1)
    else:
        client.send_headers(1, [("x-trailer", "last")], end_stream=True)
    await protocol.handle(RawData(client.data_to_send()))
    await resumed.wait()
    await finished.wait()
    await consumed.wait()
    await protocol.handle(Closed())
    if websocket:
        ws.receive_data(bytes(response))
        assert b"".join(m.data for m in ws.events() if isinstance(m, BytesMessage)) == payload
        assert [m["bytes"] for m in received[:-1]] == chunks
        assert received[-1]["type"] == "websocket.disconnect"
    else:
        assert response == payload
        assert b"".join(m["body"] for m in received[:-2]) == b"".join(chunks)
        assert received[-2:] == [
            {"type": "http.request.trailers", "headers": [(b"x-trailer", b"last")]},
            {"type": "http.request", "body": b"", "more_body": False},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("websocket", [False, True])
async def test_asyncio_backpressure(websocket: bool) -> None:
    from hypercorn.asyncio.task_group import TaskGroup
    from hypercorn.asyncio.worker_context import WorkerContext

    async with asyncio.timeout(2), TaskGroup(asyncio.get_running_loop()) as tasks:
        await check_backpressure(WorkerContext(None), tasks, websocket)


@pytest.mark.parametrize("websocket, unbuffered", [(False, False), (True, False), (True, True)])
def test_trio_backpressure(websocket: bool, unbuffered: bool) -> None:
    import trio

    from hypercorn.trio.task_group import TaskGroup
    from hypercorn.trio.worker_context import WorkerContext

    async def run() -> None:
        with trio.fail_after(2):
            async with TaskGroup() as tasks:
                await check_backpressure(
                    WorkerContext(None), tasks, websocket, unbuffered=unbuffered
                )

    trio.run(run)


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [True, False])
async def test_abandon_blocked_upload(reset: bool) -> None:
    from hypercorn.asyncio.task_group import TaskGroup
    from hypercorn.asyncio.worker_context import WorkerContext

    client = H2Connection()
    client.initiate_connection()
    headers = [(":method", "POST"), (":authority", "test"), (":scheme", "https"), (":path", "/")]
    release, done = asyncio.Event(), asyncio.Event()
    received = []

    async def app(scope: Scope, receive: Callable, send: Callable) -> None:
        await release.wait()
        if not reset:
            await send({"type": "http.response.start", "status": 413, "headers": []})
            await send({"type": "http.response.body", "body": b""})
        received.append(await receive())
        done.set()

    async def send(event: Event) -> None:
        if isinstance(event, RawData):
            client.receive_data(event.data)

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
        client.send_headers(1, headers)
        for _ in range(4):
            client.send_data(1, b"y" * 16000, pad_length=100)
        await protocol.handle(RawData(client.data_to_send()))
        await asyncio.sleep(0)
        if reset:
            client.reset_stream(1)
            await protocol.handle(RawData(client.data_to_send()))
        release.set()
        await done.wait()
        await asyncio.sleep(0)
        assert protocol.idle and not protocol._inputs
        if not reset:
            assert client.local_flow_control_window(1) >= 32768
        await protocol.handle(Closed())
    assert received == [{"type": "http.disconnect"}]
