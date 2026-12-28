from __future__ import annotations

import trio

from ..config import Config
from ..statsd import StatsdLogger as Base


class StatsdLogger(Base):
    def __init__(self, config: Config) -> None:
        super().__init__(config)
        if isinstance(self.address, tuple):
            family = trio.socket.AF_INET6 if ":" in self.address[0] else trio.socket.AF_INET
            self.socket = trio.socket.socket(family, trio.socket.SOCK_DGRAM)

    async def _socket_send(self, message: bytes) -> None:
        await self.socket.sendto(message, self.address)
