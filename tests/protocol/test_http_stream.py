from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, call

import pytest
import pytest_asyncio

from hypercorn.asyncio.statsd import StatsdLogger
from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.logging import Logger
from hypercorn.protocol.events import (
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
from hypercorn.protocol.http_stream import AppState, HTTPStream
from hypercorn.typing import (
    ConnectionState,
    HTTPResponseBodyEvent,
    HTTPResponseStartEvent,
    HTTPScope,
)
from hypercorn.utils import UnexpectedMessageError


@pytest_asyncio.fixture(name="stream")  # type: ignore[untyped-decorator]
async def _stream() -> HTTPStream:
    stream = HTTPStream(
        AsyncMock(), Config(), WorkerContext(None), AsyncMock(), False, None, None, AsyncMock(), 1
    )
    stream.app_put = AsyncMock()
    stream.config._log = AsyncMock(spec=Logger)
    return stream


@pytest.mark.parametrize("http_version", ["1.0", "1.1"])
@pytest.mark.asyncio
async def test_handle_request_http_1(stream: HTTPStream, http_version: str) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version=http_version,
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    stream.task_group.spawn_app.assert_called()  # type: ignore
    scope = stream.task_group.spawn_app.call_args[0][2]  # type: ignore
    extensions = {"http.response.trailers": {}, "http.response.pathsend": {}}
    if http_version == "1.1":
        extensions["http.request.trailers"] = {}
    if stream.context.can_sendfile(False):
        extensions["http.response.zerocopysend"] = {}
    assert scope == {
        "type": "http",
        "http_version": http_version,
        "asgi": {"spec_version": "2.5", "version": "3.0"},
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"a=b",
        "root_path": stream.config.root_path,
        "headers": [],
        "client": None,
        "server": None,
        "extensions": extensions,
        "state": ConnectionState({}),
    }


@pytest.mark.asyncio
async def test_handle_request_http_2(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    stream.task_group.spawn_app.assert_called()  # type: ignore
    scope = stream.task_group.spawn_app.call_args[0][2]  # type: ignore
    assert scope == {
        "type": "http",
        "http_version": "2",
        "asgi": {"spec_version": "2.5", "version": "3.0"},
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"a=b",
        "root_path": stream.config.root_path,
        "headers": [],
        "client": None,
        "server": None,
        "extensions": {
            "http.request.trailers": {},
            "http.response.trailers": {},
            "http.response.pathsend": {},
            "http.response.early_hint": {},
            "http.response.push": {},
        },
        "state": ConnectionState({}),
    }


@pytest.mark.asyncio
async def test_handle_body(stream: HTTPStream) -> None:
    stream.app_state = AppState.RESPONSE
    await stream.handle(Body(stream_id=1, data=b"data"))
    stream.app_put.assert_called()  # type: ignore
    assert stream.app_put.call_args_list == [  # type: ignore
        call({"type": "http.request", "body": b"data", "more_body": True})
    ]


@pytest.mark.asyncio
async def test_handle_end_body(stream: HTTPStream) -> None:
    stream.app_state = AppState.RESPONSE
    stream.app_put = AsyncMock()
    await stream.handle(EndBody(stream_id=1))
    stream.app_put.assert_called()
    assert stream.app_put.call_args_list == [
        call({"type": "http.request", "body": b"", "more_body": False})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("http_version", ["1.1", "2", "3"])
async def test_request_trailers_before_end_body(stream: HTTPStream, http_version: str) -> None:
    await stream.handle(Request(1, [], http_version, "POST", b"/", ConnectionState({})))
    assert stream.scope["extensions"]["http.request.trailers"] == {}
    put = AsyncMock()
    stream.app_put = put
    headers = [(b"x-check", b"ok")]
    await stream.handle(Body(1, b"data"))
    if http_version == "1.1":
        await stream.handle(EndBody(1, headers))
    else:
        await stream.handle(TrailerHeadersSend(1, headers))
        await stream.handle(EndBody(1))
    assert put.await_args_list == [
        call({"type": "http.request", "body": b"data", "more_body": True}),
        call({"type": "http.request.trailers", "headers": headers}),
        call({"type": "http.request", "body": b"", "more_body": False}),
    ]


@pytest.mark.asyncio
async def test_handle_closed(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.handle(StreamClosed(stream_id=1))
    stream.app_put.assert_called()  # type: ignore
    assert stream.app_put.call_args_list == [call({"type": "http.disconnect"})]  # type: ignore


@pytest.mark.asyncio
async def test_response_completed_during_spawn(stream: HTTPStream) -> None:
    stream.app_put = None
    put = AsyncMock()

    async def spawn_app(*args: Any) -> AsyncMock:
        await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
        await stream.app_send({"type": "http.response.body", "body": b"", "more_body": False})
        return put

    stream.task_group.spawn_app.side_effect = spawn_app  # type: ignore
    await stream.handle(Request(1, [], "1.1", "GET", b"/", ConnectionState({})))
    await stream.handle(StreamClosed(1))
    put.assert_awaited_once_with({"type": "http.disconnect"})


@pytest.mark.asyncio
async def test_send_response(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(
        cast(HTTPResponseStartEvent, {"type": "http.response.start", "status": 200, "headers": []})
    )
    assert stream.app_state == AppState.RESPONSE
    await stream.app_send(
        cast(HTTPResponseBodyEvent, {"type": "http.response.body", "body": b"Body"})
    )
    assert stream.app_state == AppState.CLOSED  # type: ignore
    stream.app_put.assert_awaited_once_with({"type": "http.disconnect"})  # type: ignore
    stream.send.assert_called()
    assert stream.send.call_args_list == [
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Body(stream_id=1, data=b"Body")),
        call(EndBody(stream_id=1)),
    ]
    stream.config._log.access.assert_called()
    await stream.handle(StreamClosed(1))
    await stream.app_send(None)
    stream.app_put.assert_awaited_once()  # type: ignore
    stream.config.log.access.assert_awaited_once()  # type: ignore


@pytest.mark.asyncio
async def test_invalid_server_name(stream: HTTPStream) -> None:
    stream.config.server_names = ["hypercorn"]
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"host", b"example.com")],
            raw_path=b"/",
            method="GET",
            state=ConnectionState({}),
        )
    )
    assert stream.send.call_args_list == [  # type: ignore
        call(
            Response(
                stream_id=1,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=404,
            )
        ),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]
    # This shouldn't error
    await stream.handle(Body(stream_id=1, data=b"Body"))


