from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from itertools import chain
from typing import cast

import h11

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
from ..events import Closed, Event, RawData, Updated, ZeroCopySend
from ..typing import AppWrapper, ConnectionState, H11SendableEvent, TaskGroup, WorkerContext
from ..utils import split_list_header, UnexpectedEventError


class SendfileData:
    def __init__(self, count: int) -> None:
        self.count = count

    def __len__(self) -> int:
        return self.count


class H2CProtocolRequiredError(Exception):
    def __init__(self, data: bytes, eof: bool, request: h11.Request) -> None:
        settings = b""
        headers = [(b":method", request.method), (b":path", request.target)]
        for name, value in request.headers:
            if name.lower() == b"http2-settings":
                settings = value
            elif name.lower() == b"host":
                headers.append((b":authority", value))
            headers.append((name, value))

        self.data = data
        self.eof = eof
        self.headers = headers
        self.settings = settings


class H2ProtocolAssumedError(Exception):
    def __init__(self, data: bytes, eof: bool) -> None:
        self.data = data
        self.eof = eof


class H11WSConnection:
    # This class matches the h11 interface, and either passes data
    # through without altering it (for Data, EndData) or sends h11
    # events (Response, Body, EndBody).
    our_state = h11.MUST_CLOSE  # Prevents recycling the connection
    they_are_waiting_for_100_continue = False
    their_state = h11.MUST_CLOSE
    trailing_data = (b"", False)

    def __init__(self, h11_connection: h11.Connection, stream_id: int) -> None:
        self.stream_id = stream_id
        self.buffer = bytearray(h11_connection.trailing_data[0])
        self.eof = h11_connection.trailing_data[1]
        self.h11_connection = h11_connection

    def receive_data(self, data: bytes) -> None:
        if data == b"":
            self.eof = True
        else:
            self.buffer.extend(data)

    def next_event(self) -> h11.ConnectionClosed | Data | type[h11.NEED_DATA]:
        if self.eof:
            return h11.ConnectionClosed()
        elif self.buffer:
            event = Data(stream_id=self.stream_id, data=bytes(self.buffer))
            self.buffer = bytearray()
            return event
        else:
            return h11.NEED_DATA

    def send(self, event: H11SendableEvent) -> bytes:
        return self.h11_connection.send(event)

    def start_next_cycle(self) -> None:
        pass

    def send_with_data_passthrough(self, event: h11.Data) -> list[bytes] | None:
        return self.h11_connection.send_with_data_passthrough(event)


