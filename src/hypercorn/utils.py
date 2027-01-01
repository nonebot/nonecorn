from __future__ import annotations

import asyncio
import inspect
import os
import socket
import ssl
import sys
from collections.abc import Awaitable, Callable, Iterable
from enum import Enum
from functools import lru_cache
from importlib import import_module
from multiprocessing.synchronize import Event as EventType
from pathlib import Path
from typing import Any, cast, Literal

try:
    from uvloop import Loop
except ImportError:
    Loop = None

from .app_wrappers import ASGIWrapper, WSGIWrapper
from .config import Config
from .typing import AppWrapper, ASGIFramework, Framework, WSGIFramework


class ShutdownError(Exception):
    pass


class NoAppError(Exception):
    pass


class ClientDisconnectedError(OSError):
    pass


class LifespanTimeoutError(Exception):
    def __init__(self, stage: str) -> None:
        super().__init__(
            f"Timeout whilst awaiting {stage}. Your application may not support the ASGI Lifespan "
            f"protocol correctly, alternatively the {stage}_timeout configuration is incorrect."
        )


class LifespanFailureError(Exception):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(f"Lifespan failure in {stage}. '{message}'")


class UnexpectedEventError(Exception):
    def __init__(self, state: str, event_type: str) -> None:
        super().__init__(f"Unexpected event type, {event_type} given the state {state}")


class UnexpectedMessageError(Exception):
    def __init__(self, state: Enum, message_type: str) -> None:
        super().__init__(f"Unexpected message type, {message_type} given the state {state}")


class UnsupportedMessageError(Exception):
    def __init__(self, message_type: str, http_version: str) -> None:
        super().__init__(
            f"Unsupported message type, {message_type} given the http_version {http_version}"
        )


class FrameTooLargeError(Exception):
    pass


def suppress_body(method: str, status_code: int) -> bool:
    return method == "HEAD" or 100 <= status_code < 200 or status_code in {204, 304}


