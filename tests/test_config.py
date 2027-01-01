from __future__ import annotations

import os
import socket
import ssl
import sys
from pathlib import Path
from unittest.mock import Mock, NonCallableMock

import pytest
from _pytest.monkeypatch import MonkeyPatch

import hypercorn.config
from hypercorn.config import Config

if sys.platform == "win32":
    ADDRESS_OPTION = socket.SO_EXCLUSIVEADDRUSE
else:
    ADDRESS_OPTION = socket.SO_REUSEADDR

access_log_format = "bob"
h11_max_incomplete_size = 4


def _check_standard_config(config: Config) -> None:
    assert config.access_log_format == access_log_format
    assert config.h11_max_incomplete_size == h11_max_incomplete_size
    assert config.bind == ["127.0.0.1:5555"]


@pytest.mark.parametrize(
    "name,minimum,maximum",
    [
        ("h2_initial_window_size", 0, 2**31 - 1),
        ("h2_max_inbound_frame_size", 2**14, 2**24 - 1),
        ("h2_max_concurrent_streams", 0, 2**32 - 1),
        ("h2_max_header_list_size", 0, 2**32 - 1),
    ],
)
def test_h2_setting_limits(name: str, minimum: int, maximum: int) -> None:
    config = Config.from_mapping({name: minimum})
    assert getattr(config, name) == minimum
    setattr(config, name, maximum)
    assert getattr(config, name) == maximum
    for invalid in (minimum - 1, maximum + 1, False, 16384.5, "16384"):
        with pytest.raises(ValueError, match=name):
            Config.from_mapping({name: invalid})
        with pytest.raises(ValueError, match=name):
            setattr(config, name, invalid)
        assert getattr(config, name) == maximum


def test_websocket_close_timeout() -> None:
    config = Config()
    assert config.websocket_close_timeout == 5.0
    assert "websocket_close_timeout" not in vars(config)
    assert Config.from_mapping(websocket_close_timeout=0).websocket_close_timeout == 0
    for value in (-1, float("nan"), float("inf"), True, None, "invalid"):
        with pytest.raises(ValueError, match="websocket_close_timeout"):
            Config.from_mapping(websocket_close_timeout=value)


def test_websocket_close_timeout_class_defaults() -> None:
    class CustomConfig(Config):
        websocket_close_timeout: float = 2

    config = CustomConfig()
    assert "websocket_close_timeout" not in vars(config)
    assert config.websocket_close_timeout == 2
    config.websocket_close_timeout = 1.5
    assert config.websocket_close_timeout == 1.5
    assert CustomConfig().websocket_close_timeout == 2

    StringConfig = type("StringConfig", (Config,), {"websocket_close_timeout": "0.5"})
    assert StringConfig().websocket_close_timeout == 0.5

    class InvalidConfig(Config):
        websocket_close_timeout = -1.0

    with pytest.raises(ValueError, match="websocket_close_timeout"):
        InvalidConfig()


def test_invalid_h2_config_sources(tmp_path: Path) -> None:
    class InvalidConfig(Config):
        h2_max_inbound_frame_size = 8192

    with pytest.raises(ValueError, match="h2_max_inbound_frame_size"):
        InvalidConfig()
    path = tmp_path / "invalid.toml"
    path.write_text("h2_initial_window_size = 2147483648")
    with pytest.raises(ValueError, match="h2_initial_window_size"):
        Config.from_toml(path)


def test_config_from_pyfile() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config.py")
    config = Config.from_pyfile(path)
    _check_standard_config(config)


@pytest.mark.parametrize(
    "name",
    ["bind", "insecure_bind", "quic_bind", "alpn_protocols", "alt_svc_headers", "server_names"],
)
def test_config_list_defaults_are_independent(name: str) -> None:
    first = Config()
    second = Config()
    original = getattr(second, name).copy()
    getattr(first, name).append("example.com")
    assert getattr(second, name) == original
    assert getattr(Config(), name) == original


