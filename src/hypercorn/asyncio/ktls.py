from __future__ import annotations

import asyncio
import errno
import socket
import ssl
from collections.abc import Awaitable, Callable

from ..ktls import KTLSStream


class AsyncioKTLSStream(KTLSStream):
    def __init__(self, sock: socket.socket, context: ssl.SSLContext) -> None:
        super().__init__(sock, context)
        self._waiters: dict[bool, asyncio.Event] = {}

    async def _wait(self, write: bool) -> None:
        # Either SSL_read or SSL_write can require the opposite direction.
        if write in self._waiters:
            await self._waiters[write].wait()
            return
        loop = asyncio.get_running_loop()
        fd = self.socket.fileno()
        ready = asyncio.Event()
        register = loop.add_writer if write else loop.add_reader
        register(fd, ready.set)
        self._waiters[write] = ready
        try:
            await ready.wait()
        finally:
            self._wake(write)

    def _wake(self, write: bool) -> None:
        ready = self._waiters.pop(write, None)
        if ready is not None:
            loop = asyncio.get_running_loop()
            remove = loop.remove_writer if write else loop.remove_reader
            remove(self.socket.fileno())
            ready.set()

    def _notify_closing(self) -> None:
        self._wake(False)
        self._wake(True)


class KTLSListener:
    """Accept raw sockets before asyncio can attach a memory-BIO transport."""

    def __init__(
        self,
        sock: socket.socket,
        context: ssl.SSLContext,
        timeout: float,
        tasks: asyncio.TaskGroup,
        handler: Callable[[AsyncioKTLSStream], Awaitable[None]],
    ) -> None:
        self.sock = sock
        self.context = context
        self.timeout = timeout
        self.tasks = tasks
        self.handler = handler
        self._accept_task = tasks.create_task(self._accept())

    async def _accept(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    client, _ = await loop.sock_accept(self.sock)
                except OSError as error:
                    if error.errno in {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM}:
                        await asyncio.sleep(0.1)
                        continue
                    if error.errno == errno.ECONNABORTED:
                        continue
                    raise
                self.tasks.create_task(self._serve(client))
                # sock_accept can complete synchronously while the backlog is full.
                await asyncio.sleep(0)
        finally:
            self.sock.close()

    async def _serve(self, client: socket.socket) -> None:
        with client:
            try:
                stream = AsyncioKTLSStream(client, self.context)
            except OSError:
                return
            try:
                try:
                    async with asyncio.timeout(self.timeout):
                        await stream.do_handshake()
                except OSError:
                    return
                await self.handler(stream)
            finally:
                stream.close()

    def close(self) -> None:
        self._accept_task.cancel()
