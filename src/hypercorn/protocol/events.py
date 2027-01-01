from __future__ import annotations

from dataclasses import dataclass, field

from hypercorn.typing import ConnectionState, HTTPResponsePriority


@dataclass(frozen=True)
class Event:
    stream_id: int


@dataclass(frozen=True)
class Request(Event):
    headers: list[tuple[bytes, bytes]]
    http_version: str
    method: str
    raw_path: bytes
    state: ConnectionState
    end_stream: bool = False
    priority: HTTPResponsePriority | None = None


@dataclass(frozen=True)
class Body(Event):
    data: bytes
    flush: bool = False


@dataclass(frozen=True)
class ZeroCopySend(Event):
    file: int
    offset: int | None = None
    count: int | None = None


@dataclass(frozen=True)
class TrailerHeadersSend(Event):
    headers: list[tuple[bytes, bytes]] = field(default_factory=list)
    end_stream: bool = True


@dataclass(frozen=True)
class EndBody(Event):
    headers: list[tuple[bytes, bytes]] = field(default_factory=list)


@dataclass(frozen=True)
class Data(Event):
    data: bytes
    flush: bool = False
    automatic_pong: bool = False


@dataclass(frozen=True)
class EndData(Event):
    wait_for_flush: bool = True
    data: bytes = b""


@dataclass(frozen=True)
class Response(Event):
    headers: list[tuple[bytes, bytes]]
    status_code: int
    reason: str = ""
    end_stream: bool = False


@dataclass(frozen=True)
class InformationalResponse(Event):
    headers: list[tuple[bytes, bytes]]
    status_code: int

    def __post_init__(self) -> None:
        status = self.status_code
        if not isinstance(status, int) or not 100 <= status < 200 or status == 101:
            raise ValueError("Expected an integer 1xx status other than 101")


@dataclass(frozen=True)
class StreamClosed(Event):
    abort: bool = False
