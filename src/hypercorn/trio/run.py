from __future__ import annotations

import signal
from collections.abc import Awaitable, Callable
from functools import partial
from multiprocessing.synchronize import Event as EventType
from random import randint
from socket import AF_INET, AF_INET6

import trio

from .ktls import KTLSListener
from .lifespan import Lifespan
from .statsd import StatsdLogger
from .tcp_server import TCPServer
from .udp_server import UDPServer
from .worker_context import WorkerContext
from ..config import Config, Sockets
from ..ktls import enable_ktls
from ..typing import AppWrapper, LifespanState
from ..utils import (
    check_multiprocess_shutdown_event,
    load_application,
    raise_shutdown,
    repr_socket_addr,
    ShutdownError,
)


async def worker_serve(
    app: AppWrapper,
    config: Config,
    *,
    sockets: Sockets | None = None,
    shutdown_trigger: Callable[..., Awaitable[None]] | None = None,
    task_status: trio.TaskStatus[list[str]] = trio.TASK_STATUS_IGNORED,
) -> None:
    config.validate_bindings(sockets)
    config.set_statsd_logger_class(StatsdLogger)

    lifespan_state: LifespanState = {}
    lifespan = Lifespan(app, config, lifespan_state)
    max_requests = None
    if config.max_requests is not None:
        max_requests = config.max_requests + randint(0, config.max_requests_jitter)
    context = WorkerContext(max_requests)

    async with trio.open_nursery() as lifespan_nursery:
        await lifespan_nursery.start(lifespan.handle_lifespan)
        await lifespan.wait_for_startup()
        if lifespan.startup_failed:
            # Let the nursery propagate the failure before opening listeners.
            return

        async with trio.open_nursery() as server_nursery:
            listeners = await _create_listeners(
                app=app,
                config=config,
                context=context,
                lifespan_state=lifespan_state,
                nursery=server_nursery,
                sockets=sockets,
                task_status=task_status,
            )
            try:
                async with trio.open_nursery(strict_exception_groups=True) as nursery:
                    if shutdown_trigger is not None:
                        nursery.start_soon(raise_shutdown, shutdown_trigger)
                    nursery.start_soon(raise_shutdown, context.terminate.wait)

                    nursery.start_soon(
                        partial(
                            trio.serve_listeners,
                            partial(
                                TCPServer,
                                app,
                                config,
                                context,
                                lifespan_state,
                            ),
                            listeners,
                            handler_nursery=server_nursery,
                        ),
                    )

                    await trio.sleep_forever()
            except BaseExceptionGroup as error:
                _, other_errors = error.split((ShutdownError, KeyboardInterrupt))
                if other_errors is not None:
                    raise other_errors
            finally:
                await context.terminated.set()
                server_nursery.cancel_scope.deadline = trio.current_time() + config.graceful_timeout

        # Keep the application alive until existing connections have drained.
        await lifespan.wait_for_shutdown()
        lifespan_nursery.cancel_scope.cancel()


async def _create_listeners(
    *,
    app: AppWrapper,
    config: Config,
    context: WorkerContext,
    lifespan_state: LifespanState,
    nursery: trio.Nursery,
    sockets: Sockets | None,
    task_status: trio.TaskStatus[list[str]] = trio.TASK_STATUS_IGNORED,
) -> list[trio.SSLListener[trio.SocketStream] | trio.SocketListener | KTLSListener]:
    if sockets is None:
        sockets = config.create_sockets()
        for sock in sockets.secure_sockets:
            sock.listen(config.backlog)
        for sock in sockets.insecure_sockets:
            sock.listen(config.backlog)

    ssl_context = config.create_ssl_context()
    use_ktls = config.use_ktls and ssl_context is not None and enable_ktls(ssl_context)

    listeners: list[trio.SSLListener[trio.SocketStream] | trio.SocketListener | KTLSListener] = []
    binds = []
    for sock in sockets.secure_sockets:
        assert ssl_context is not None
        listener = trio.SocketListener(trio.socket.from_stdlib_socket(sock))
        if use_ktls and sock.family in (AF_INET, AF_INET6):
            listeners.append(KTLSListener(listener, ssl_context))
        else:
            listeners.append(trio.SSLListener(listener, ssl_context, https_compatible=True))
        bind = repr_socket_addr(sock.family, sock.getsockname())
        binds.append(f"https://{bind}")
        await config.log.info(f"Running on https://{bind} (CTRL + C to quit)")

    for sock in sockets.insecure_sockets:
        listeners.append(trio.SocketListener(trio.socket.from_stdlib_socket(sock)))
        bind = repr_socket_addr(sock.family, sock.getsockname())
        binds.append(f"http://{bind}")
        await config.log.info(f"Running on http://{bind} (CTRL + C to quit)")

    for sock in sockets.quic_sockets:
        await nursery.start(UDPServer(app, config, context, lifespan_state, sock).run)
        bind = repr_socket_addr(sock.family, sock.getsockname())
        await config.log.info(f"Running on https://{bind} (QUIC) (CTRL + C to quit)")

    task_status.started(binds)
    return listeners


async def _wait_for_sigterm() -> None:
    # With --workers 0 there is no parent to relay SIGTERM via shutdown_event.
    with trio.open_signal_receiver(signal.SIGTERM) as signals:
        await anext(signals)


def trio_worker(
    config: Config, sockets: Sockets | None = None, shutdown_event: EventType | None = None
) -> None:
    if sockets is not None:
        for sock in sockets.secure_sockets:
            sock.listen(config.backlog)
        for sock in sockets.insecure_sockets:
            sock.listen(config.backlog)
    app = load_application(
        config.application_path,
        config.wsgi_drop_underscore_headers,
        config.wsgi_max_body_size,
        config.wsgi_refuse_underscore_headers,
    )

    shutdown_trigger: Callable[..., Awaitable[None]] = _wait_for_sigterm
    if shutdown_event is not None:
        shutdown_trigger = partial(check_multiprocess_shutdown_event, shutdown_event, trio.sleep)

    trio.run(partial(worker_serve, app, config, sockets=sockets, shutdown_trigger=shutdown_trigger))