def build_and_validate_headers(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    # Validates that the header name and value are bytes
    validated_headers: list[tuple[bytes, bytes]] = []
    for name, value in headers:
        if name[0] == b":"[0]:
            raise ValueError("Pseudo headers are not valid")
        validated_headers.append((bytes(name).strip(), bytes(value).strip()))
    return validated_headers


def filter_pseudo_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    filtered_headers: list[tuple[bytes, bytes]] = [(b"host", b"")]  # Placeholder
    authority = None
    host = b""
    for name, value in headers:
        if name == b":authority":  # h2 & h3 libraries validate this is present
            authority = value
        elif name == b"host":
            host = value
        elif name[0] != b":"[0]:
            filtered_headers.append((name, value))
    filtered_headers[0] = (b"host", authority if authority is not None else host)
    return filtered_headers


def load_application(
    path: str,
    wsgi_drop_underscore_headers: bool,
    wsgi_max_body_size: int,
    wsgi_refuse_underscore_headers: bool = False,
) -> AppWrapper:
    mode: Literal["asgi", "wsgi"] | None = None
    if ":" not in path:
        module_name, app_name = path, "app"
    elif path.count(":") == 2:
        mode, module_name, app_name = path.split(":", 2)  # type: ignore
        if mode not in {"asgi", "wsgi"}:
            raise ValueError("Invalid mode, must be 'asgi', or 'wsgi'")
    else:
        module_name, app_name = path.split(":", 1)

    module_path = Path(module_name).resolve()
    sys.path.insert(0, str(module_path.parent))
    if module_path.is_file():
        import_name = module_path.with_suffix("").name
    else:
        import_name = module_path.name
    try:
        module = import_module(import_name)
    except ModuleNotFoundError as error:
        if error.name == import_name:
            raise NoAppError(f"Cannot load application from '{path}', module not found.")
        else:
            raise
    try:
        app = eval(app_name, vars(module))
    except NameError:
        raise NoAppError(f"Cannot load application from '{path}', application not found.")
    else:
        return wrap_app(
            app,
            mode=mode,
            wsgi_drop_underscore_headers=wsgi_drop_underscore_headers,
            wsgi_refuse_underscore_headers=wsgi_refuse_underscore_headers,
            wsgi_max_body_size=wsgi_max_body_size,
        )


def wrap_app(
    app: Framework,
    *,
    mode: Literal["asgi", "wsgi"] | None,
    wsgi_drop_underscore_headers: bool,
    wsgi_refuse_underscore_headers: bool = False,
    wsgi_max_body_size: int,
) -> AppWrapper:
    if mode is None:
        mode = "asgi" if is_asgi(app) else "wsgi"
    if mode == "asgi":
        return ASGIWrapper(cast(ASGIFramework, app))
    else:
        return WSGIWrapper(
            cast(WSGIFramework, app),
            drop_underscore_headers=wsgi_drop_underscore_headers,
            refuse_underscore_headers=wsgi_refuse_underscore_headers,
            max_body_size=wsgi_max_body_size,
        )


def files_to_watch() -> dict[Path, float]:
    last_updates: dict[Path, float] = {}
    for module in list(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if filename is None:
            continue
        path = Path(filename)
        try:
            last_updates[Path(filename)] = path.stat().st_mtime
        except (FileNotFoundError, NotADirectoryError):
            pass
    return last_updates


def check_for_updates(files: dict[Path, float]) -> bool:
    for path, last_mtime in files.items():
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            return True
        else:
            if mtime > last_mtime:
                return True
            else:
                files[path] = mtime
    return False


async def raise_shutdown(shutdown_event: Callable[..., Awaitable]) -> None:
    await shutdown_event()
    raise ShutdownError()


async def check_multiprocess_shutdown_event(
    shutdown_event: EventType, sleep: Callable[[float], Awaitable[Any]]
) -> None:
    while True:
        if shutdown_event.is_set():
            return
        await sleep(0.1)


def write_pid_file(pid_path: str) -> None:
    with open(pid_path, "w") as file_:
        file_.write(f"{os.getpid()}")


def parse_socket_addr(family: int, address: tuple) -> tuple[str, int] | None:
    if family == socket.AF_INET:
        return address
    elif family == socket.AF_INET6:
        return (address[0], address[1])
    else:
        return None


def repr_socket_addr(family: int, address: tuple) -> str:
    if family == socket.AF_INET:
        return f"{address[0]}:{address[1]}"
    elif family == socket.AF_INET6:
        return f"[{address[0]}]:{address[1]}"
    elif hasattr(socket, "AF_UNIX") and family == socket.AF_UNIX:
        return f"unix:{address}"
    else:
        return f"{address}"


def valid_server_name(config: Config, headers: list[tuple[bytes, bytes]]) -> bool:
    if len(config.server_names) == 0:
        return True

    host = ""
    for name, value in headers:
        if name.lower() == b"host":
            host = value.decode("latin-1")
            break
    return host in config.server_names


RDNS_MAPPING: dict[str, str] = {
    "domainComponent": "DC",
    "commonName": "CN",
    "organizationalUnitName": "OU",
    "organizationName": "O",
    "streetAddress": "STREET",
    "localityName": "L",
    "stateOrProvinceName": "ST",
    "countryName": "C",
    "userId": "UID",
}

TLS_VERSION_MAP: dict[str, int] = {
    "TLSv1": 0x0301,
    "TLSv1.1": 0x0302,
    "TLSv1.2": 0x0303,
    "TLSv1.3": 0x0304,
}


@lru_cache(maxsize=4)
def _cipher_ids(context: ssl.SSLContext) -> dict[str, int]:
    # OpenSSL cipher names differ from the IANA names for TLS 1.2. The low
    # two bytes of the OpenSSL ID are the code sent on the wire.
    return {cipher["name"]: cipher["id"] & 0xFFFF for cipher in context.get_ciphers()}


def escape_dn_chars(s: str) -> str:
    """
    Escape all DN special characters found in s
    with a back-slash (see RFC 4514, section 2.4)
    Based upon the implementation here - https://github.com/python-ldap/python-ldap/blob/e885b621562a3c987934be3fba3873d21026bf5c/Lib/ldap/dn.py#L17
    """
    if s:
        s = s.replace("\\", "\\\\")
        s = s.replace(",", "\\,")
        s = s.replace("+", "\\+")
        s = s.replace('"', '\\"')
        s = s.replace("<", "\\<")
        s = s.replace(">", "\\>")
        s = s.replace(";", "\\;")
        s = s.replace("=", "\\=")
        s = s.replace("\000", "\\00")
        s = s.replace("\n", "\\0a")
        s = s.replace("\r", "\\0d")
        if s[-1] == " ":
            s = "".join((s[:-1], "\\ "))
        if s[0] == "#" or s[0] == " ":
            s = "".join(("\\", s))
    return s


def tls_extension(
    server_cert: str | None,
    tls_version: int | None,
    cipher_suite: int | None = None,
    client_cert_chain: tuple[str, ...] = (),
    client_cert_name: str | None = None,
) -> dict[str, Any]:
    # Retain the 0.2 metadata for existing applications. All values are
    # immutable so each scope only needs a shallow copy of this dictionary.
    return {
        "spec_version": "0.3",
        "client_cert_chain": client_cert_chain,
        "server_cert": server_cert,
        "client_cert_name": client_cert_name,
        "client_cert_error": None,
        "tls_version": tls_version,
        "cipher_suite": cipher_suite,
    }


def get_tls_info(
    ssl_object: ssl.SSLObject | ssl.SSLSocket, server_cert: str | None = None
) -> dict[str, Any]:
    # ASGI asks for the chain sent by the peer. The verified chain may also
    # include certificates from the server's trust store.
    chain = ssl_object.get_unverified_chain()
    if not chain:
        leaf = ssl_object.getpeercert(binary_form=True)
        chain = [leaf] if leaf else []

    name = None
    if chain:
        peer = ssl_object.getpeercert()
        if peer and "subject" in peer:
            # RFC 4514 lists RDNs in reverse order, with '+' inside one RDN.
            name = ",".join(
                "+".join(
                    f"{RDNS_MAPPING.get(key, key)}={escape_dn_chars(value)}" for key, value in rdn
                )
                for rdn in reversed(peer["subject"])
            )

    cipher = ssl_object.cipher()
    version = ssl_object.version()
    return tls_extension(
        server_cert,
        TLS_VERSION_MAP.get(version) if version else None,
        _cipher_ids(ssl_object.context).get(cipher[0]) if cipher else None,
        tuple(ssl.DER_cert_to_PEM_cert(cert) for cert in chain),
        name,
    )


def is_ssl(transport: asyncio.BaseTransport) -> bool:
    return (
        transport.get_extra_info("ssl_object") is not None
        or transport.get_extra_info("sslcontext") is not None
    )


def check_uvloop(loop: asyncio.AbstractEventLoop) -> bool:
    return isinstance(loop, Loop) if Loop else False


def can_sendfile(loop: asyncio.AbstractEventLoop, https: bool = False) -> bool:
    return not https and (
        (hasattr(asyncio, "ProactorEventLoop") and isinstance(loop, asyncio.ProactorEventLoop))
        or (
            hasattr(os, "sendfile")
            and (isinstance(loop, asyncio.SelectorEventLoop) or check_uvloop(loop))
        )
    )


def is_asgi(app: Any) -> bool:
    if inspect.iscoroutinefunction(app):
        return True
    elif hasattr(app, "__call__"):
        return inspect.iscoroutinefunction(app.__call__)
    return False


def split_list_header(header: bytes, *, preserve_quotes: bool = False) -> list[bytes]:
    parts = []
    current = bytearray()
    in_quotes = False

    chars = iter(header)
    for char in chars:
        if char == ord('"'):
            in_quotes = not in_quotes
            if preserve_quotes:
                current.append(char)
        elif preserve_quotes and in_quotes and char == ord("\\"):
            # A quoted-pair cannot end the quoted string (RFC 9110, section 5.6.4).
            escaped = next(chars, None)
            if escaped is None:
                return []
            current.extend((char, escaped))
        elif char == ord(",") and not in_quotes:
            parts.append(current)
            current = bytearray()
        else:
            current.append(char)

    if in_quotes:
        return []

    parts.append(current)
    return [bytes(part).strip(b" \t") for part in parts]
