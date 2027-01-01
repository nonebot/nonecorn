from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable
from typing import cast

import h2
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import priority

from .events import (
    Body,
    Data,
    EndBody,
    EndData,
    Event as StreamEvent,
    InformationalResponse,
    Request,
    Response,
    StreamClosed,
    TrailerHeadersSend,
    ZeroCopySend as StreamZeroCopySend,
)
from .http_stream import HTTPStream
from .ws_stream import WSStream
from ..config import Config
from ..events import Closed, Event, RawData, Updated
from ..typing import AppWrapper, ConnectionState, Event as IOEvent, TaskGroup, WorkerContext
from ..utils import filter_pseudo_headers

BUFFER_HIGH_WATER = 2 * 2**14  # Twice the default max frame size (two frames worth)
BUFFER_LOW_WATER = BUFFER_HIGH_WATER // 2
DEFAULT_STREAM_WINDOW = 65535

type _StreamInput = bytes | bytearray | Request | EndBody | TrailerHeadersSend


class BufferCompleteError(Exception):
    pass


class StreamBuffer:
    def __init__(self, event_class: type[IOEvent]) -> None:
        self.buffer = bytearray()
        self._pending_pong_size = 0
        self.trailers: list[tuple[bytes, bytes]] = []
        self.end_stream_queued = False
        self._is_empty = event_class()
        self._closed = event_class()
        self._paused = event_class()

    async def drain(self) -> None:
        await self._is_empty.wait()

    def set_complete(self, final_data: bytes = b"") -> None:
        if self.end_stream_queued:
            raise BufferCompleteError()
        # A single WebSocket Close frame can follow buffered data even at
        # high water. Only the sender may wait for window credit to drain it.
        self.buffer.extend(final_data)
        self.end_stream_queued = True

    async def wait_closed(self) -> None:
        # An empty buffer can still have a final frame waiting to be flushed.
        await self._closed.wait()

    async def close(self) -> None:
        self.end_stream_queued = True
        self.buffer = bytearray()
        await self._is_empty.set()
        await self._paused.set()
        await self._closed.set()

    @property
    def complete(self) -> bool:
        return self.end_stream_queued and len(self.buffer) == 0

    async def push(self, data: bytes, *, automatic_pong: bool = False) -> None:
        if self.end_stream_queued:
            raise BufferCompleteError()
        # RFC 6455 section 5.5.3 allows replying only to the latest pending Ping.
        # Only replace an intact automatic Pong at the very end of the buffer.
        if automatic_pong and self._pending_pong_size:
            del self.buffer[-self._pending_pong_size :]
        self._pending_pong_size = 0
        self.buffer.extend(data)
        await self._is_empty.clear()
        if len(self.buffer) >= BUFFER_HIGH_WATER:
            if automatic_pong:
                # The reader must stay free to process WINDOW_UPDATE.
                self._pending_pong_size = len(data)
                return
            await self._paused.clear()
            await self._paused.wait()

    async def pop(self, max_length: int) -> bytes:
        length = min(len(self.buffer), max_length)
        data = bytes(self.buffer[:length])
        del self.buffer[:length]
        if len(self.buffer) < self._pending_pong_size:
            self._pending_pong_size = 0
        if len(self.buffer) < BUFFER_LOW_WATER:
            await self._paused.set()
        if len(self.buffer) == 0:
            await self._is_empty.set()
        return data


class _ServerConnection(h2.connection.H2Connection):
    def initiate_connection(self) -> None:
        # Serialize the configured window in the first SETTINGS frame. Until
        # its ACK, clients may still send up to the RFC 9113 default per stream.
        super().initiate_connection()
        window = self.local_settings.initial_window_size
        if window < DEFAULT_STREAM_WINDOW:
            # Queue the reduction for h2 to apply to existing and future streams
            # on ACK. This must precede creation of stream 1 during h2c upgrade.
            # Our local settings only contain standard codes, unlike peer settings.
            initial = cast(dict[h2.settings.SettingCodes, int], dict(self.local_settings))
            del initial[h2.settings.SettingCodes.INITIAL_WINDOW_SIZE]
            self.local_settings = h2.settings.Settings(client=False, initial_values=initial)
            self.local_settings.initial_window_size = window


