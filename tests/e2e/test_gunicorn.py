from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from h2.connection import H2Connection
from h2.events import DataReceived, ResponseReceived, StreamEnded

from hypercorn.typing import ASGIReceiveCallable, ASGISendCallable, Scope

pytestmark = pytest.mark.parametrize("worker", ["Asyncio", "Uvloop", "Trio"])


async def app(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
    if scope["type"] == "lifespan":
        await receive()
        if os.environ.get("FAIL_STARTUP"):
            await send({"type": "lifespan.startup.failed", "message": "test failure"})
            return
        await send({"type": "lifespan.startup.complete"})
        await receive()
        print(f"Shutdown {os.getpid()}", flush=True)
        await send({"type": "lifespan.shutdown.complete"})
    elif scope["type"] == "http":
        headers = [(b"x-root", scope["root_path"].encode())]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send(
            {"type": "http.response.body", "body": str(os.getpid()).encode(), "more_body": False}
        )


@contextmanager
def gunicorn(
    worker: str, fail: bool = False, *, module: str = "gunicorn", args: tuple[str, ...] = ()
) -> Iterator[subprocess.Popen[bytes]]:
    if sys.platform == "win32":
        pytest.skip("Gunicorn requires POSIX")
    config = pytest.importorskip("gunicorn.config")
    pytest.importorskip(worker.lower())
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(root / "src"), str(root), *sys.path])
    env["XDG_RUNTIME_DIR"] = str(Path.cwd())
    env["GUNICORN_CMD_ARGS"] = ""
    if any("--no-control-socket" in (s.cli or []) for s in config.KNOWN_SETTINGS):
        env["GUNICORN_CMD_ARGS"] = "--no-control-socket"
    env["FAIL_STARTUP"] = "1" if fail else ""
    command = [
        sys.executable,
        "-m",
        module,
        "--worker-class",
        f"hypercorn.workers.Hypercorn{worker}Worker",
        "--bind",
        "unix:worker.sock",
        "--graceful-timeout",
        "2",
        "--max-requests",
        "2",
        *args,
        "tests.e2e.test_gunicorn:app",
    ]
    with Path("server.log").open("wb") as log:
        proc = subprocess.Popen(command, env=env, stdout=log, stderr=log, start_new_session=True)
        try:
            if not fail:
                deadline = time.monotonic() + 15
                while not Path("worker.sock").exists():
                    assert proc.poll() is None and time.monotonic() < deadline, Path(
                        "server.log"
                    ).read_text()
                    time.sleep(0.05)
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