def test_config_from_object() -> None:
    sys.path.append(os.path.join(os.path.dirname(__file__)))

    config = Config.from_object("assets.config")
    _check_standard_config(config)


def test_config_from_object_accepts_config_instance() -> None:
    """A Config instance must round-trip through from_object.

    Regression test for https://github.com/pgjones/hypercorn/issues/244.
    The Config class exposes write-only properties (e.g. the deprecated
    ``cert_reqs``); ``from_object`` iterates ``dir(instance)`` and must not
    blow up on properties that have no getter.
    """
    source = Config()
    source.bind = ["0.0.0.0:8080"]
    source.access_log_format = access_log_format
    source.h11_max_incomplete_size = h11_max_incomplete_size

    config = Config.from_object(source)
    assert config.bind == ["0.0.0.0:8080"]
    assert config.access_log_format == access_log_format
    assert config.h11_max_incomplete_size == h11_max_incomplete_size


def test_ssl_config_from_pyfile() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config_ssl.py")
    config = Config.from_pyfile(path)
    _check_standard_config(config)
    assert config.ssl_enabled


def test_config_from_toml() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config.toml")
    config = Config.from_toml(path)
    _check_standard_config(config)


def test_create_ssl_context() -> None:
    path = os.path.join(os.path.dirname(__file__), "assets/config_ssl.py")
    config = Config.from_pyfile(path)
    assert config.cert_pem is None
    context = config.create_ssl_context()
    assert config.cert_pem == Path(config.certfile).read_text(encoding="ascii")

    # NOTE: In earlier versions of python context.options is equal to <Options.OP_NO_COMPRESSION: 0>
    #       hence the ANDing context.options with the specified ssl options results in
    #       "<Options.OP_NO_COMPRESSION: 0>", which as a Boolean value, is False.
    #
    #       To overcome this, instead of checking that the result in True, we will check that it is
    #        equal to "context.options".
    assert (
        context.options
        & (
            ssl.OP_NO_SSLv2
            | ssl.OP_NO_SSLv3
            | ssl.OP_NO_TLSv1
            | ssl.OP_NO_TLSv1_1
            | ssl.OP_NO_COMPRESSION
        )
        == context.options
    )


def test_ssl_context_uses_final_certfile() -> None:
    config = Config.from_mapping(certfile="overridden.pem")
    config.certfile = "tests/assets/cert.pem"
    config.keyfile = "tests/assets/key.pem"
    config.create_ssl_context()
    assert config.cert_pem == Path(config.certfile).read_text(encoding="ascii")


@pytest.mark.parametrize("mode", [ssl.CERT_OPTIONAL, ssl.CERT_REQUIRED])
def test_quic_rejects_client_auth_before_binding(
    mode: ssl.VerifyMode, monkeypatch: MonkeyPatch
) -> None:
    config = Config.from_mapping(
        certfile="tests/assets/cert.pem",
        keyfile="tests/assets/key.pem",
        ca_certs="tests/assets/cert.pem",
        verify_mode=mode,
        quic_bind="127.0.0.1:4433",
    )
    bind = Mock(return_value=[])
    monkeypatch.setattr(config, "_create_sockets", bind)
    with pytest.raises(ValueError, match=rf"HTTP/3 .*verify_mode={mode.name}"):
        config.create_sockets()
    bind.assert_not_called()

    config.quic_bind = []
    config.create_sockets()
    assert config.create_ssl_context().verify_mode == mode


@pytest.mark.parametrize("mode", [None, ssl.CERT_NONE])
def test_quic_allows_server_only_tls(mode: ssl.VerifyMode | None) -> None:
    config = Config.from_mapping(
        bind=[],
        certfile="tests/assets/cert.pem",
        keyfile="tests/assets/key.pem",
        ca_certs="tests/assets/cert.pem",
        verify_mode=mode,
        quic_bind="127.0.0.1:0",
    )
    sockets = config.create_sockets()
    with sockets.quic_sockets[0] as sock:
        assert sock.type == socket.SOCK_DGRAM