class H2Protocol:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        connection_state: ConnectionState,
        ssl: bool,
        client: tuple[str, int] | None,
        server: tuple[str, int] | None,
        send: Callable[[Event], Awaitable[None]],
        tls: dict | None = None,
    ) -> None:
        self.app = app
        self.client = client
        self.closed = False
        self.config = config
        self.context = context
        self.task_group = task_group
        self.connection_state = connection_state

        self.connection = _ServerConnection(
            config=h2.config.H2Configuration(client_side=False, header_encoding=None)
        )
        # h2 has already constructed the frame reader and HPACK decoder.
        # Keep their limits in sync with the initial SETTINGS sent to the peer.
        self.connection.max_inbound_frame_size = config.h2_max_inbound_frame_size
        self.connection.decoder.max_header_list_size = config.h2_max_header_list_size
        self.connection.local_settings = h2.settings.Settings(
            client=False,
            initial_values={
                h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: config.h2_initial_window_size,
                h2.settings.SettingCodes.MAX_FRAME_SIZE: config.h2_max_inbound_frame_size,
                h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: config.h2_max_concurrent_streams,
                h2.settings.SettingCodes.MAX_HEADER_LIST_SIZE: config.h2_max_header_list_size,
                h2.settings.SettingCodes.ENABLE_CONNECT_PROTOCOL: 1,
            },
        )

        self.keep_alive_requests = 0
        self._last_request_id = 0
        self._initial_settings_acked = False
        self._limit_announced = False
        self.send = send
        self.server = server
        self.ssl = ssl
        self.streams: dict[int, HTTPStream | WSStream] = {}
        self._pending_windows: set[int] = set()
        self._inputs: dict[int, deque[_StreamInput]] = {}
        self._connection_credit = 0
        self._stream_credit: dict[int, int] = {}
        self._pending_priorities: dict[int, tuple[int, int]] = {}
        self._pending_pushes: set[int] = set()
        # The below are used by the sending task
        self.has_data = self.context.event_class()
        self.priority = priority.PriorityTree()
        self.stream_buffers: dict[int, StreamBuffer] = {}
        self.tls = tls

    @property
    def idle(self) -> bool:
        # A WebSocket can release its app before the sender flushes its Close frame.
        return not self.streams and not self.stream_buffers

    @property
    def _request_limit_reached(self) -> bool:
        # A zero limit disables reuse, but still allows the first request.
        return self.keep_alive_requests >= max(1, self.config.keep_alive_max_requests)

    @property
    def _draining(self) -> bool:
        return self.context.terminated.is_set() or self._request_limit_reached

    async def _update_idle(self) -> None:
        if self.closed:
            return
        if self.idle and self._draining:
            # An idle timer would close the transport immediately during shutdown.
            # Flush GOAWAY first, then explicitly close the transport.
            await self._close()
            await self.send(Closed())
        else:
            await self.send(Updated(idle=self.idle))

    async def initiate(
        self, headers: list[tuple[bytes, bytes]] | None = None, settings: bytes | None = None
    ) -> None:
        if settings is not None:
            self.connection.initiate_upgrade_connection(settings)
        else:
            self.connection.initiate_connection()
        await self._flush()
        self.task_group.spawn(self.send_task)
        if headers is not None:
            await self.send(Updated(idle=False))
            event = h2.events.RequestReceived(
                stream_id=1, headers=headers, stream_ended=h2.events.StreamEnded(stream_id=1)
            )
            await self._create_stream(event)
            await self._end_input(event.stream_id)

    async def send_task(self) -> None:
        # This should be run in a separate task to the rest of this
        # class. This allows it separately choose when to send,
        # crucially in what order.
        try:
            while not self.closed:
                try:
                    stream_id = next(self.priority)
                except priority.DeadlockError:
                    await self.has_data.wait()
                    await self.has_data.clear()
                else:
                    await self._send_data(stream_id)
        finally:
            # An app may still send its final body or trailers during cancellation.
            # Once the sender exits, no flow-control update can drain these buffers.
            for stream_id in list(self.stream_buffers):
                await self._close_buffer(stream_id)

    async def _send_data(self, stream_id: int) -> None:
        try:
            chunk_size = min(
                self.connection.local_flow_control_window(stream_id),
                self.connection.max_outbound_frame_size,
            )
            chunk_size = max(0, chunk_size)
            buffer = self.stream_buffers[stream_id]
            data = await buffer.pop(chunk_size)
            if data:
                self.connection.send_data(stream_id, data)
            if not buffer.complete:
                if data:
                    await self._flush()
                else:
                    self.priority.block(stream_id)
                return

            # Trailers must follow all DATA and carry END_STREAM themselves.
            if buffer.trailers:
                self.connection.send_headers(stream_id, buffer.trailers, end_stream=True)
            else:
                self.connection.end_stream(stream_id)
            await self._flush()
        except (
            h2.exceptions.StreamClosedError,
            KeyError,
            h2.exceptions.ProtocolError,
        ):
            # Stream or connection has closed whilst waiting to send
            # data, not a problem - just force close it.
            pass
        await self._close_buffer(stream_id)
        if stream_id not in self.streams:
            await self._update_idle()

    async def _close_buffer(self, stream_id: int) -> None:
        buffer = self.stream_buffers.pop(stream_id, None)
        self._pending_priorities.pop(stream_id, None)
        try:
            self.priority.remove_stream(stream_id)
        except priority.MissingStreamError:
            pass
        if buffer is not None:
            await buffer.close()

    async def handle(self, event: Event) -> None:
        if self.closed:
            return
        match event:
            case Closed(graceful=graceful):
                await self._close(send_goaway=graceful)
            case RawData(data=b""):
                await self._close()
            case RawData():
                try:
                    events = self.connection.receive_data(event.data)
                except h2.exceptions.ProtocolError:
                    # h2 may have queued an error GOAWAY. Do not send another on a closed socket.
                    await self._flush()
                    await self._close(send_goaway=False)
                    await self.send(Closed())
                else:
                    await self._handle_events(events)

    async def stream_send(self, event: StreamEvent) -> None:
        try:
            match event:
                case InformationalResponse() | Response():
                    end_stream = isinstance(event, Response) and event.end_stream
                    self.connection.send_headers(
                        event.stream_id,
                        [(b":status", b"%d" % event.status_code)]
                        + event.headers
                        + self.config.response_headers("h2"),
                        end_stream=end_stream,
                    )
                    await self._flush()
                    if end_stream:
                        await self._close_buffer(event.stream_id)
                case Body() | Data():
                    buffer = self.stream_buffers[event.stream_id]
                    self.priority.unblock(event.stream_id)
                    await self.has_data.set()
                    await buffer.push(
                        event.data, automatic_pong=isinstance(event, Data) and event.automatic_pong
                    )
                    if event.flush:
                        await buffer.drain()
                case StreamZeroCopySend():
                    pass  # https://github.com/python-hyper/h2/issues/236
                case EndBody() | EndData() | TrailerHeadersSend():
                    buffer = self.stream_buffers[event.stream_id]
                    if isinstance(event, (EndBody, TrailerHeadersSend)):
                        buffer.trailers.extend(event.headers)
                    if isinstance(event, TrailerHeadersSend) and not event.end_stream:
                        return
                    buffer.set_complete(event.data if isinstance(event, EndData) else b"")
                    self.priority.unblock(event.stream_id)
                    await self.has_data.set()
                    # The reader must remain free to process WINDOW_UPDATE frames.
                    if not isinstance(event, EndData) or event.wait_for_flush:
                        await buffer.wait_closed()
                case Request():
                    await self._create_server_push(event.stream_id, event.raw_path, event.headers)
                case StreamClosed():
                    await self._close_stream(event.stream_id)
                    buffer = self.stream_buffers.get(event.stream_id)
                    if event.abort or (buffer is not None and not buffer.end_stream_queued):
                        # A timed-out WebSocket may still be blocked on window
                        # credit, or its local END_STREAM may already be flushed.
                        self._clear_stream_credit(event.stream_id)
                        await self._close_buffer(event.stream_id)
                        try:
                            self.connection.reset_stream(
                                event.stream_id,
                                h2.errors.ErrorCodes.CANCEL
                                if event.abort
                                else h2.errors.ErrorCodes.INTERNAL_ERROR,
                            )
                        except h2.exceptions.StreamClosedError:
                            pass
                        await self._flush()
                    await self._update_idle()
        except (
            BufferCompleteError,
            KeyError,
            priority.MissingStreamError,
            h2.exceptions.ProtocolError,
        ):
            # Connection has closed whilst blocked on flow control or
            # connection has advanced ahead of the last emitted event.
            return

    async def _handle_events(self, events: list[h2.events.Event]) -> None:
        # h2 has already applied the whole batch, including any resets or
        # END_STREAM frames. Defer WINDOW_UPDATE until we have seen those too.
        credits: dict[int, int] = {}
        prune_priorities = False
        for event in events:
            if self.closed:
                return
            if isinstance(event, h2.events.RequestReceived):
                prune_priorities = True
                if self._draining:
                    try:
                        self.connection.reset_stream(
                            event.stream_id, h2.errors.ErrorCodes.REFUSED_STREAM
                        )
                    except h2.exceptions.StreamClosedError:
                        pass  # A reset arrived in the same batch as the request.
                    if self.idle:
                        await self._update_idle()
                else:
                    await self.send(Updated(idle=False))
                    await self._create_stream(event)
            elif isinstance(event, h2.events.DataReceived):
                # One stalled upload must not consume other streams' connection credit.
                self._connection_credit += event.flow_controlled_length
                credit = event.flow_controlled_length
                if event.data and event.stream_id in self.streams:
                    self._queue_input(event.stream_id, event.data)
                    credit -= len(event.data)
                # Padding and data discarded after an early response need no queue space.
                if credit:
                    credits[event.stream_id] = credits.get(event.stream_id, 0) + credit
            elif isinstance(event, h2.events.StreamEnded):
                await self._end_input(event.stream_id)
            elif isinstance(event, h2.events.StreamReset):
                self._clear_stream_credit(event.stream_id)
                await self._close_buffer(event.stream_id)
                await self._close_stream(event.stream_id)
                await self._update_idle()
            elif isinstance(event, h2.events.WindowUpdated):
                await self._window_updated(event.stream_id)
            elif isinstance(event, h2.events.PriorityUpdated):
                prune_priorities = True
                await self._priority_updated(event)
            elif isinstance(event, h2.events.RemoteSettingsChanged):
                if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings:
                    await self._window_updated(None)
            elif isinstance(event, h2.events.SettingsAcknowledged):
                self._initial_settings_acked = True
                if h2.settings.SettingCodes.INITIAL_WINDOW_SIZE in event.changed_settings:
                    # Recheck bytes processed below the old WINDOW_UPDATE threshold.
                    # A reduced window can leave the sender with no credit to resume.
                    for stream_id in self._stream_credit:
                        credits.setdefault(stream_id, 0)
            elif isinstance(event, h2.events.ConnectionTerminated):
                await self._close()
                await self.send(Closed())
            elif isinstance(event, h2.events.TrailersReceived) and event.stream_id in self.streams:
                self._queue_input(
                    event.stream_id,
                    TrailerHeadersSend(stream_id=event.stream_id, headers=event.headers),
                )
        if self.closed:
            return
        # Skipped or refused client stream IDs can no longer become requests.
        # h2's high-water mark includes the entire batch, so only use it now.
        if prune_priorities and self._pending_priorities:
            for stream_id in list(self._pending_priorities):
                if stream_id % 2 and stream_id <= self.connection.highest_inbound_stream_id:
                    del self._pending_priorities[stream_id]
        # Wait for the initial SETTINGS ACK so h2 cannot apply the zero limit
        # to requests sent before the peer received our second SETTINGS frame.
        if (
            self._initial_settings_acked
            and self._request_limit_reached
            and not self._limit_announced
        ):
            self.connection.update_settings({h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 0})
            self._limit_announced = True
        if self._connection_credit >= DEFAULT_STREAM_WINDOW // 2:
            self.connection.increment_flow_control_window(self._connection_credit)
            self._connection_credit = 0
        # Zero advertises that clients must wait for per-stream credit. Grant
        # it once headers are accepted and the initial SETTINGS is acknowledged.
        # Process the whole batch first to exclude ended or reset streams.
        if self._pending_windows and self.connection.local_settings.initial_window_size == 0:
            for stream_id in self._pending_windows:
                self.connection.increment_flow_control_window(DEFAULT_STREAM_WINDOW, stream_id)
            self._pending_windows.clear()
        for stream_id, credit in credits.items():
            self._acknowledge_stream_data(stream_id, credit)
        await self._flush()

    def _acknowledge_stream_data(self, stream_id: int, size: int) -> None:
        if stream_id not in self._stream_credit:
            return  # END_STREAM or reset can precede delivery to the app.
        # The connection was credited on receipt. Return only delivered bytes
        # to this stream, independently of the initial grant: early DATA may
        # have used all of that grant before the SETTINGS ACK arrived.
        credit = self._stream_credit[stream_id] + size
        window = self.connection.local_settings.initial_window_size or DEFAULT_STREAM_WINDOW
        # Batch small updates, but allow an exhausted sender to resume sooner.
        try:
            if credit >= max(1, window // 2) or (
                credit > min(1024, window // 4)
                and self.connection.remote_flow_control_window(stream_id) <= 0
            ):
                self.connection.increment_flow_control_window(credit, stream_id)
                credit = 0
        except (KeyError, h2.exceptions.NoSuchStreamError):
            # A delivery task may resume before the reader handles a peer reset.
            self._clear_stream_credit(stream_id)
            return
        self._stream_credit[stream_id] = credit

    def _clear_stream_credit(self, stream_id: int) -> None:
        self._pending_windows.discard(stream_id)
        self._stream_credit.pop(stream_id, None)

    async def _end_input(self, stream_id: int) -> None:
        self._clear_stream_credit(stream_id)
        if stream_id not in self.streams:
            return  # An early response may have closed the stream.
        end = EndBody(stream_id)
        if stream_id in self._inputs or self.config.max_app_queue_size == 0:
            self._queue_input(stream_id, end)
        else:
            # No body or trailers preceded this event. The first HTTP message
            # always fits, and WebSocket EOF needs no queue slot.
            await self.streams[stream_id].handle(end)

    def _queue_input(self, stream_id: int, item: _StreamInput) -> None:
        # Only the per-stream consumer may block on the ASGI queue. Withholding
        # stream credit bounds pending bytes, even while the reader keeps running.
        pending = self._inputs.get(stream_id)
        if pending is None:
            pending = self._inputs[stream_id] = deque()
        if not pending:
            pending.append(item)
            self.task_group.spawn(self._deliver_input, stream_id, pending)
        elif isinstance(item, bytes) and len(pending) >= self.config.max_app_queue_size:
            # Pack tiny DATA frames so a window doesn't cost one object per byte.
            last = pending[-1]
            if (
                len(pending) > 1
                and isinstance(last, bytearray)
                and len(last) + len(item) <= self.config.h2_max_inbound_frame_size
            ):
                last.extend(item)
            else:
                pending.append(bytearray(item))
        else:
            pending.append(item)

    async def _deliver_input(self, stream_id: int, pending: deque[_StreamInput]) -> None:
        # Keep the current item at the head across awaits so there is only
        # one consumer, including when another batch arrives mid-delivery.
        while pending and not self.closed:
            item = pending[0]
            stream = self.streams.get(stream_id)
            if isinstance(item, (bytes, bytearray)):
                if stream is not None:
                    await stream.handle(Body(stream_id, bytes(item)))
                if not self.closed:
                    self._acknowledge_stream_data(stream_id, len(item))
                    await self._flush()
            elif stream is not None:
                await stream.handle(item)
            pending.popleft()

    async def _flush(self) -> None:
        data = self.connection.data_to_send()
        if data != b"":
            await self.send(RawData(data=data))

    async def _window_updated(self, stream_id: int | None) -> None:
        if stream_id is None or stream_id == 0:
            # Unblock all streams
            for stream_id in list(self.stream_buffers.keys()):
                self.priority.unblock(stream_id)
        elif stream_id is not None and stream_id in self.stream_buffers:
            self.priority.unblock(stream_id)
        await self.has_data.set()

    async def _priority_updated(self, event: h2.events.PriorityUpdated) -> None:
        try:
            self.priority.reprioritize(
                stream_id=event.stream_id,
                depends_on=event.depends_on or None,
                weight=event.weight,
                exclusive=event.exclusive,
            )
        except priority.MissingStreamError:
            # Received PRIORITY frame before HEADERS frame
            self.priority.insert_stream(
                stream_id=event.stream_id,
                depends_on=event.depends_on or None,
                weight=event.weight,
                exclusive=event.exclusive,
            )
            self.priority.block(event.stream_id)

        # Store one pair per future stream accepted by the bounded priority tree.
        # Evicting it independently would make an explicitly prioritized push
        # indistinguishable from a placeholder created by another dependency.
        if event.stream_id % 2:
            future = event.stream_id > self._last_request_id
        else:
            future = (
                event.stream_id > self.connection.highest_outbound_stream_id
                or event.stream_id in self._pending_pushes
            )
        if future:
            self._pending_priorities[event.stream_id] = (event.weight, event.depends_on)
        await self.has_data.set()

    async def _create_stream(
        self, request: h2.events.RequestReceived, *, push_parent: int | None = None
    ) -> None:
        # hyper-h2 emits PriorityUpdated again *after* RequestReceived. Read the
        # attached event now so even an eager app sees the HEADERS priority.
        initial = self._pending_priorities.pop(request.stream_id, None)
        if request.priority_updated is not None:
            initial = (request.priority_updated.weight, request.priority_updated.depends_on)
        weight, depends_on = initial or (16, push_parent or 0)
        raw_path: bytes | None = None
        protocol: bytes | None = None
        for name, value in request.headers:
            if name == b":method":
                method = value.upper()
            elif name == b":path":
                raw_path = value
            elif name == b":protocol":
                protocol = value

        if method == b"CONNECT" and (raw_path is None or protocol != b"websocket"):
            # Must be ordinary connect or non-websocket
            try:
                self.connection.reset_stream(request.stream_id)
            except h2.exceptions.StreamClosedError:
                pass  # The peer also reset the stream in this batch.
            await self._flush()
            await self._update_idle()
            return
        elif method == b"CONNECT":
            self.streams[request.stream_id] = WSStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.ssl,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
                self.tls,
            )
        else:
            self.streams[request.stream_id] = HTTPStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.ssl,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
                self.tls,
            )
        self.stream_buffers[request.stream_id] = StreamBuffer(self.context.event_class)
        # RFC 7540 section 5.3.5 gives a pushed stream a non-exclusive dependency
        # on the stream carrying its PUSH_PROMISE, unless explicitly prioritized.
        try:
            self.priority.insert_stream(request.stream_id, depends_on=push_parent)
        except priority.DuplicateStreamError:
            # Another stream may have named this push as its parent, creating a
            # placeholder without setting the pushed stream's own priority.
            if push_parent is not None and initial is None:
                self.priority.reprioritize(request.stream_id, depends_on=push_parent)
        else:
            self.priority.block(request.stream_id)

        # Count client requests (including h2c stream 1) before an eager app can
        # finish. Server push streams have even IDs and don't consume this limit.
        if request.stream_id % 2:
            self.keep_alive_requests += 1
            self._last_request_id = request.stream_id
            # An eager app can finish a trailers-only response during handle().
            # The peer's upload remains open independently of the app's lifetime.
            if request.stream_ended is None:
                self._stream_credit[request.stream_id] = 0
                if self.config.h2_initial_window_size == 0:
                    self._pending_windows.add(request.stream_id)
        start = Request(
            stream_id=request.stream_id,
            headers=filter_pseudo_headers(request.headers),
            http_version="2",
            method=method.decode("latin-1"),
            raw_path=raw_path,
            state=self.connection_state,
            end_stream=request.stream_ended is not None,
            priority={"weight": weight, "depends_on": depends_on},
        )
        if self.config.max_app_queue_size == 0 and method == b"CONNECT":
            # Trio's unbuffered channel can block even on websocket.connect.
            self._queue_input(request.stream_id, start)
        else:
            await self.streams[request.stream_id].handle(start)
        await self.context.mark_request()

    async def _create_server_push(
        self, stream_id: int, path: bytes, headers: list[tuple[bytes, bytes]]
    ) -> None:
        push_stream_id = self.connection.get_next_available_stream_id()
        request_headers = [(b":method", b"GET"), (b":path", path)]
        request_headers.extend(headers)
        request_headers.extend(self.config.response_headers("h2"))
        try:
            self.connection.push_stream(
                stream_id=stream_id,
                promised_stream_id=push_stream_id,
                request_headers=request_headers,
            )
            # h2 has reserved the ID, but the client can still set priority
            # while we flush PUSH_PROMISE, before the ASGI scope exists.
            self._pending_pushes.add(push_stream_id)
            try:
                await self._flush()
            finally:
                self._pending_pushes.discard(push_stream_id)
        except h2.exceptions.ProtocolError:
            # Client does not accept push promises or we are trying to
            # push on a push promises request.
            pass
        else:
            event = h2.events.RequestReceived(
                stream_id=push_stream_id,
                headers=request_headers,
                stream_ended=h2.events.StreamEnded(stream_id=push_stream_id),
            )
            await self._create_stream(event, push_parent=stream_id)
            await self._end_input(event.stream_id)

    async def _close_stream(self, stream_id: int) -> None:
        self._inputs.pop(stream_id, None)
        if stream_id in self.streams:
            stream = self.streams.pop(stream_id)
            await stream.handle(StreamClosed(stream_id=stream_id))
            await self.has_data.set()

    async def _close(self, *, send_goaway: bool = True) -> None:
        if self.closed:
            return
        self.closed = True
        self._pending_priorities.clear()
        self._pending_windows.clear()
        self._stream_credit.clear()
        if send_goaway:
            self.connection.close_connection(last_stream_id=self._last_request_id)
        for stream_id in list(self.stream_buffers):
            await self._close_buffer(stream_id)
        stream_ids = list(self.streams.keys())
        for stream_id in stream_ids:
            await self._close_stream(stream_id)
        await self.has_data.set()
        if send_goaway:
            await self._flush()