def test_worker_lifecycle(worker: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":
        pytest.skip("Gunicorn requires POSIX")
    monkeypatch.chdir(tmp_path)
    log = Path("server.log")
    Path("gunicorn.conf.py").write_text(
        "with open('loaded', 'a') as f: f.write('x')\n"
        "include_server_header = False\n"
        "read_timeout = 12\n"
        "root_path = '/app/'\n"
    )
    with gunicorn(worker) as proc:
        with httpx.Client(transport=httpx.HTTPTransport(uds="worker.sock"), timeout=10) as client:

            def request() -> int:
                response = client.get("http://localhost/", headers={"connection": "close"})
                assert response.status_code == 200
                assert response.headers["x-root"] == "/app"
                assert "server" not in response.headers
                return int(response.content)

            first = request()
            assert request() == first
            second = request()
            assert second != first
        proc.send_signal(signal.SIGQUIT)
        assert proc.wait(timeout=6) == 0, log.read_text()
    output = log.read_text()
    assert Path("loaded").read_text() == "x"
    assert f"Shutdown {first}" in output and f"Shutdown {second}" in output, output
    assert "SIGKILL" not in output and "Traceback" not in output, output


def test_worker_startup_failure(
    worker: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with gunicorn(worker, fail=True) as proc:
        assert proc.wait(timeout=15) == 3, Path("server.log").read_text()
    output = Path("server.log").read_text()
    assert "test failure" in output
    assert "Task exception was never retrieved" not in output


@pytest.mark.parametrize("module", ["gunicorn", "hypercorn.workers"])
def test_worker_options_and_statsd(
    worker: str, module: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    if sys.platform == "win32":
        pytest.skip("Gunicorn requires POSIX")
    config = pytest.importorskip("gunicorn.config")
    native = module == "gunicorn"
    names = {s.name for s in config.KNOWN_SETTINGS if s.section != "Nonecorn"}
    if native and not {"root_path", "websocket_max_message_size"} <= names:
        pytest.skip("Gunicorn lacks the native ASGI settings")
    with socket.socket(socket.AF_INET if native else socket.AF_UNIX, socket.SOCK_DGRAM) as metrics:
        if native:
            metrics.bind(("127.0.0.1", 0))
            host = f"127.0.0.1:{metrics.getsockname()[1]}"
            args = ("--root-path", "/cli/", "--websocket-max-message-size", "1024")
        else:
            metrics.bind("metrics.sock")
            host = "unix://metrics.sock"
            args = ("--root_path", "/cli/", "--read_timeout", "10", "--no-include-date-header")
        metrics.settimeout(3)
        args += ("--statsd-host", host, "--statsd-prefix", "test")
        with gunicorn(worker, module=module, args=args):
            deadline = time.monotonic() + 15
            with httpx.Client(transport=httpx.HTTPTransport(uds="worker.sock")) as client:
                response = client.get("http://localhost/", headers={"connection": "close"})
            assert response.headers["x-root"] == "/cli"
            assert ("date" in response.headers) == native
            while time.monotonic() < deadline:
                if metrics.recv(2048).startswith(b"test.hypercorn.requests:1|c"):
                    break
            else:
                pytest.fail(Path("server.log").read_text())


@pytest.mark.parametrize("mode", [None, "upgrade", "both"])
def test_h2c_upgrade(
    worker: str, mode: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    args = ("--max-requests", "0")
    if sys.platform == "win32":
        pytest.skip("Gunicorn requires POSIX")
    if mode is not None:
        config = pytest.importorskip("gunicorn.config")
        if "http2_cleartext" not in config.Config().settings:
            pytest.skip("Gunicorn lacks http2_cleartext")
        args += ("--http-protocols", "h2,h1", "--http2-cleartext", mode)

    with gunicorn(worker, args=args), socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(8)
        sock.connect("worker.sock")
        client = H2Connection()
        settings = client.initiate_upgrade_connection()
        length = b"Content-Length: 0\r\n" if mode == "upgrade" else b""
        sock.sendall(
            b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade, HTTP2-Settings\r\n"
            b"Upgrade: h2c\r\nHTTP2-Settings: " + settings + b"\r\n" + length + b"\r\n"
        )
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(65536)
            assert chunk, Path("server.log").read_text()
            data += chunk
        headers, data = data.split(b"\r\n\r\n", 1)
        assert headers.startswith(b"HTTP/1.1 101 ")
        assert b"upgrade: h2c" in headers.lower()
        sock.sendall(client.data_to_send())

        # The upgrade request becomes stream 1. Reuse the connection for stream 3.
        for stream_id in (1, 3):
            if stream_id == 3:
                client.send_headers(
                    3,
                    [
                        (":method", "GET"),
                        (":scheme", "http"),
                        (":authority", "localhost"),
                        (":path", "/next"),
                    ],
                    end_stream=True,
                )
                sock.sendall(client.data_to_send())
            body = b""
            status = None
            ended = False
            while not ended:
                data = data or sock.recv(65536)
                assert data, Path("server.log").read_text()
                for event in client.receive_data(data):
                    if isinstance(event, ResponseReceived):
                        status = dict(event.headers)[b":status"]
                    elif isinstance(event, DataReceived):
                        body += event.data
                    elif isinstance(event, StreamEnded):
                        assert event.stream_id == stream_id
                        ended = True
                data = b""
                sock.sendall(client.data_to_send())
            assert status == b"200"
            assert body.isdigit()