def test_ssl_context_excludes_private_key(tmp_path: Path) -> None:
    config = Config()
    assert config.cert_pem is None
    cert = Path("tests/assets/cert.pem").read_text(encoding="ascii")
    key = Path("tests/assets/key.pem").read_text(encoding="ascii")
    combined = tmp_path / "combined.pem"
    combined.write_text(cert + cert + key, encoding="ascii")
    config.certfile = config.keyfile = str(combined)
    config.create_ssl_context()
    assert config.cert_pem == cert


@pytest.mark.parametrize(
    "bind, expected_family, expected_binding",
    [
        ("127.0.0.1:5000", socket.AF_INET, ("127.0.0.1", 5000)),
        ("127.0.0.1", socket.AF_INET, ("127.0.0.1", 8000)),
        ("[::]:5000", socket.AF_INET6, ("::", 5000)),
        ("[::]", socket.AF_INET6, ("::", 8000)),
    ],
)
def test_create_sockets_ip(
    bind: str,
    expected_family: socket.AddressFamily,
    expected_binding: tuple[str, int],
    monkeypatch: MonkeyPatch,
) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    config = Config()
    config.bind = [bind]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_socket.assert_called_with(expected_family, socket.SOCK_STREAM)
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, ADDRESS_OPTION, 1)  # type: ignore
    sock.bind.assert_called_with(expected_binding)  # type: ignore
    sock.setblocking.assert_called_with(False)  # type: ignore
    sock.set_inheritable.assert_called_with(True)  # type: ignore


def test_create_sockets_unix(monkeypatch: MonkeyPatch) -> None:
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix sockets unavailable")
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    monkeypatch.setattr(os, "chown", Mock(), raising=False)
    config = Config()
    config.bind = ["unix:/tmp/hypercorn.sock"]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_socket.assert_called_with(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, ADDRESS_OPTION, 1)  # type: ignore
    sock.bind.assert_called_with("/tmp/hypercorn.sock")  # type: ignore
    sock.setblocking.assert_called_with(False)  # type: ignore
    sock.set_inheritable.assert_called_with(True)  # type: ignore


def test_create_sockets_fd(monkeypatch: MonkeyPatch) -> None:
    mock_sock_class = Mock(
        return_value=NonCallableMock(
            **{"getsockopt.return_value": socket.SOCK_STREAM}  # type: ignore
        )
    )
    monkeypatch.setattr(socket, "socket", mock_sock_class)
    config = Config()
    config.bind = ["fd://2"]
    sockets = config.create_sockets()
    sock = sockets.insecure_sockets[0]
    mock_sock_class.assert_called_with(fileno=2)
    sock.getsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_TYPE)  # type: ignore
    sock.setsockopt.assert_called_with(socket.SOL_SOCKET, ADDRESS_OPTION, 1)  # type: ignore
    sock.setblocking.assert_called_with(False)  # type: ignore
    sock.set_inheritable.assert_called_with(True)  # type: ignore


def test_create_sockets_multiple(monkeypatch: MonkeyPatch) -> None:
    mock_socket = Mock()
    monkeypatch.setattr(socket, "socket", mock_socket)
    config = Config()
    second_bind = "unix:/tmp/hypercorn.sock" if hasattr(socket, "AF_UNIX") else "[::]"
    config.bind = ["127.0.0.1", second_bind]
    sockets = config.create_sockets()
    assert len(sockets.insecure_sockets) == 2


def test_response_headers(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(hypercorn.config, "time", lambda: 1_512_229_395)
    config = Config()
    assert config.response_headers("test") == [
        (b"date", b"Sat, 02 Dec 2017 15:43:15 GMT"),
        (b"server", b"hypercorn-test"),
    ]
    config.include_server_header = False
    assert config.response_headers("test") == [(b"date", b"Sat, 02 Dec 2017 15:43:15 GMT")]
