from __future__ import annotations

from collections.abc import Awaitable, Callable

from aioquic.h3 import events as h3_events
from aioquic.h3.connection import ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.h3.exceptions import NoAvailablePushIDError
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import QuicEvent, StopSendingReceived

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
from ..typing import AppWrapper, ConnectionState, TaskGroup, WorkerContext
from ..utils import filter_pseudo_headers

# Older aioquic versions expose STOP_SENDING only at the QUIC layer.
StopReceived = getattr(h3_events, "StopReceived", StopSendingReceived)


class H3Protocol:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        state: ConnectionState,
        client: tuple[str, int] | None,
        server: tuple[str, int] | None,
        quic: QuicConnection,
        send: Callable[[], Awaitable[None]],
    ) -> None:
        self.app = app
        self.client = client
        self.config = config
        self.context = context
        self.quic = quic
        self.connection = H3Connection(quic)
        self.send = send
        self.server = server
        self.streams: dict[int, HTTPStream | WSStream] = {}
        self.task_group = task_group
        self.state = state

    async def handle(self, quic_event: QuicEvent) -> None:
        events = self.connection.handle_event(quic_event)
        if isinstance(quic_event, StopReceived):
            await self.stream_send(StreamClosed(quic_event.stream_id))
        for event in events:
            match event:
                case DataReceived():
                    stream = self.streams.get(event.stream_id)
                    if stream is None:
                        continue
                    await stream.handle(Body(stream_id=event.stream_id, data=event.data))
                    # A WebSocket close frame can release the stream before the FIN.
                    if event.stream_ended and event.stream_id in self.streams:
                        await stream.handle(EndBody(stream_id=event.stream_id))
                case HeadersReceived():
                    stream = self.streams.get(event.stream_id)
                    if stream is not None:
                        # A trailing header block may arrive before the FIN.
                        if isinstance(stream, HTTPStream):
                            await stream.handle(TrailerHeadersSend(event.stream_id, event.headers))
                    elif not self.context.terminated.is_set():
                        await self._create_stream(event)
                    if event.stream_ended and event.stream_id in self.streams:
                        await self.streams[event.stream_id].handle(EndBody(event.stream_id))
                case StopReceived():
                    await self.stream_send(StreamClosed(event.stream_id))

    async def stream_send(self, event: StreamEvent) -> None:
        match event:
            case Body() | Data():
                self.connection.send_data(event.stream_id, event.data, False)
                await self.send()
            case EndBody() | EndData():
                if isinstance(event, EndBody) and event.headers:
                    self.connection.send_headers(event.stream_id, event.headers, end_stream=True)
                else:
                    data = event.data if isinstance(event, EndData) else b""
                    self.connection.send_data(event.stream_id, data, end_stream=True)
                await self.send()
            case InformationalResponse() | Response():
                self.connection.send_headers(
                    event.stream_id,
                    [(b":status", b"%d" % event.status_code)]
                    + event.headers
                    + self.config.response_headers("h3"),
                    end_stream=isinstance(event, Response) and event.end_stream,
                )
                await self.send()
            case StreamClosed():
                if event.stream_id not in self.streams:
                    return
                await self._close_stream(event.stream_id, abort=event.abort)
                if not self.streams and self.context.terminated.is_set():
                    send_goaway = getattr(self.connection, "send_goaway", None)
                    if send_goaway is not None:
                        send_goaway()
                await self.send()
            case TrailerHeadersSend():
                self.connection.send_headers(event.stream_id, event.headers, event.end_stream)
                await self.send()
            case Request():
                await self._create_server_push(event.stream_id, event.raw_path, event.headers)
            case StreamZeroCopySend():
                pass  # HTTP/3 does not support sendfile.

    async def _create_stream(self, request: HeadersReceived) -> None:
        method: bytes | None = None
        raw_path: bytes | None = None
        protocol: bytes | None = None
        for name, value in request.headers:
            if name == b":method":
                method = value.upper()
            elif name == b":path":
                raw_path = value
            elif name == b":protocol":
                protocol = value

        if method is None:
            return  # Late trailers after an early response.
        if method == b"CONNECT" and (raw_path is None or protocol != b"websocket"):
            # Must be ordinary connect or non-websocket
            self.connection.send_headers(
                request.stream_id,
                [
                    (b":status", b"501"),
                    (b"content-length", b"0"),
                    *self.config.response_headers("h3"),
                ],
                end_stream=True,
            )
            await self.send()
            return
        elif method == b"CONNECT":
            self.streams[request.stream_id] = WSStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                True,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
            )
        else:
            self.streams[request.stream_id] = HTTPStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                True,
                self.client,
                self.server,
                self.stream_send,
                request.stream_id,
            )

        await self.streams[request.stream_id].handle(
            Request(
                stream_id=request.stream_id,
                headers=filter_pseudo_headers(request.headers),
                http_version="3",
                method=method.decode("latin-1"),
                raw_path=raw_path,
                state=self.state,
            )
        )
        await self.context.mark_request()

    async def _create_server_push(
        self, stream_id: int, path: bytes, headers: list[tuple[bytes, bytes]]
    ) -> None:
        request_headers = [(b":method", b"GET"), (b":path", path)]
        request_headers.extend(headers)
        request_headers.extend(self.config.response_headers("h3"))
        try:
            push_stream_id = self.connection.send_push_promise(
                stream_id=stream_id, headers=request_headers
            )
        except NoAvailablePushIDError:
            # Client does not accept push promises or we are trying to
            # push on a push promises request.
            pass
        else:
            event = HeadersReceived(
                stream_id=push_stream_id, stream_ended=True, headers=request_headers
            )
            await self._create_stream(event)
            if event.stream_id in self.streams:
                await self.streams[event.stream_id].handle(EndBody(stream_id=event.stream_id))

    async def close(self) -> None:
        for stream_id in list(self.streams):
            await self._close_stream(stream_id)
        await self.send()

    async def _close_stream(self, stream_id: int, *, abort: bool = False) -> None:
        stream = self.streams.pop(stream_id, None)
        if stream is not None:
            # aioquic 1.9+ can terminate the remaining direction of a request.
            terminate = getattr(self.connection, "terminate_request", None)
            if terminate is not None:
                terminate(stream_id)
            elif abort:
                # Older aioquic has already queued our FIN with the Close frame.
                self.quic.stop_stream(stream_id, ErrorCode.H3_REQUEST_CANCELLED)
            await stream.handle(StreamClosed(stream_id=stream_id))
