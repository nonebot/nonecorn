from __future__ import annotations

import asyncio
import os
from collections.abc import Generator
from ssl import SSLError
from typing import Any, IO, Optional

from .task_group import TaskGroup
from .worker_context import AsyncioSingleTask, WorkerContext
from ..config import Config
from ..events import Closed, Event, RawData, Updated, ZeroCopySend
from ..ktls import KTLSStream
from ..protocol import ProtocolWrapper
from ..sendfile import sendfile
from ..typing import AppWrapper, ConnectionState, LifespanState
from ..utils import (
    can_sendfile,
    check_uvloop,
    ClientDisconnectedError,
    get_tls_info,
    is_ssl,
    parse_socket_addr,
)

MAX_RECV = 2**16


class TCPServer:
    def __init__(
        self,
        app: AppWrapper,
        loop: asyncio.AbstractEventLoop,
        config: Config,
        context: WorkerContext,
        state: LifespanState,
        reader: asyncio.StreamReader | KTLSStream,
        writer: asyncio.StreamWriter | KTLSStream,
    ) -> None:
        self.app = app
        self.config = config
        self.context = context
        self.lifespan_state = state
        self.loop = loop
        self.protocol: ProtocolWrapper
        self.reader = reader
        self.writer = writer
        # Set the buffer to 0 to avoid the problem of sending file before headers.
        if not isinstance(writer, KTLSStream) and can_sendfile(loop, is_ssl(writer.transport)):
            writer.transport.set_write_buffer_limits(0)
        self.send_lock = asyncio.Lock()
        self._writable: asyncio.Event | None = None
        self.idle_task = AsyncioSingleTask()

    def __await__(self) -> Generator[Any]:
        return self.run().__await__()

    async def run(self) -> None:
        if isinstance(self.writer, KTLSStream):
            socket = ssl_object = self.writer.socket
            ktls_tx = self.writer.ktls_tx
        else:
            socket = self.writer.get_extra_info("socket")
            ssl_object = self.writer.get_extra_info("ssl_object")
            ktls_tx = False
        tls = None

        try:
            client = parse_socket_addr(socket.family, socket.getpeername())
            server = parse_socket_addr(socket.family, socket.getsockname())
            if ssl_object is not None:
                ssl = True
                alpn_protocol = ssl_object.selected_alpn_protocol()
                tls = get_tls_info(ssl_object, self.config.cert_pem)
            else:
                ssl = False
                alpn_protocol = "http/1.1"

            async with TaskGroup(self.loop) as task_group:
                self._task_group = task_group
                self.protocol = ProtocolWrapper(
                    self.app,
                    self.config,
                    self.context,
                    task_group,
                    ConnectionState(self.lifespan_state),
                    ssl,
                    client,
                    server,
                    self.protocol_send,
                    alpn_protocol,
                    tls,
                    ktls_tx,
                )
                await self.protocol.initiate()
                await self.idle_task.restart(task_group, self._idle_timeout)
                await self._read_data()
                await self.idle_task.stop()
        except OSError:
            pass
        except BaseExceptionGroup as error:
            _, other_errors = error.split(asyncio.CancelledError)
            if other_errors is not None:
                await self.config.log.exception(
                    "An error has occurred within Hypercorn. Please report this bug"
                )
        except Exception:
            await self.config.log.exception(
                "An error has occurred within Hypercorn. Please report this bug"
            )
        finally:
            await self._close()

    async def protocol_send(self, event: Event) -> None:
        match event:
            case Closed():
                await self._close()
            case RawData():
                try:
                    async with self.send_lock:
                        if not self.writer.is_closing():
                            await self._send_all(event.data)
                except (OSError, RuntimeError):
                    await self.protocol.handle(Closed())
            case ZeroCopySend():
                try:
                    async with self.send_lock:
                        if self.writer.is_closing():
                            return
                        if isinstance(self.writer, KTLSStream):
                            await self.writer.send_file(event, self.context)
                            return
                        await self.writer.drain()
                        if not self.writer.is_closing():
                            await self.zerocopysend(event.file, event.offset, event.count)
                except BaseException as error:
                    # h11 has committed the length. A failed or cancelled transfer
                    # must not be followed by another chunk or another response.
                    self._close_writer()
                    await self.protocol.handle(Closed())
                    if isinstance(error, ConnectionError):
                        raise ClientDisconnectedError() from error
                    raise
            case Updated() if not self.writer.is_closing():
                if event.idle:
                    await self.idle_task.restart(self._task_group, self._idle_timeout)
                else:
                    await self.idle_task.stop()

    async def _send_all(self, data: bytes) -> None:
        if isinstance(self.writer, KTLSStream):
            await self.writer.send_all(data)
        else:
            self.writer.write(data)
            await self.writer.drain()

    async def _wait_writable(self) -> None:
        assert not isinstance(self.writer, KTLSStream)
        # uvloop already owns the transport fd. Watch a duplicate only while
        # blocked and release it even if the transfer is cancelled.
        with self.writer.get_extra_info("socket").dup() as sock:
            writable = asyncio.Event()
            self.loop.add_writer(sock.fileno(), writable.set)
            self._writable = writable
            try:
                await writable.wait()
            finally:
                self._writable = None
                self.loop.remove_writer(sock.fileno())
        if self.writer.is_closing():
            raise ConnectionError("Connection closed during sendfile")

    def _close_writer(self) -> None:
        self.writer.close()
        if self._writable is not None:
            self._writable.set()

    async def zerocopysend(
        self, file: IO[bytes], offset: Optional[int] = None, count: Optional[int] = None
    ) -> None:
        assert not isinstance(self.writer, KTLSStream)
        if check_uvloop(self.loop):
            sock = self.writer.get_extra_info("socket")
            await sendfile(
                ZeroCopySend(file, offset, count),
                self.context,
                self._send_all,
                sock.fileno if sock is not None and not is_ssl(self.writer.transport) else None,
                self._wait_writable,
            )
            return

        if offset is None:
            offset = os.lseek(file.fileno(), 0, os.SEEK_CUR)
        if count is None:
            count = os.fstat(file.fileno()).st_size - offset
        loop_sendfile = getattr(self.loop, "sendfile", None)
        while count > 0 and loop_sendfile is not None:
            try:
                sent = await loop_sendfile(self.writer.transport, file, offset, count)
            except (NotImplementedError, asyncio.SendfileNotAvailableError):
                break
            if not sent:
                raise OSError("Unexpected EOF during sendfile")
            offset += sent
            count -= sent

        if count > 0:
            await sendfile(ZeroCopySend(file, offset, count), self.context, self._send_all)

    async def _read_data(self) -> None:
        while True:
            try:
                data = await asyncio.wait_for(self.reader.read(MAX_RECV), self.config.read_timeout)
            except (ConnectionError, OSError, TimeoutError, SSLError):
                await self.protocol.handle(Closed())
                break
            else:
                await self.protocol.handle(RawData(data))
                if data == b"":
                    break

    async def _close(self) -> None:
        if isinstance(self.writer, KTLSStream):
            self.writer.close()
            await self.idle_task.stop()
            return
        try:
            self.writer.write_eof()
        except (NotImplementedError, OSError, RuntimeError):
            pass  # Likely SSL connection

        try:
            self._close_writer()
            await self.writer.wait_closed()
        except (
            OSError,
            RuntimeError,
            asyncio.CancelledError,
            SSLError,
        ):
            pass  # Already closed
        finally:
            await self.idle_task.stop()

    async def _initiate_server_close(self) -> None:
        try:
            await self.protocol.handle(Closed(graceful=True))
        finally:
            self._close_writer()

    async def _idle_timeout(self) -> None:
        try:
            await asyncio.wait_for(self.context.terminated.wait(), self.config.keep_alive_timeout)
        except TimeoutError:
            pass
        await asyncio.shield(self._initiate_server_close())
