from __future__ import annotations

import ssl
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, TYPE_CHECKING
from unittest.mock import AsyncMock, call, Mock

import pytest

from hypercorn.typing import HTTPScope
from hypercorn.utils import wrap_app

if TYPE_CHECKING:
    import gunicorn.config as gunicorn
elif sys.platform == "win32":
    pytest.skip("Gunicorn requires POSIX", allow_module_level=True)
else:
    gunicorn = pytest.importorskip("gunicorn.config")

if TYPE_CHECKING or sys.platform != "win32":
    from gunicorn.app.wsgiapp import WSGIApplication

    from hypercorn.workers import _register_settings, _worker_config

ASSETS = Path(__file__).parent / "assets"


def test_registration() -> None:
    before = list(gunicorn.KNOWN_SETTINGS)
    _register_settings()
    assert gunicorn.KNOWN_SETTINGS == before
    for name in ("http_protocols", "http2_cleartext"):
        assert sum(setting.name == name for setting in before) <= 1
    cfg = gunicorn.Config()
    args = cfg.parser().parse_args(
        ["--read_timeout", "5", "--no-include-server-header", "--server-names", "example.org"]
    )
    assert args.read_timeout == "5"
    assert args.include_server_header is False
    assert args.server_names == ["example.org"]


@pytest.mark.parametrize(
    "name,value",
    [("h2_max_inbound_frame_size", 8192), ("h2_initial_window_size", 2**31)],
)
def test_invalid_h2_options(name: str, value: int) -> None:
    cfg = gunicorn.Config()
    with pytest.raises(ValueError, match=name):
        cfg.set(name, str(value))
    with pytest.raises(ValueError, match=name):
        _worker_config(cfg, {name: value})
    cfg.set("h2_initial_window_size", "0")
    assert _worker_config(cfg, {}).h2_initial_window_size == 0


def test_worker_settings() -> None:
    cfg = gunicorn.Config()
    cfg.set("backlog", 0)
    cfg.set("keepalive", 0)
    cfg.set("handle_ws_ping", False)
    cfg.set("websocket_enable_per_message_deflate", False)
    cfg.set("wsgi_drop_underscore_headers", False)
    cfg.set("websocket_ping_interval", "2.5")
    cfg.set("websocket_close_timeout", "0.25")
    cfg.set("websocket_max_message_size", 0)
    cfg.set("read_timeout", 1)
    cfg.set("use_ktls", True)
    cfg.set("verify_flags", None)
    cfg.set("logconfig_json", "log.json")
    config = _worker_config(cfg, {"read_timeout": 7})
    assert config.read_timeout == 7
    assert config.use_ktls
    assert config.backlog == config.keep_alive_timeout == 0
    assert config.max_requests is None
    assert config.verify_flags is None
    assert config.logconfig == "json:log.json"
    assert config.websocket_ping_interval == 2.5
    assert config.websocket_close_timeout == 0.25
    assert config.websocket_max_message_size == sys.maxsize
    assert not config.handle_ws_ping
    assert not config.websocket_enable_per_message_deflate
    assert not config.wsgi_drop_underscore_headers
    cfg.set("logconfig_dict", {"version": 1})
    config = _worker_config(cfg, {})
    assert config.logconfig is None
    assert config.logconfig_dict == {"version": 1}


@pytest.mark.parametrize("as_overrides", [False, True])
def test_worker_config_isolation(as_overrides: bool) -> None:
    cfg = gunicorn.Config()
    settings: dict[str, Any] = {
        "server_names": ["example.org"],
        "alpn_protocols": ["h2"],
        "alt_svc_headers": ['h3=":443"'],
        "logconfig_dict": {"version": 1, "root": {"handlers": ["console"]}, "stream": sys.stderr},
    }
    if not as_overrides:
        for name, value in settings.items():
            cfg.set(name, value)
    overrides = settings if as_overrides else {}
    first = _worker_config(cfg, overrides)
    second = _worker_config(cfg, overrides)
    for name in ("server_names", "alpn_protocols", "alt_svc_headers"):
        getattr(first, name).clear()
        assert getattr(second, name) == settings[name]
        assert getattr(second, name)
        if not as_overrides:
            assert getattr(cfg, name) == settings[name]
    assert first.logconfig_dict is not None and second.logconfig_dict is not None
    assert first.logconfig_dict["stream"] is sys.stderr
    first.logconfig_dict["root"]["handlers"].clear()
    assert second.logconfig_dict["root"]["handlers"] == ["console"]
    assert settings["logconfig_dict"]["root"]["handlers"] == ["console"]


