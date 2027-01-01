from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable
from enum import auto, Enum
from time import time
from typing import cast
from urllib.parse import unquote

from .events import (
    Body,
    EndBody,
    Event,
    InformationalResponse,
    Request,
    Response,
    StreamClosed,
    TrailerHeadersSend,
    ZeroCopySend,
)
from ..config import Config
from ..typing import (
    AppWrapper,
    ASGIReceiveEvent,
    ASGISendEvent,
    HTTPEarlyHintEvent,
    HTTPInformationalEvent,
    HTTPResponseBodyEvent,
    HTTPResponsePathsendEvent,
    HTTPResponseStartEvent,
    HTTPResponseTrailersEvent,
    HTTPScope,
    HTTPServerPushEvent,
    HTTPZeroCopySendEvent,
    TaskGroup,
    WorkerContext,
)
from ..utils import (
    build_and_validate_headers,
    ClientDisconnectedError,
    split_list_header,
    suppress_body,
    UnexpectedEventError,
    UnexpectedMessageError,
    UnsupportedMessageError,
    valid_server_name,
)

PUSH_VERSIONS = {"2", "3"}
INFORMATIONAL_VERSIONS = {"1.1", "2", "3"}


class AppState(Enum):
    OPEN = auto()
    REQUEST = auto()
    RESPONSE = auto()
    TRAILERS = auto()
    CLOSED = auto()


