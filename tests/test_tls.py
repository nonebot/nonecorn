from __future__ import annotations

import ssl
from unittest.mock import AsyncMock, Mock

import pytest

from hypercorn.asyncio.worker_context import WorkerContext
from hypercorn.config import Config
from hypercorn.protocol.events import Request
from hypercorn.protocol.http_stream import HTTPStream
from hypercorn.protocol.ws_stream import WSStream
from hypercorn.typing import ConnectionState
from hypercorn.utils import get_tls_info, tls_extension


@pytest.mark.parametrize(
    "version, cipher, code",
    [
        ("TLSv1.2", "ECDHE-RSA-AES256-GCM-SHA384", 0xC030),
        ("TLSv1.3", "TLS_AES_256_GCM_SHA384", 0x1302),
        ("TLSv1.3", "UNKNOWN", None),
    ],
)
def test_tls_without_client_certificate(version: str, cipher: str, code: int | None) -> None:
    conn = Mock(spec=ssl.SSLObject, context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
    conn.version.return_value = version
    conn.cipher.return_value = (cipher, version, 256)
    conn.get_unverified_chain.return_value = []
    conn.getpeercert.return_value = None
    assert get_tls_info(conn, "server") == {
        "spec_version": "0.3",
        "client_cert_chain": (),
        "client_cert_name": None,
        "client_cert_error": None,
        "server_cert": "server",
        "tls_version": 0x0303 if version == "TLSv1.2" else 0x0304,
        "cipher_suite": code,
    }


@pytest.mark.parametrize("chain", [[b"leaf", b"intermediate"], []])
def test_tls_peer_chain(chain: list[bytes]) -> None:
    conn = Mock(spec=ssl.SSLObject)
    conn.version.return_value = "TLSv1.3"
    conn.cipher.return_value = None
    conn.get_unverified_chain.return_value = chain
    subject = (
        (("organizationName", "Test, Inc"),),
        (("commonName", "#A+B "), ("userId", "a\0b")),
    )
    conn.getpeercert.side_effect = lambda binary_form=False: (
        b"leaf" if binary_form else {"subject": subject}
    )
    tls = get_tls_info(conn)
    conn.get_verified_chain.assert_not_called()
    assert tls["client_cert_chain"] == tuple(
        ssl.DER_cert_to_PEM_cert(cert) for cert in chain or [b"leaf"]
    )
    assert tls["client_cert_name"] == r"CN=\#A\+B\ +UID=a\00b,O=Test\, Inc"


@pytest.mark.asyncio
@pytest.mark.parametrize("secure", [True, False])
async def test_tls_scope_isolation(secure: bool) -> None:
    tls = tls_extension("server", 0x0304, 0x1302, ("leaf", "intermediate"))
    for stream_type in (HTTPStream, WSStream):
        stream = stream_type(
            AsyncMock(),
            Config(),
            WorkerContext(None),
            AsyncMock(),
            secure,
            None,
            None,
            AsyncMock(),
            1,
            tls,
        )
        headers = [(b"sec-websocket-version", b"13")] if stream_type is WSStream else []
        method = "CONNECT" if stream_type is WSStream else "GET"
        await stream.handle(Request(1, headers, "2", method, b"/", ConnectionState({})))
        extensions = stream.scope["extensions"]
        if secure:
            assert extensions["tls"] == tls
            extensions["tls"].clear()
            assert tls["client_cert_chain"] == ("leaf", "intermediate")
        else:
            assert "tls" not in extensions
