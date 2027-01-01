from __future__ import annotations

import os
import socket
import ssl
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import suppress

from .events import ZeroCopySend
from .sendfile import sendfile
from .typing import WorkerContext

# Linux UAPI constants not exposed by all Python builds.
SOL_TLS = getattr(socket, "SOL_TLS", 282)
TLS_TX = getattr(socket, "TLS_TX", 1)


def enable_ktls(context: ssl.SSLContext) -> bool:
    option = getattr(ssl, "OP_ENABLE_KTLS", None)
    if sys.platform != "linux" or not option or not hasattr(os, "sendfile"):
        return False
    context.options |= option
    return bool(context.options & option)


def ktls_send_active(sock: ssl.SSLSocket) -> bool:
    # Request just the four-byte tls_crypto_info header. Linux only returns
    # it once OpenSSL has installed the transmit keys on this particular fd.
    try:
        return len(sock.getsockopt(SOL_TLS, TLS_TX, 4)) == 4
    except OSError:
        return False


class KTLSStream(ABC):
    """Drive OpenSSL on a nonblocking TCP socket so it can negotiate kTLS."""

    def __init__(self, sock: socket.socket, context: ssl.SSLContext) -> None:
        sock.setblocking(False)
        self.socket = context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        self.ktls_tx = False
        self._handshaken = False

    @abstractmethod
    async def _wait(self, write: bool) -> None: ...

    @abstractmethod
    def _notify_closing(self) -> None: ...

    async def _retry[T](self, operation: Callable[..., T], *args: object) -> T:
        while not self.is_closing():
            try:
                return operation(*args)
            except ssl.SSLWantReadError:
                await self._wait(False)
            except ssl.SSLWantWriteError:
                await self._wait(True)
        raise ConnectionError("TLS connection closed")

    async def do_handshake(self) -> None:
        await self._retry(self.socket.do_handshake)
        self._handshaken = True
        self.ktls_tx = ktls_send_active(self.socket)

    async def read(self, size: int) -> bytes:
        return await self._retry(self.socket.recv, size)

    async def send_all(self, data: bytes | bytearray | memoryview) -> None:
        remaining = memoryview(data)
        while remaining:
            sent = await self._retry(self.socket.send, remaining)
            if not sent:
                raise ConnectionError("TLS connection closed during write")
            remaining = remaining[sent:]

    async def wait_send_all_might_not_block(self) -> None:
        await self._wait(True)

    async def send_file(self, event: ZeroCopySend, context: WorkerContext) -> None:
        # Even an unsolicited ASGI zerocopysend must stay encrypted if the
        # kernel declined offload. Never pass a userspace TLS fd to sendfile.
        await sendfile(
            event,
            context,
            self.send_all,
            self.socket.fileno if self.ktls_tx else None,
            self.wait_send_all_might_not_block,
        )

    def is_closing(self) -> bool:
        return self.socket.fileno() < 0

    def close(self) -> None:
        if not self.is_closing():
            self._notify_closing()
            # Send close_notify without waiting for the peer to respond.
            if self._handshaken:
                with suppress(OSError):
                    self.socket.unwrap()
            self.socket.close()