class HTTPStream:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        task_group: TaskGroup,
        ssl: bool,
        client: tuple[str, int] | None,
        server: tuple[str, int] | None,
        send: Callable[[Event], Awaitable[None]],
        stream_id: int,
        tls: dict | None = None,
        ktls_tx: bool = False,
    ) -> None:
        self.app = app
        self.app_put: Callable[[ASGIReceiveEvent], Awaitable[None]] | None = None
        self.app_state = AppState.OPEN
        self.client = client
        self.closed = False
        self.config = config
        self.context = context
        self.response: HTTPResponseStartEvent
        self.scope: HTTPScope
        self.send = send
        self.scheme = "https" if ssl else "http"
        self.server = server
        self.start_time: float
        self.stream_id = stream_id
        self.task_group = task_group
        self.tls = tls
        self.ktls_tx = ktls_tx
        self._expect_continue = False
        self._trailers_only = False
        self._stream_closed_sent = False
        self._disconnect_pending = False
        self._trailer_headers: list[tuple[bytes, bytes]] = []

    @property
    def idle(self) -> bool:
        return False

    async def handle(self, event: Event) -> None:
        match event, self.app_state:
            case Body(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                assert self.app_put is not None
                await self.app_put(
                    {"type": "http.request", "body": bytes(event.data), "more_body": True}
                )
            case Body(), AppState.CLOSED:
                pass  # Ignore as app has finished
            case EndBody(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                assert self.app_put is not None
                # h11 includes trailers in EndBody. Deliver them before the final request event.
                if event.headers:
                    await self.app_put({"type": "http.request.trailers", "headers": event.headers})
                await self.app_put({"type": "http.request", "body": b"", "more_body": False})
            case TrailerHeadersSend(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                assert self.app_put is not None
                await self.app_put({"type": "http.request.trailers", "headers": event.headers})
            case EndBody() | TrailerHeadersSend(), AppState.CLOSED:
                pass  # Ignore as app has finished
            case Request(), AppState.OPEN:
                self.start_time = time()
                path, _, query_string = event.raw_path.partition(b"?")
                self.scope = {
                    "type": "http",
                    "http_version": event.http_version,
                    "asgi": {"spec_version": "2.5", "version": "3.0"},
                    "method": event.method,
                    "scheme": self.scheme,
                    "path": unquote(path.decode("latin-1")),
                    "raw_path": path,
                    "query_string": query_string,
                    "root_path": self.config.root_path,
                    "headers": event.headers,
                    "client": self.client,
                    "server": self.server,
                    "state": event.state.copy(),  # type: ignore[typeddict-item]
                    "extensions": {},
                }

                if event.http_version in {"1.1", "2", "3"}:
                    self.scope["extensions"]["http.request.trailers"] = {}
                self.scope["extensions"]["http.response.trailers"] = {}
                self.scope["extensions"]["http.response.pathsend"] = {}
                if event.http_version == "2":
                    self.scope["extensions"]["http.response.priority"] = (
                        dict(event.priority)
                        if event.priority is not None
                        else {"weight": 16, "depends_on": 0}
                    )
                if event.http_version in PUSH_VERSIONS:
                    self.scope["extensions"]["http.response.push"] = {}
                elif self.ktls_tx or self.context.can_sendfile(self.scheme == "https"):
                    self.scope["extensions"]["http.response.zerocopysend"] = {}
                if self.scheme == "https" and self.tls:
                    self.scope["extensions"]["tls"] = self.tls.copy()

                if event.http_version in INFORMATIONAL_VERSIONS:
                    self.scope["extensions"]["http.response.early_hint"] = {}
                    self.scope["extensions"]["http.response.informational"] = {}

                if valid_server_name(self.config, event.headers):
                    self._expect_continue = self._expects_continue(event)
                    self.app_state = AppState.REQUEST
                    self.app_put = await self.task_group.spawn_app(
                        self.app, self.config, self.scope, self.app_send
                    )
                    if self._disconnect_pending:
                        await self._notify_disconnect()
                    elif (
                        self._expect_continue
                        and event.http_version in {"2", "3"}
                        and self.app_state == AppState.REQUEST
                    ):
                        # An eager app may already have sent 100 or a final response.
                        # Otherwise the peer can be waiting for us before sending DATA.
                        await self._send_informational(
                            {"type": "http.response.informational", "status": 100}
                        )
                else:
                    await self._send_error_response(404)
                    await self._close_stream()
            case StreamClosed(), AppState.OPEN | AppState.CLOSED:
                self.app_state = AppState.CLOSED
                self.closed = True
            case StreamClosed(), AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS:
                self.app_state = AppState.CLOSED
                self.closed = True
                await self._notify_disconnect()
                await self.config.log.access(self.scope, None, time() - self.start_time)
            case _, _:
                original_state = self.app_state
                self.app_state = AppState.CLOSED
                raise UnexpectedEventError(str(original_state), str(type(event)))

    async def app_send(self, message: ASGISendEvent | None) -> None:
        match message, self.app_state, self.closed:
            case (
                {
                    "type": "http.response.body"
                    | "http.response.zerocopysend"
                    | "http.response.pathsend"
                },
                AppState.RESPONSE,
                False,
            ):
                await self._send_body(
                    cast(
                        HTTPResponseBodyEvent | HTTPZeroCopySendEvent | HTTPResponsePathsendEvent,
                        message,
                    )
                )
            case (
                {"type": "http.response.early_hint" | "http.response.informational"},
                AppState.REQUEST,
                False,
            ):
                await self._send_informational(
                    cast(HTTPEarlyHintEvent | HTTPInformationalEvent, message)
                )
            case {"type": "http.response.push"}, AppState.REQUEST | AppState.RESPONSE, False:
                message = cast(HTTPServerPushEvent, message)
                if self.scope["http_version"] in PUSH_VERSIONS:
                    if not isinstance(message["path"], str):
                        raise TypeError(f"{message['path']} must be str")
                    headers = [(b":scheme", self.scope["scheme"].encode())]
                    for name, value in self.scope["headers"]:
                        if name == b"host":
                            headers.append((b":authority", value))
                    headers.extend(build_and_validate_headers(message["headers"]))
                    await self.send(
                        Request(
                            stream_id=self.stream_id,
                            headers=headers,
                            http_version=self.scope["http_version"],
                            method="GET",
                            raw_path=message["path"].encode(),
                            state=self.scope["state"],
                        )
                    )
                else:
                    raise UnsupportedMessageError(message["type"], self.scope["http_version"])
            case {"type": "http.response.start"}, AppState.REQUEST, False:
                message = cast(HTTPResponseStartEvent, message)
                status = int(message["status"])
                if status < 200:
                    raise ValueError("Use http.response.informational for 1xx responses")
                self.response = message
                headers = build_and_validate_headers(self.response.get("headers", []))
                self.app_state = AppState.RESPONSE
                await self.send(
                    Response(
                        stream_id=self.stream_id,
                        headers=headers,
                        status_code=status,
                    )
                )
            case (
                {"type": "http.response.trailers"},
                AppState.REQUEST | AppState.RESPONSE | AppState.TRAILERS,
                False,
            ):
                await self._send_trailers(cast(HTTPResponseTrailersEvent, message))
            case None, AppState.REQUEST, False:
                await self._send_error_response(500)
                await self._close_stream()
            case None, _, _:
                await self._close_stream()
            case _, _, True:
                raise ClientDisconnectedError()
            case _, _, _:
                original_state = self.app_state
                self.app_state = AppState.CLOSED
                raise UnexpectedMessageError(original_state, message["type"])

    @staticmethod
    def _expects_continue(request: Request) -> bool:
        if request.end_stream or request.http_version == "1.0":
            return False
        expect = False
        for name, value in request.headers:
            name = name.lower()
            if name == b"content-length" and re.fullmatch(rb"0+", value.strip()):
                return False
            if name == b"expect" and b"100-continue" in split_list_header(
                value.lower(), preserve_quotes=True
            ):
                expect = True
        return expect

    async def _send_informational(
        self, message: HTTPEarlyHintEvent | HTTPInformationalEvent
    ) -> None:
        if self.scope["http_version"] not in INFORMATIONAL_VERSIONS:
            raise UnsupportedMessageError(message["type"], self.scope["http_version"])

        fields: Iterable[tuple[bytes, bytes]]
        if message["type"] == "http.response.early_hint":
            status = 103
            fields = ((b"link", link) for link in message["links"])
        else:
            status = message["status"]
            fields = message.get("headers", [])

        headers = []
        for name, value in fields:
            name = name.lower()
            if not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9a-z-]+", name) or re.search(
                rb"[\x00-\x08\x0a-\x1f\x7f]", value
            ):
                raise ValueError("Invalid informational response header")
            if name in {b"content-length", b"transfer-encoding"}:
                raise ValueError("Informational responses cannot have body framing headers")
            headers.append((name, value.strip(b" \t")))

        event = InformationalResponse(self.stream_id, headers, status)
        if status == 100:
            if not self._expect_continue:
                return
            self._expect_continue = False
        await self.send(event)

    async def _send_body(
        self, message: HTTPResponseBodyEvent | HTTPZeroCopySendEvent | HTTPResponsePathsendEvent
    ) -> None:
        if not suppress_body(self.scope["method"], int(self.response["status"])):
            if message["type"] == "http.response.body":
                if message.get("body", b""):
                    await self.send(
                        Body(
                            self.stream_id,
                            bytes(message["body"]),
                            flush=message.get("flush", False),
                        )
                    )
            elif message["type"] == "http.response.zerocopysend":
                await self.send(
                    ZeroCopySend(
                        self.stream_id,
                        message["file"],
                        message.get("offset"),
                        message.get("count"),
                    )
                )
            else:
                await self._send_path(message["path"])

        if not message.get("more_body", False) and not self.closed:
            if self.response.get("trailers", False):
                self.app_state = AppState.TRAILERS
            else:
                headers = (
                    []
                    if message["type"] == "http.response.pathsend"
                    else list(message.get("headers", []))
                )
                await self._send_closed(EndBody(self.stream_id, headers))

    async def _send_path(self, path: str) -> None:
        try:
            file = await self.context.run_sync(lambda: open(path, "rb"))
        except FileNotFoundError:
            return

        with file:
            if "http.response.zerocopysend" in self.scope["extensions"]:
                await self.send(ZeroCopySend(self.stream_id, file.fileno()))
            else:
                while chunk := await self.context.run_sync(lambda: file.read(65536)):
                    await self.send(Body(self.stream_id, chunk))

    async def _send_trailers(self, message: HTTPResponseTrailersEvent) -> None:
        # RFC 9110 section 10.1.4 and RFC 9112 section 7.4 allow other
        # transfer codings alongside the bare "trailers" member in HTTP/1.1.
        te = (value.lower() for name, value in self.scope["headers"] if name.lower() == b"te")
        if self.scope["http_version"] == "1.1":
            accepted = any(
                b"trailers" in split_list_header(value, preserve_quotes=True) for value in te
            )
        else:
            accepted = b"trailers" in te
        if self.app_state == AppState.REQUEST:
            if self.scope["http_version"] not in ("2", "3") or not accepted:
                raise UnexpectedMessageError(self.app_state, message["type"])
            self._trailers_only = True

        self.app_state = AppState.TRAILERS
        # ASGI can split trailers across messages, but HTTP needs one final block.
        if accepted:
            self._trailer_headers.extend(build_and_validate_headers(message.get("headers", [])))
        if message.get("more_trailers", False):
            return

        headers = self._trailer_headers
        if self._trailers_only:
            # gRPC trailers-only responses end on the initial HEADERS frame.
            self.response = {"type": "http.response.start", "status": 200, "headers": headers}
            await self._send_closed(
                Response(self.stream_id, headers, status_code=200, end_stream=True)
            )
        elif headers:
            await self._send_closed(TrailerHeadersSend(self.stream_id, headers))
        else:
            await self._send_closed(EndBody(stream_id=self.stream_id))

    async def _send_error_response(self, status_code: int) -> None:
        self.response = {"type": "http.response.start", "status": status_code, "headers": []}
        await self._send_closed(
            Response(
                stream_id=self.stream_id,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=status_code,
            ),
            EndBody(stream_id=self.stream_id),
        )

    async def _send_closed(self, *events: Event) -> None:
        # Sending a final frame may synchronously re-enter handle(StreamClosed).
        self.app_state = AppState.CLOSED
        for event in events:
            await self.send(event)
        # The app may call receive() again before it returns and releases the stream.
        await self._notify_disconnect()
        await self.config.log.access(self.scope, self.response, time() - self.start_time)

    async def _notify_disconnect(self) -> None:
        # An eager app can finish its response before spawn_app returns.
        self._disconnect_pending = self.app_put is None
        if self.app_put is not None:
            await self.app_put({"type": "http.disconnect"})

    async def _close_stream(self) -> None:
        # Release the stream when the app exits, after the final frame has been sent.
        if self.closed or self._stream_closed_sent:
            return
        self.app_state = AppState.CLOSED
        self._stream_closed_sent = True
        await self.send(StreamClosed(stream_id=self.stream_id))