class H11Protocol:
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
        ktls_tx: bool = False,
    ) -> None:
        self.app = app
        self.can_read = context.event_class()
        self.client = client
        self.config = config
        self.connection: h11.Connection | H11WSConnection = h11.Connection(
            h11.SERVER, max_incomplete_event_size=self.config.h11_max_incomplete_size
        )
        self.context = context
        self.keep_alive_requests = 0
        self.send = send
        self.server = server
        self.ssl = ssl
        self.tls = tls
        self.ktls_tx = ktls_tx
        self.stream: HTTPStream | WSStream | None = None
        self.stream_id = 1
        self._closed = False
        self.task_group = task_group
        self.connection_state = connection_state

    async def initiate(self) -> None:
        pass

    async def handle(self, event: Event) -> None:
        match event:
            case RawData():
                self.connection.receive_data(event.data)
                await self._handle_events()
            case Closed():
                self._closed = True
                await self.can_read.set()
                await self._close_stream()

    async def stream_send(self, event: StreamEvent) -> None:
        # A previous app can finish its background work after the next request starts.
        if event.stream_id != self.stream_id:
            return
        match event:
            case Body():
                await self._send_h11_event(h11.Data(data=event.data))
            case Data():
                await self.send(RawData(data=event.data))
            case StreamZeroCopySend():
                await self._send_file(event)
            case EndBody() | TrailerHeadersSend():
                await self._send_h11_event(h11.EndOfMessage(headers=event.headers))
                if event.stream_id == self.stream_id:
                    await self._maybe_recycle()
            case EndData():
                if event.data:
                    await self.send(RawData(data=event.data))
            case InformationalResponse():
                waiting = self.connection.they_are_waiting_for_100_continue
                if event.status_code == 100 and not waiting:
                    return  # Already sent automatically, or the upload has begun.
                if event.status_code != 100 and waiting:
                    # h11 clears the expectation on *any* 1xx, including an eager 103.
                    await self._send_informational(100, [])
                await self._send_informational(event.status_code, event.headers)
            case Response():
                if event.status_code >= 200:
                    headers = list(chain(event.headers, self.config.response_headers("h11")))
                    if self.keep_alive_requests >= self.config.keep_alive_max_requests:
                        headers.append((b"connection", b"close"))
                    await self._send_h11_event(
                        h11.Response(
                            headers=headers,
                            status_code=event.status_code,
                            reason=event.reason.encode("ascii"),
                        )
                    )
                else:
                    await self._send_informational(event.status_code, event.headers, event.reason)
            case StreamClosed():
                await self._close_stream()
                await self._maybe_recycle()

    async def _send_informational(
        self, status: int, headers: list[tuple[bytes, bytes]], reason: str = ""
    ) -> None:
        await self._send_h11_event(
            h11.InformationalResponse(
                status_code=status,
                headers=headers + self.config.response_headers("h11"),
                reason=reason.encode("ascii"),
            )
        )

    async def _handle_events(self) -> None:
        while not self._closed:
            if self.connection.they_are_waiting_for_100_continue:
                await self._send_informational(100, [])

            try:
                event = self.connection.next_event()
            except h11.RemoteProtocolError as error:
                if self.connection.our_state in {h11.IDLE, h11.SEND_RESPONSE}:
                    await self._send_error_response(error.error_status_hint)
                await self._close_stream()
                await self._close_connection()
                break
            else:
                match event, self.stream:
                    case h11.ConnectionClosed(), WSStream():
                        await self._close_stream()
                        break
                    case h11.ConnectionClosed() | h11.NEED_DATA(), _:
                        break
                    case h11.Data(), HTTPStream():
                        await self.stream.handle(Body(stream_id=self.stream_id, data=event.data))
                    case h11.Data(), None:
                        pass
                    case Data(), WSStream():
                        await self.stream.handle(event)
                    case Data(), None:
                        pass
                    case h11.EndOfMessage(), HTTPStream() | WSStream():
                        await self.stream.handle(
                            EndBody(stream_id=self.stream_id, headers=list(event.headers))
                        )
                        await self._maybe_recycle()
                    case h11.EndOfMessage(), None:
                        await self._maybe_recycle()
                    case h11.PAUSED(), _:
                        await self.can_read.clear()
                        await self.can_read.wait()
                    case h11.Request(), None:
                        await self.send(Updated(idle=False))
                        if not await self._check_protocol(event):
                            break
                        await self._create_stream(event)
                    case _, _:
                        raise UnexpectedEventError(str(type(self.stream)), str(type(event)))

    async def _create_stream(self, request: h11.Request) -> None:
        upgrade_value = ""
        connection_tokens: set[bytes] = set()
        for name, value in request.headers:
            sanitised_name = name.decode("latin1").strip().lower()
            if sanitised_name == "upgrade":
                upgrade_value = value.decode("latin1").strip()
            elif sanitised_name == "connection":
                connection_tokens.update(token.lower() for token in split_list_header(value))

        if (
            b"upgrade" in connection_tokens
            and upgrade_value.lower() == "websocket"
            and request.method.decode("latin1").upper() == "GET"
        ):
            self.stream = WSStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.ssl,
                self.client,
                self.server,
                self.stream_send,
                self.stream_id,
                self.tls,
                self.ktls_tx,
            )
            self.connection = H11WSConnection(cast(h11.Connection, self.connection), self.stream_id)
        else:
            self.stream = HTTPStream(
                self.app,
                self.config,
                self.context,
                self.task_group,
                self.ssl,
                self.client,
                self.server,
                self.stream_send,
                self.stream_id,
                self.tls,
                self.ktls_tx,
            )

        if self.config.h11_pass_raw_headers:
            headers = request.headers.raw_items()
        else:
            headers = list(request.headers)

        await self.stream.handle(
            Request(
                stream_id=self.stream_id,
                headers=headers,
                http_version=request.http_version.decode(),
                method=request.method.decode("ascii").upper(),
                raw_path=request.target,
                state=self.connection_state,
            )
        )
        self.keep_alive_requests += 1
        await self.context.mark_request()

    async def _send_file(self, event: StreamZeroCopySend) -> None:
        position = os.lseek(event.file, 0, os.SEEK_CUR)
        offset = position if event.offset is None else event.offset
        if offset < 0 or (event.count is not None and event.count < 0):
            raise ValueError("offset and count must be non-negative")

        # h11 accounts for Content-Length or emits the chunk header before any
        # file bytes are written. Only promise bytes available at this offset.
        available = max(0, os.fstat(event.file).st_size - offset)
        count = available if event.count is None else min(event.count, available)
        if count == 0:
            return

        with os.fdopen(os.dup(event.file), "rb", buffering=0) as file:
            # h11's passthrough API accepts a sized placeholder despite the bytes annotation.
            placeholder = cast(bytes, SendfileData(count))
            try:
                parts = self.connection.send_with_data_passthrough(h11.Data(data=placeholder))
                for part in parts or []:
                    if part is placeholder:
                        await self.send(ZeroCopySend(file, offset, count))
                    else:
                        await self.send(RawData(data=part))
            except h11.LocalProtocolError:
                await self._close_connection()
                raise
            finally:
                # loop.sendfile updates the position shared by dup and the app's fd.
                file.seek(position)

    async def _send_h11_event(self, event: H11SendableEvent) -> None:
        try:
            data = self.connection.send(event)
        except h11.LocalProtocolError:
            if self.connection.their_state != h11.ERROR:
                await self._close_connection()
                raise
        else:
            await self.send(RawData(data=data))

    async def _send_error_response(self, status_code: int) -> None:
        await self._send_h11_event(
            h11.Response(
                status_code=status_code,
                headers=list(
                    chain(
                        [(b"content-length", b"0"), (b"connection", b"close")],
                        self.config.response_headers("h11"),
                    )
                ),
            )
        )
        await self._send_h11_event(h11.EndOfMessage())

    async def _maybe_recycle(self) -> None:
        if self._closed:
            return
        # EOF delimits HTTP/1.0 responses without Content-Length. A client may
        # stop uploading as soon as it sees a rejection, so don't wait for its EOF.
        if self.connection.our_state is h11.MUST_CLOSE:
            await self._close_connection()
        elif self.context.terminated.is_set():
            # EndOfMessage may be the end of an upload with a response still pending.
            if self.stream is None:
                await self._close_connection()
        elif self.connection.our_state is h11.DONE and self.connection.their_state is h11.DONE:
            try:
                self.connection.start_next_cycle()
            except h11.LocalProtocolError:
                await self._close_connection()
            else:
                self.stream = None
                self.stream_id += 1
                await self.can_read.set()
                await self.send(Updated(idle=True))

    async def _close_connection(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.can_read.set()
        await self.send(Closed())

    async def _close_stream(self) -> None:
        if self.stream is not None:
            stream = self.stream
            self.stream = None
            await stream.handle(StreamClosed(stream_id=self.stream_id))

    async def _check_protocol(self, event: h11.Request) -> bool:
        mode = "off" if self.ssl else self.config.http2_cleartext_mode(self.client)
        preface = event.method == b"PRI" and event.target == b"*" and event.http_version == b"2.0"
        if preface and mode in {"both", "prior-knowledge"}:
            data, eof = self.connection.trailing_data
            raise H2ProtocolAssumedError(b"PRI * HTTP/2.0\r\n\r\n" + data, eof)
        if preface or mode == "prior-knowledge":
            await self._send_error_response(400)
            await self._close_connection()
            return False
        if mode not in {"both", "upgrade"}:
            return True

        upgrade_value = ""
        has_body = False
        connection_tokens: set[bytes] = set()
        settings_headers = 0
        for name, value in event.headers:
            sanitised_name = name.decode("latin1").strip().lower()
            if sanitised_name == "upgrade":
                upgrade_value = value.decode("latin1").strip()
            elif sanitised_name == "transfer-encoding" or (
                sanitised_name == "content-length" and int(value) != 0
            ):
                has_body = True
            elif sanitised_name == "connection":
                connection_tokens.update(token.lower() for token in split_list_header(value))
            elif sanitised_name == "http2-settings":
                settings_headers += 1

        # h2c Upgrade requests with a body are a pain as the body must
        # be fully received in HTTP/1.1 before the upgrade response
        # and HTTP/2 takes over, so Hypercorn ignores the upgrade and
        # responds in HTTP/1.1. Use a preflight OPTIONS request to
        # initiate the upgrade if really required (or just use h2).
        if (
            upgrade_value.lower() == "h2c"
            and not has_body
            and settings_headers == 1
            and {b"upgrade", b"http2-settings"} <= connection_tokens
        ):
            await self._send_h11_event(
                h11.InformationalResponse(
                    status_code=101,
                    headers=self.config.response_headers("h11")
                    + [(b"connection", b"upgrade"), (b"upgrade", b"h2c")],
                    reason=b"Switching Protocols",
                )
            )
            data, eof = self.connection.trailing_data
            raise H2CProtocolRequiredError(data, eof, event)
        return True