def test_tls_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = gunicorn.Config()
    combined = tmp_path / "combined.pem"
    combined.write_bytes(
        (ASSETS / "cert.pem").read_bytes() + b"\n" + (ASSETS / "key.pem").read_bytes()
    )
    cfg.set("certfile", str(combined))
    cfg.set("cert_reqs", 2)
    cfg.set("ca_certs", str(ASSETS / "cert.pem"))
    cfg.set("config", "python:worker_test_config")
    module = ModuleType("worker_test_config")
    vars(module)["keyfile_password"] = "test-password"
    monkeypatch.setitem(sys.modules, module.__name__, module)
    config = _worker_config(cfg, {})
    assert config.keyfile_password == "test-password"
    assert "test-password" not in str(cfg)
    assert config.ssl_enabled
    assert config.create_ssl_context().verify_mode == ssl.CERT_REQUIRED
    assert config.cert_pem and "PRIVATE KEY" not in config.cert_pem
    cfg.set("verify_mode", 0)
    cfg.set("verify_flags", ssl.VERIFY_X509_TRUSTED_FIRST)
    context = _worker_config(cfg, {}).create_ssl_context()
    assert context.verify_mode == ssl.CERT_NONE
    assert context.verify_flags == ssl.VERIFY_X509_TRUSTED_FIRST


def test_tls_hook() -> None:
    cfg = gunicorn.Config()
    if "ssl_context" not in cfg.settings:
        pytest.skip("Gunicorn lacks the ssl_context hook")

    def hook(conf: gunicorn.Config, factory: Callable[[], ssl.SSLContext]) -> ssl.SSLContext:
        assert conf is cfg
        context = factory()
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        return context

    cfg.set("ssl_context", hook)
    cfg.set("certfile", str(ASSETS / "cert.pem"))
    cfg.set("keyfile", str(ASSETS / "key.pem"))
    assert _worker_config(cfg, {}).create_ssl_context().minimum_version == ssl.TLSVersion.TLSv1_3


def test_protocol_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GUNICORN_CMD_ARGS", raising=False)
    cfg = gunicorn.Config()
    config = _worker_config(cfg, {})
    assert config.alpn_protocols == ["h2", "http/1.1"]
    assert config.http2_cleartext == "both"
    if "http_protocols" not in cfg.settings:
        pytest.skip("Gunicorn lacks HTTP/2")
    monkeypatch.setattr(sys, "argv", ["gunicorn", "--http-protocols=h1"])
    config = _worker_config(cfg, {})
    assert config.alpn_protocols == ["http/1.1"]
    assert config.http2_cleartext == "off"
    cfg.set("http_protocols", "h1,h2")
    cfg.set("http2_max_frame_size", 32768)
    cfg.set("http2_max_header_list_size", 0)
    cfg.set("http2_initial_window_size", 99999)
    cfg.set("http2_max_concurrent_streams", 42)
    config = _worker_config(cfg, {})
    assert config.alpn_protocols == ["http/1.1", "h2"]
    assert config.h2_max_inbound_frame_size == 32768
    assert config.h2_initial_window_size == 99999
    assert config.h2_max_concurrent_streams == 42
    assert config.h2_max_header_list_size == 2**32 - 1
    cfg.set("h2_max_concurrent_streams", 3)
    cfg.set("alpn_protocols", ["h2"])
    assert _worker_config(cfg, {}).h2_max_concurrent_streams == 3
    assert _worker_config(cfg, {}).alpn_protocols == ["h2"]


