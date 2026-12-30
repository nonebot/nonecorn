from __future__ import annotations

from dataclasses import dataclass, field

from hypercorn.typing import ConnectionState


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
        if self.status_code >= 200 or self.status_code < 100:
            raise ValueError(f"Status code must be 1XX not {self.status_code}")


@dataclass(frozen=True)
class StreamClosed(Event):
    abort: bool = False