@pytest.mark.asyncio
async def test_send_push(stream: HTTPStream, http_scope: HTTPScope) -> None:
    stream.app_state = AppState.REQUEST
    stream.scope = http_scope
    stream.stream_id = 1
    await stream.app_send({"type": "http.response.push", "path": "/push", "headers": []})
    assert stream.send.call_args_list == [  # type: ignore
        call(
            Request(
                stream_id=1,
                headers=[(b":scheme", b"https")],
                http_version="2",
                method="GET",
                raw_path=b"/push",
                state=ConnectionState({}),
            )
        )
    ]


@pytest.mark.asyncio
async def test_send_early_hint(stream: HTTPStream, http_scope: HTTPScope) -> None:
    stream.app_state = AppState.REQUEST
    stream.scope = http_scope
    stream.stream_id = 1
    await stream.app_send(
        {"type": "http.response.early_hint", "links": [b'</style.css>; rel="preload"; as="style"']}
    )
    assert stream.send.call_args_list == [  # type: ignore
        call(
            InformationalResponse(
                stream_id=1,
                headers=[(b"link", b'</style.css>; rel="preload"; as="style"')],
                status_code=103,
            )
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("te", [b"trailers", b"Trailers"])
async def test_send_trailers(stream: HTTPStream, te: bytes) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"accept", b"*/*"), (b"te", te)],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(
        cast(
            HTTPResponseStartEvent,
            {"type": "http.response.start", "status": 200, "trailers": True},
        )
    )
    await stream.app_send(
        cast(HTTPResponseBodyEvent, {"type": "http.response.body", "body": b"Body"})
    )
    await stream.app_send({"type": "http.response.trailers", "headers": [(b"X", b"V")]})
    assert call(StreamClosed(1)) not in stream.send.await_args_list
    await stream.app_send(None)
    await stream.app_send(None)
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Body(stream_id=1, data=b"Body")),
        call(TrailerHeadersSend(stream_id=1, headers=[(b"X", b"V")])),
        call(StreamClosed(stream_id=1)),
    ]


@pytest.mark.asyncio
async def test_send_trailers_only(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[(b"content-type", b"application/grpc"), (b"te", b"Trailers")],
            raw_path=b"/",
            method="POST",
            state=ConnectionState({}),
        )
    )
    headers = [(b"grpc-status", b"0")]
    await stream.app_send({"type": "http.response.trailers", "headers": headers})
    assert call(StreamClosed(1)) not in stream.send.await_args_list
    await stream.app_send(None)
    await stream.app_send(None)
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=headers, status_code=200, end_stream=True)),
        call(StreamClosed(stream_id=1)),
    ]


