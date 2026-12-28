from __future__ import annotations

import asyncio

from ..config import Config
from ..statsd import StatsdLogger as Base


class _DummyProto(asyncio.DatagramProtocol):
    pass


class StatsdLogger(Base):
    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self.transport: asyncio.DatagramTransport | None = None

    async def _socket_send(self, message: bytes) -> None:
        if self.transport is None:
            self.transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                _DummyProto, remote_addr=self.address
            )

        self.transport.sendto(message)
