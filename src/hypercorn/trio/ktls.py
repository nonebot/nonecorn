from __future__ import annotations

import socket
import ssl

import trio

from ..ktls import KTLSStream


class TrioKTLSStream(KTLSStream, trio.abc.Stream):
    def __init__(self, sock: socket.socket, context: ssl.SSLContext) -> None:
        super().__init__(sock, context)
        self._waiters: dict[bool, trio.Event] = {}

    async def _wait(self, write: bool) -> None:
        # SSL_read and SSL_write can both need the same direction. Trio
        # only allows one task to wait on a given fd in each direction.
        if write in self._waiters:
            await self._waiters[write].wait()
            return
        self._waiters[write] = trio.Event()
        wait = trio.lowlevel.wait_writable if write else trio.lowlevel.wait_readable
        try:
            await wait(self.socket.fileno())
        finally:
            self._waiters.pop(write).set()

    def _notify_closing(self) -> None:
        trio.lowlevel.notify_closing(self.socket.fileno())

    async def receive_some(self, max_bytes: int | None = None) -> bytes:
        await trio.lowlevel.checkpoint()
        return await self.read(65536 if max_bytes is None else max_bytes)

    async def aclose(self) -> None:
        self.close()
        await trio.lowlevel.checkpoint()


class KTLSListener(trio.abc.Listener[TrioKTLSStream]):
    def __init__(self, listener: trio.SocketListener, context: ssl.SSLContext) -> None:
        self.listener = listener
        self.context = context

    async def accept(self) -> TrioKTLSStream:
        while True:
            stream = await self.listener.accept()
            # Transfer ownership before Trio starts reading from the socket.
            with socket.socket(fileno=stream.socket.detach()) as sock:
                try:
                    return TrioKTLSStream(sock, self.context)
                except OSError:
                    # The peer may already have closed. Handshake errors are
                    # handled separately in the per-connection task.
                    continue

    async def aclose(self) -> None:
        await self.listener.aclose()