@pytest.mark.asyncio
async def test_send_trailers_ignored(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],  # no TE: trailers header
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(
        cast(
            HTTPResponseStartEvent,
            {"type": "http.response.start", "status": 200, "trailers": True},
        )
    )
    await stream.app_send(
        cast(HTTPResponseBodyEvent, {"type": "http.response.body", "body": b"Body"})
    )
    await stream.app_send({"type": "http.response.trailers", "headers": [(b"X", b"V")]})
    assert stream.send.call_args_list == [  # type: ignore
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Body(stream_id=1, data=b"Body")),
        call(EndBody(stream_id=1)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1.1", "2", "3"])
async def test_close_during_final_trailers(stream: HTTPStream, version: str) -> None:
    await stream.handle(
        Request(1, [(b"te", b"Trailers")], version, "GET", b"/", ConnectionState({}))
    )
    await stream.app_send(
        {"type": "http.response.start", "status": 200, "headers": [], "trailers": True}
    )
    await stream.app_send({"type": "http.response.body", "body": b"data", "more_body": False})
    assert stream.app_state == AppState.TRAILERS

    async def disconnect(event: Event) -> None:
        if isinstance(event, TrailerHeadersSend):
            assert stream.app_state == AppState.CLOSED
            await stream.handle(StreamClosed(stream_id=1))

    send = AsyncMock(side_effect=disconnect)
    stream.send = send
    headers = [(b"grpc-status", b"0")]
    await stream.app_send({"type": "http.response.trailers", "headers": headers})
    await stream.app_send(None)
    assert send.await_args_list == [
        call(TrailerHeadersSend(stream_id=1, headers=headers)),
    ]
    stream.config.log.access.assert_awaited_once_with(stream.scope, stream.response, ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1.1", "2", "3"])
async def test_split_trailers(stream: HTTPStream, version: str) -> None:
    await stream.handle(
        Request(1, [(b"te", b"trailers")], version, "POST", b"/", ConnectionState({}))
    )
    await stream.app_send(
        {"type": "http.response.start", "status": 200, "headers": [], "trailers": True}
    )
    await stream.app_send({"type": "http.response.body", "body": b"", "more_body": False})
    first = [(b"x-tag", b"one")]
    last = [(b"x-tag", b"two"), (b"grpc-status", b"0")]
    await stream.app_send(
        {"type": "http.response.trailers", "headers": first, "more_trailers": True}
    )
    stream.send.assert_awaited_once_with(Response(1, [], 200))
    stream.app_put.assert_not_awaited()  # type: ignore
    await stream.app_send({"type": "http.response.trailers", "headers": last})
    stream.app_put.assert_awaited_once_with({"type": "http.disconnect"})  # type: ignore
    assert call(StreamClosed(1)) not in stream.send.await_args_list
    await stream.app_send(None)
    await stream.app_send(None)
    assert stream.send.await_args_list == [
        call(Response(1, [], 200)),
        call(TrailerHeadersSend(1, first + last)),
        call(StreamClosed(1)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2", "3"])
async def test_split_trailers_only(stream: HTTPStream, version: str) -> None:
    await stream.handle(
        Request(1, [(b"te", b"trailers")], version, "POST", b"/", ConnectionState({}))
    )
    first = [(b"content-type", b"application/grpc")]
    last = [(b"grpc-status", b"7")]
    await stream.app_send(
        {"type": "http.response.trailers", "headers": first, "more_trailers": True}
    )
    stream.send.assert_not_awaited()
    stream.app_put.assert_not_awaited()  # type: ignore
    await stream.app_send({"type": "http.response.trailers", "headers": last})
    stream.app_put.assert_awaited_once_with({"type": "http.disconnect"})  # type: ignore
    assert call(StreamClosed(1)) not in stream.send.await_args_list
    await stream.app_send(None)
    await stream.app_send(None)
    assert stream.send.await_args_list == [
        call(Response(1, first + last, 200, end_stream=True)),
        call(StreamClosed(1)),
    ]


@pytest.mark.asyncio
async def test_zero_copy_and_body_close_once(stream: HTTPStream) -> None:
    await stream.handle(Request(1, [], "1.1", "GET", b"/", ConnectionState({})))
    await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
    await stream.app_send(
        {"type": "http.response.body", "body": b"start", "flush": True, "more_body": True}
    )
    headers = [(b"x-check", b"ok")]
    await stream.app_send(
        {
            "type": "http.response.zerocopysend",
            "file": 42,
            "offset": 3,
            "count": 7,
            "headers": headers,
            "more_body": False,
        }
    )
    await stream.app_send(None)
    assert stream.send.await_args_list == [
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(Body(stream_id=1, data=b"start", flush=True)),
        call(ZeroCopySend(stream_id=1, file=42, offset=3, count=7)),
        call(EndBody(stream_id=1, headers=headers)),
        call(StreamClosed(stream_id=1)),
    ]
    stream.config.log.access.assert_awaited_once_with(stream.scope, stream.response, ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize("zero_copy", [True, False])
async def test_pathsend_close_once(stream: HTTPStream, zero_copy: bool) -> None:
    await stream.handle(Request(1, [], "1.1", "GET", b"/", ConnectionState({})))
    stream.scope["extensions"] = {"http.response.zerocopysend": {}} if zero_copy else {}
    path = Path("tests/assets/config.toml")
    await stream.app_send({"type": "http.response.start", "status": 200, "headers": []})
    await stream.app_send({"type": "http.response.pathsend", "path": str(path)})
    await stream.app_send(None)
    assert stream.send.await_args_list == [
        call(Response(stream_id=1, headers=[], status_code=200)),
        call(ZeroCopySend(stream_id=1, file=ANY))
        if zero_copy
        else call(Body(stream_id=1, data=path.read_bytes())),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]
    stream.config.log.access.assert_awaited_once_with(stream.scope, stream.response, ANY)


@pytest.mark.asyncio
async def test_send_app_error(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.app_send(None)
    stream.send.assert_called()  # type: ignore
    assert stream.send.call_args_list == [  # type: ignore
        call(
            Response(
                stream_id=1,
                headers=[(b"content-length", b"0"), (b"connection", b"close")],
                status_code=500,
            )
        ),
        call(EndBody(stream_id=1)),
        call(StreamClosed(stream_id=1)),
    ]
    stream.config._log.access.assert_called()  # type: ignore


@pytest.mark.parametrize(
    "state, message_type",
    [
        (AppState.REQUEST, "not_a_real_type"),
        (AppState.RESPONSE, "http.response.start"),
        (AppState.TRAILERS, "http.response.start"),
        (AppState.CLOSED, "http.response.start"),
        (AppState.CLOSED, "http.response.body"),
        (AppState.CLOSED, "http.response.trailers"),
    ],
)
@pytest.mark.asyncio
async def test_send_invalid_message_given_state(
    stream: HTTPStream, state: AppState, http_scope: HTTPScope, message_type: str
) -> None:
    stream.app_state = state
    stream.scope = http_scope
    with pytest.raises(UnexpectedMessageError):
        await stream.app_send({"type": message_type})  # type: ignore


@pytest.mark.parametrize(
    "status, headers, body",
    [
        ("201 NO CONTENT", [], b""),  # Status should be int
        (200, [("X-Foo", "foo")], b""),  # Headers should be bytes
        (200, [], "Body"),  # Body should be bytes
    ],
)
@pytest.mark.asyncio
async def test_send_invalid_message(
    stream: HTTPStream,
    http_scope: HTTPScope,
    status: Any,
    headers: Any,
    body: Any,
) -> None:
    stream.scope = http_scope
    stream.app_state = AppState.REQUEST
    with pytest.raises((TypeError, ValueError)):
        await stream.app_send(
            cast(
                HTTPResponseStartEvent,
                {"type": "http.response.start", "headers": headers, "status": status},
            )
        )
        await stream.app_send(
            cast(HTTPResponseBodyEvent, {"type": "http.response.body", "body": body})
        )


def test_stream_idle(stream: HTTPStream) -> None:
    assert stream.idle is False


@pytest.mark.asyncio
async def test_closure(stream: HTTPStream) -> None:
    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    assert not stream.closed
    await stream.handle(StreamClosed(stream_id=1))
    assert stream.closed
    await stream.handle(StreamClosed(stream_id=1))
    assert stream.closed
    # It is important that the disconnect message has only been sent
    # once.
    assert stream.app_put.call_args_list == [call({"type": "http.disconnect"})]


@pytest.mark.asyncio
async def test_abnormal_close_logging() -> None:
    config = Config()
    config.accesslog = "-"
    config.statsd_host = "localhost:9125"
    # This exercises an issue where `HTTPStream` at one point called the statsd logger
    # with `response=None` when the statsd logger failed to handle it.
    config.set_statsd_logger_class(StatsdLogger)
    stream = HTTPStream(
        AsyncMock(), config, WorkerContext(None), AsyncMock(), False, None, None, AsyncMock(), 1
    )

    await stream.handle(
        Request(
            stream_id=1,
            http_version="2",
            headers=[],
            raw_path=b"/?a=b",
            method="GET",
            state=ConnectionState({}),
        )
    )
    await stream.handle(StreamClosed(stream_id=1))