@pytest.mark.parametrize(
    "name,value,alpn",
    [
        ("http_protocols", "h1", ["http/1.1"]),
        ("http2_cleartext", "off", ["h2", "http/1.1"]),
        ("http2_cleartext", False, ["h2", "http/1.1"]),
    ],
)
def test_programmatic_protocol_defaults(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str | bool, alpn: list[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["app.py"])
    monkeypatch.delenv("GUNICORN_CMD_ARGS", raising=False)
    cfg = gunicorn.Config()
    if name not in cfg.settings:
        pytest.skip(f"Gunicorn lacks {name}")
    cfg.set(name, value)
    config = _worker_config(cfg, {})
    assert config.alpn_protocols == alpn
    assert config.http2_cleartext == "off"
    other = _worker_config(gunicorn.Config(), {})
    assert other.alpn_protocols == ["h2", "http/1.1"]
    assert other.http2_cleartext == "both"


@pytest.mark.parametrize("env", [False, True])
@pytest.mark.parametrize(
    "name,args",
    [
        ("http_protocols", ["--http-prot", "h1"]),
        ("http2_cleartext", ["--http2-clear=off"]),
    ],
)
def test_abbreviated_protocol_options(
    monkeypatch: pytest.MonkeyPatch, name: str, args: list[str], env: bool
) -> None:
    if name not in gunicorn.Config().settings:
        pytest.skip(f"Gunicorn lacks {name}")
    monkeypatch.setattr(sys, "argv", ["gunicorn", "app:app", *([] if env else args)])
    monkeypatch.setenv("GUNICORN_CMD_ARGS", " ".join(args) if env else "")
    cfg = gunicorn.Config()
    # Simulate an ordinary -k invocation where Gunicorn built its settings
    # before importing the worker, so only the original arguments are available.
    native = getattr(gunicorn, "HTTPProtocols" if name == "http_protocols" else "HTTP2Cleartext")
    cfg.settings[name] = native()
    parsed = cfg.parser().parse_args(cfg.get_cmd_args_from_env() if env else sys.argv[1:])
    assert getattr(parsed, name) is not None
    cfg.set(name, getattr(parsed, name))
    config = _worker_config(cfg, {})
    assert config.http2_cleartext == "off"
    if name == "http_protocols":
        assert config.alpn_protocols == ["http/1.1"]
    else:
        assert config.alpn_protocols == ["h2", "http/1.1"]


def test_config_before_chdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "server.py").write_text(
        "chdir = 'app'\ninclude_server_header = False\nread_timeout = 12\n"
    )
    (tmp_path / "app" / "server.py").write_text("raise AssertionError('wrong config')\n")
    monkeypatch.setattr(gunicorn.Chdir, "default", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["gunicorn", "-c", "server.py", "app:app"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.delenv("GUNICORN_CMD_ARGS", raising=False)
    monkeypatch.setitem(sys.modules, "__config__", ModuleType("__config__"))
    # A normal -k invocation imports the worker after loading the configuration.
    monkeypatch.setattr(
        gunicorn, "KNOWN_SETTINGS", [s for s in gunicorn.KNOWN_SETTINGS if s.section != "Nonecorn"]
    )
    cfg = WSGIApplication().cfg
    assert Path.cwd() == tmp_path / "app"
    assert "read_timeout" not in cfg.settings
    config = _worker_config(cfg, {})
    assert config.include_server_header is False
    assert config.read_timeout == 12


def test_cleartext_peers() -> None:
    cfg = gunicorn.Config()
    if "http2_cleartext" not in cfg.settings:
        pytest.skip("Gunicorn lacks http2_cleartext")
    cfg.set("http_protocols", "h2,h1")
    cfg.set("http2_cleartext", "upgrade")
    cfg.set("forwarded_allow_ips", "127.0.0.1")
    config = _worker_config(cfg, {})
    assert config.http2_cleartext_mode(("127.0.0.1", 1234)) == "upgrade"
    assert config.http2_cleartext_mode(("192.0.2.1", 1234)) == "off"


@pytest.mark.asyncio
async def test_header_map(http_scope: HTTPScope) -> None:
    cfg = gunicorn.Config()
    if "header_map" not in cfg.settings:
        pytest.skip("Gunicorn lacks header_map")
    cfg.set("header_map", "dangerous")
    assert not _worker_config(cfg, {}).wsgi_drop_underscore_headers
    cfg.set("header_map", "refuse")
    config = _worker_config(cfg, {})
    app = wrap_app(
        Mock(),
        mode="wsgi",
        wsgi_max_body_size=config.wsgi_max_body_size,
        wsgi_drop_underscore_headers=config.wsgi_drop_underscore_headers,
        wsgi_refuse_underscore_headers=config.wsgi_refuse_underscore_headers,
    )
    send = AsyncMock()
    http_scope["headers"] = [*http_scope["headers"], (b"x_test", b"test")]
    await app(http_scope, AsyncMock(), send, Mock(), Mock())
    assert send.call_args_list[0] == call(
        {"type": "http.response.start", "status": 400, "headers": []}
    )
