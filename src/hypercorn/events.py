from __future__ import annotations

from abc import ABC
from dataclasses import dataclass
from typing import IO


class Event(ABC):
    pass


@dataclass(frozen=True)
class RawData(Event):
    data: bytes
    address: tuple[str, int] | None = None


@dataclass(frozen=True)
class ZeroCopySend(Event):
    file: IO[bytes]
    offset: int | None = None
    count: int | None = None


@dataclass(frozen=True)
class Closed(Event):
    # A server-initiated close can still write a final protocol frame.
    graceful: bool = False


@dataclass(frozen=True)
class Updated(Event):
    idle: bool
