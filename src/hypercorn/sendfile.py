from __future__ import annotations

import errno
import os
from collections.abc import Awaitable, Callable
from functools import partial

from .events import ZeroCopySend
from .typing import WorkerContext


async def sendfile(
    event: ZeroCopySend,
    context: WorkerContext,
    send_all: Callable[[bytes], Awaitable[None]],
    fileno: Callable[[], int] | None = None,
    wait_writable: Callable[[], Awaitable[None]] | None = None,
) -> None:
    file = event.file
    offset = file.tell() if event.offset is None else event.offset
    count = os.fstat(file.fileno()).st_size - offset if event.count is None else event.count

    # Only a plain socket can bypass the transport. Fetch its fd again after
    # each await, as the connection may have closed in the meantime.
    if fileno is not None and wait_writable is not None and hasattr(os, "sendfile"):
        while count > 0:
            out_fd = fileno()
            if out_fd < 0:
                raise ConnectionError("Connection closed during sendfile")
            try:
                sent = os.sendfile(out_fd, file.fileno(), offset, min(count, 1024 * 1024))
            except BlockingIOError:
                await wait_writable()
                continue
            except InterruptedError:
                await context.sleep(0)
                continue
            except OSError as error:
                if error.errno in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EXDEV}:
                    break
                raise
            if not sent:
                raise OSError("Unexpected EOF during sendfile")
            offset += sent
            count -= sent
            if count > 0:
                await context.sleep(0)

    # Unsupported filesystem or transport. Resume at the first unsent byte.
    if count > 0:
        await context.run_sync(partial(file.seek, offset))
        while count > 0:
            chunk = await context.run_sync(partial(file.read, min(count, 65536)))
            if not chunk:
                raise OSError("Unexpected EOF during sendfile")
            await send_all(chunk)
            count -= len(chunk)
