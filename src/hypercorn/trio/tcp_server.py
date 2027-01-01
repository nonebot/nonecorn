from __future__ import annotations

from collections.abc import Generator
from math import inf
from typing import Any, cast

import trio

from .ktls import TrioKTLSStream
from .task_group import TaskGroup
from .worker_context import TrioSingleTask, WorkerContext
from ..config import Config
from ..events import Closed, Event, RawData, Updated, ZeroCopySend
from ..protocol import ProtocolWrapper
from ..sendfile import sendfile
from ..typing import AppWrapper, ConnectionState, LifespanState
from ..utils import ClientDisconnectedError, get_tls_info, parse_socket_addr

MAX_RECV = 2**16


class TCPServer:
    def __init__(
        self,
        app: AppWrapper,
        config: Config,
        context: WorkerContext,
        state: LifespanState,
        stream: trio.SocketStream | trio.SSLStream[trio.SocketStream] | TrioKTLSStream,
    ) -> None:
        self.app = app
        self.config = config
        self.context = context
        self.protocol: ProtocolWrapper
        self.send_lock = trio.Lock()
        self.idle_task = TrioSingleTask()
        self.stream = stream
        self.state = state

    def __await__(self) -> Generator[Any]:
        return self.run().__await__()

    async def run(self) -> None:
        ktls_tx = False
        if hasattr(self.stream, "do_handshake"):
            ssl_stream = cast("trio.SSLStream[trio.SocketStream] | TrioKTLSStream", self.stream)
            try:
                with trio.fail_after(self.config.ssl_handshake_timeout):
                    await ssl_stream.do_handshake()
            except (OSError, trio.BrokenResourceError, trio.ClosedResourceError, trio.TooSlowError):
                return  # Handshake failed
            if isinstance(ssl_stream, TrioKTLSStream):
                socket = ssl_object = ssl_stream.socket
                ktls_tx = ssl_stream.ktls_tx
            else:
                socket = ssl_stream.transport_stream.socket
                # Trio does not yet forward SSLObject.get_unverified_chain().
                ssl_object = ssl_stream._ssl_object
            alpn_protocol = ssl_object.selected_alpn_protocol()
            tls = get_tls_info(ssl_object, self.config.cert_pem)
            ssl = True
        else:
            alpn_protocol = "http/1.1"
            socket = self.stream.socket
            tls = None
            ssl = False

        try:
            client = parse_socket_addr(socket.family, socket.getpeername())
            server = parse_socket_addr(socket.family, socket.getsockname())

            async with TaskGroup() as task_group:
                self._task_group = task_group
                self.protocol = ProtocolWrapper(
                    self.app,
                    self.config,
                    self.context,
                    task_group,
                    ConnectionState(self.state),
                    ssl,
                    client,
                    server,
                    self.protocol_send,
                    alpn_protocol,
                    tls,
                    ktls_tx,
                )
                await self.protocol.initiate()
                await self.idle_task.restart(self._task_group, self._idle_timeout)
                await self._read_data()
                await self.idle_task.stop()
        except OSError:
            pass
        except BaseExceptionGroup as error:
            _, other_errors = error.split(trio.Cancelled)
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
                        try:
                            await self.stream.send_all(event.data)
                        except trio.Cancelled:
                            # A cancelled write may have sent only part of a frame.
                            await trio.aclose_forcefully(self.stream)
                            raise
                except (OSError, trio.BrokenResourceError, trio.ClosedResourceError):
                    await self.protocol.handle(Closed())
            case ZeroCopySend():
                try:
                    async with self.send_lock:
                        stream = self.stream
                        if isinstance(stream, TrioKTLSStream):
                            await stream.send_file(event, self.context)
                            return
                        await sendfile(
                            event,
                            self.context,
                            stream.send_all,
                            stream.socket.fileno if isinstance(stream, trio.SocketStream) else None,
                            stream.wait_send_all_might_not_block,
                        )
                except BaseException as error:
                    # h11 has already committed the length of this frame.
                    await trio.aclose_forcefully(self.stream)
                    await self.protocol.handle(Closed())
                    if isinstance(
                        error, (ConnectionError, trio.BrokenResourceError, trio.ClosedResourceError)
                    ):
                        raise ClientDisconnectedError() from error
                    raise
            case Updated():
                if event.idle:
                    await self.idle_task.restart(self._task_group, self._idle_timeout)
                else:
                    await self.idle_task.stop()

    async def _read_data(self) -> None:
        while True:
            try:
                with trio.fail_after(self.config.read_timeout or inf):
                    data = await self.stream.receive_some(MAX_RECV)
            except (
                OSError,
                trio.ClosedResourceError,
                trio.BrokenResourceError,
                trio.TooSlowError,
            ):
                await self.protocol.handle(Closed())
                break
            else:
                await self.protocol.handle(RawData(bytes(data)))
                if data == b"":
                    break

    async def _close(self) -> None:
        try:
            if not isinstance(self.stream, TrioKTLSStream):
                await self.stream.send_eof()
        except (
            trio.BrokenResourceError,
            AttributeError,
            trio.BusyResourceError,
            trio.ClosedResourceError,
        ):
            # They're already gone, nothing to do
            # Or it is a SSL stream
            pass
        await self.stream.aclose()
        await self.idle_task.stop()

    async def _idle_timeout(self) -> None:
        with trio.move_on_after(self.config.keep_alive_timeout):
            await self.context.terminated.wait()

        await self._initiate_server_close()

    async def _initiate_server_close(self) -> None:
        try:
            await self.protocol.handle(Closed(graceful=True))
        finally:
            with trio.CancelScope(shield=True):
                await self.stream.aclose()
