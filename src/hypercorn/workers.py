import asyncio
import signal
import sys
from argparse import BooleanOptionalAction
from collections.abc import Callable
from functools import partial
from pathlib import Path
from ssl import SSLContext, VerifyFlags, VerifyMode
from typing import Any, cast, ClassVar

from gunicorn.config import (
    Config as GunicornConfig,
    KNOWN_SETTINGS as _KNOWN_SETTINGS,
    Setting as GunicornSetting,
    validate_bool,
    validate_list_string,
    validate_pos_int,
    validate_string,
)
from gunicorn.sock import BaseSocket
from gunicorn.workers.base import Worker

from hypercorn.asyncio import serve as asyncio_serve
from hypercorn.config import (
    Config as _Config,
    H2_SETTING_LIMITS,
    Sockets,
    validate_h2_setting,
    validate_websocket_close_timeout,
)

# SettingMeta registers classes, although types-gunicorn describes instances.
KNOWN_SETTINGS = cast(list[type[GunicornSetting]], _KNOWN_SETTINGS)
_SHUTDOWN_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGTERM, signal.SIGINT)
if sys.platform != "win32":
    _SHUTDOWN_SIGNALS += (signal.SIGQUIT,)


class Config(_Config):
    sockets: Sockets
    gunicorn_config: GunicornConfig | None = None

    def http2_cleartext_mode(self, client: tuple[str, int] | None) -> str:
        if getattr(self.gunicorn_config, "http2_cleartext", "off") != "off":
            # Gunicorn 27 restricts explicit h2c negotiation to trusted peers.
            from gunicorn.http2.negotiation import peer_trusted_for_h2c

            if not peer_trusted_for_h2c(self.gunicorn_config, client):
                return "off"
        return self.http2_cleartext

    def create_ssl_context(self) -> SSLContext | None:
        hook = getattr(self.gunicorn_config, "ssl_context", None)
        if hook is None or not self.ssl_enabled:
            return super().create_ssl_context()
        context = hook(self.gunicorn_config, super().create_ssl_context)
        if not isinstance(context, SSLContext):
            raise TypeError("Gunicorn ssl_context must return an SSLContext")
        return context

    def create_sockets(self) -> Sockets:
        return self.sockets


def transfer_sock(gunicorn_sock: list[BaseSocket]) -> Sockets:
    secure_sockets = []
    insecure_sockets = []
    for sock in gunicorn_sock:
        if sock.conf.is_ssl:
            secure_sockets.append(sock.sock)
        else:
            insecure_sockets.append(sock.sock)
    return Sockets(
        secure_sockets=secure_sockets, insecure_sockets=insecure_sockets, quic_sockets=[]
    )


def _positive_float(value: Any) -> float:
    value = float(value)
    if value < 0:
        raise ValueError(f"Value must be positive: {value}")
    return value


def _h2_option(name: str, value: Any) -> int:
    if isinstance(value, str):
        value = int(value, 0)
    return validate_h2_setting(name, value)


# Gunicorn takes a snapshot of its settings before importing a -k worker.
# Use the same validators for pre-registered options and late-loaded Python files.
_EXTRA_SETTINGS: dict[str, Callable[[Any], Any]] = {
    "alpn_protocols": validate_list_string,
    "alt_svc_headers": validate_list_string,
    "debug": validate_bool,
    "keep_alive_max_requests": validate_pos_int,
    "read_timeout": validate_pos_int,
    "h11_max_incomplete_size": validate_pos_int,
    "h11_pass_raw_headers": validate_bool,
    **{name: partial(_h2_option, name) for name in H2_SETTING_LIMITS},
    "handle_ws_ping": validate_bool,
    "include_date_header": validate_bool,
    "include_server_header": validate_bool,
    "max_app_queue_size": validate_pos_int,
    "root_path": validate_string,
    "server_names": validate_list_string,
    "shutdown_timeout": _positive_float,
    "ssl_handshake_timeout": _positive_float,
    "startup_timeout": _positive_float,
    "use_ktls": validate_bool,
    "verify_flags": validate_pos_int,
    "verify_mode": validate_pos_int,
    "websocket_close_timeout": validate_websocket_close_timeout,
    "websocket_enable_per_message_deflate": validate_bool,
    "websocket_max_message_size": validate_pos_int,
    "websocket_ping_interval": _positive_float,
    "wsgi_drop_underscore_headers": validate_bool,
    "wsgi_max_body_size": validate_pos_int,
}


def _register_protocol_setting(setting: type[GunicornSetting]) -> None:
    if hasattr(setting, "nonecorn_explicit"):
        return

    def init(self: GunicornSetting) -> None:
        # Gunicorn also calls set() to validate the default during construction.
        setting.__init__(self)
        setattr(self, "nonecorn_explicit", False)

    def set_value(self: GunicornSetting, value: Any) -> None:
        setting.set(self, value)
        setattr(self, "nonecorn_explicit", True)

    # Keep the native validator, CLI and help. SettingMeta appends the subclass
    # automatically, so put it back in the original slot without a duplicate.
    tracked: Any = type(
        setting.__name__,
        (setting,),
        {
            "validator": setting.validator,
            "desc": setting.desc,
            "nonecorn_explicit": False,
            "__init__": init,
            "set": set_value,
        },
    )
    tracked.order = setting.order
    KNOWN_SETTINGS.remove(tracked)
    KNOWN_SETTINGS[KNOWN_SETTINGS.index(setting)] = tracked


def _register_settings() -> None:
    known = {setting.name: setting for setting in KNOWN_SETTINGS}
    for name in ("http_protocols", "http2_cleartext"):
        if name in known:
            _register_protocol_setting(known[name])
    options = {flag for setting in KNOWN_SETTINGS for flag in setting.cli or ()}
    for name, validator in _EXTRA_SETTINGS.items():
        flags = [f"--{name.replace('_', '-')}", f"--{name}"]
        cli = [flag for flag in dict.fromkeys(flags) if flag not in options]
        if name in known:
            # Only extend the native CLI in our own command-line entry point.
            if __name__ == "__main__" and cli:
                known[name].cli = [*(known[name].cli or ()), *cli]
            continue
        action = None
        if validator is validate_bool:
            action = BooleanOptionalAction
        elif validator is validate_list_string:
            action = "append"
        # SettingMeta registers subclasses in KNOWN_SETTINGS.
        type(
            name,
            (GunicornSetting,),
            {
                "name": name,
                "section": "Nonecorn",
                "cli": cli,
                "validator": lambda value, check=validator: None if value is None else check(value),
                "action": action,
                "desc": f"Nonecorn {name}",
            },
        )


_register_settings()


def _config_file(cfg: GunicornConfig) -> dict[str, Any]:
    # Reuse the module loaded by Gunicorn. Executing it again per worker can
    # overwrite CLI values and repeat arbitrary startup side effects.
    location = cfg.config
    if not location:
        return {}
    if location.startswith("python:"):
        module = sys.modules.get(location.removeprefix("python:"))
    else:
        module = sys.modules.get("__config__")
        path = Path(location.removeprefix("file:"))
        if module is None or not getattr(module, "__file__", None):
            return {}
        # Gunicorn resolves -c before applying the configured chdir. A file
        # with the same name in the application directory is unrelated.
        origin = Path(cfg.settings["chdir"].default)
        if Path(module.__file__).resolve() != (origin / path).resolve():
            return {}
    return vars(module) if module is not None else {}


_DIRECT_SETTINGS = (
    "access_log_format",
    "accesslog",
    "backlog",
    "errorlog",
    "graceful_timeout",
    "group",
    "dogstatsd_tags",
    "statsd_host",
    "statsd_prefix",
    "umask",
    "user",
    "max_requests_jitter",
)
_ALIASES = {
    "keepalive": "keep_alive_timeout",
    "pidfile": "pid_path",
    "http2_max_concurrent_streams": "h2_max_concurrent_streams",
    "http2_max_header_list_size": "h2_max_header_list_size",
    "http2_max_frame_size": "h2_max_inbound_frame_size",
    "http2_initial_window_size": "h2_initial_window_size",
    "cert_reqs": "verify_mode",
}


def _explicit_options(cfg: GunicornConfig) -> set[str]:
    # Gunicorn's argparse accepts unambiguous long option prefixes. Resolve
    # them against the options in the original parser, without running it again.
    options = {
        flag: name
        for name, setting in cfg.settings.items()
        for flag in setting.cli or ()
        if flag.startswith("--")
    }
    explicit = {
        name
        for name in ("http_protocols", "http2_cleartext")
        if getattr(cfg.settings.get(name), "nonecorn_explicit", False)
    }
    for args in (sys.argv[1:], cfg.get_cmd_args_from_env()):
        for arg in args:
            if arg == "--":
                break
            if not arg.startswith("--"):
                continue
            flag = arg.partition("=")[0]
            if flag in options:
                explicit.add(options[flag])
            else:
                matches = [name for key, name in options.items() if key.startswith(flag)]
                if len(matches) == 1:
                    explicit.add(matches[0])
    return explicit


def _protocol_settings(cfg: GunicornConfig, file_config: dict[str, Any]) -> dict[str, Any]:
    # Gunicorn does not distinguish its implicit h1/off defaults from an
    # explicit selection. Preserve Nonecorn's h2 and h2c defaults when omitted.
    explicit = _explicit_options(cfg) | file_config.keys()
    protocols = getattr(cfg, "http_protocols", ["h1"])
    values: dict[str, Any] = {}
    if protocols != ["h1"] or "http_protocols" in explicit:
        values["alpn_protocols"] = ["http/1.1" if p == "h1" else p for p in protocols]
        if "h2" not in protocols:
            values["http2_cleartext"] = "off"
    cleartext = getattr(cfg, "http2_cleartext", "off")
    if cleartext != "off" or "http2_cleartext" in explicit:
        values.setdefault("http2_cleartext", cleartext)
    return values


def _copy_log_config(value: Any) -> Any:
    # Logging configs may also contain live streams, factories and handlers.
    if isinstance(value, dict):
        return {key: _copy_log_config(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_log_config(item) for item in value]
    return value


def _worker_config(cfg: GunicornConfig, overrides: dict[str, Any]) -> Config:
    file_config = _config_file(cfg)
    values = {name: getattr(cfg, name, None) for name in _DIRECT_SETTINGS}
    values.update({target: getattr(cfg, name, None) for name, target in _ALIASES.items()})
    if values["h2_max_header_list_size"] == 0:
        # Gunicorn uses 0 for unlimited. HTTP/2 encodes the limit as a uint32.
        values["h2_max_header_list_size"] = 2**32 - 1
    values["loglevel"] = cfg.loglevel.upper()
    values["max_requests"] = cfg.max_requests or None
    if cfg.logconfig_dict:
        values["logconfig_dict"] = cfg.logconfig_dict
    elif getattr(cfg, "logconfig_json", None):
        values["logconfig"] = f"json:{cfg.logconfig_json}"
    else:
        values["logconfig"] = cfg.logconfig

    if cfg.is_ssl:
        if not cfg.certfile:
            raise ValueError("A Gunicorn keyfile requires a certfile")
        values.update(
            certfile=cfg.certfile,
            keyfile=cfg.keyfile or cfg.certfile,
            # Keep the password out of Gunicorn's --print-config and debug log.
            keyfile_password=file_config.get("keyfile_password", cfg.ssl_options.get("password")),
            ca_certs=cfg.ca_certs,
            ciphers=cfg.ciphers,
        )

    values.update(_protocol_settings(cfg, file_config))
    for name, validator in _EXTRA_SETTINGS.items():
        if name in cfg.settings:
            value = getattr(cfg, name)
        elif file_config.get(name) is not None:
            value = validator(file_config[name])
        else:
            continue
        if value is not None:
            values[name] = value

    if values.get("websocket_max_message_size") == 0:
        # Gunicorn defines zero as unlimited, while WebsocketBuffer counts bytes.
        values["websocket_max_message_size"] = sys.maxsize

    values.update(overrides)
    if "wsgi_drop_underscore_headers" not in values:
        header_map = getattr(cfg, "header_map", "drop")
        values["wsgi_drop_underscore_headers"] = header_map != "dangerous"
        values.setdefault("wsgi_refuse_underscore_headers", header_map == "refuse")
    if values.get("verify_mode") is not None:
        values["verify_mode"] = VerifyMode(values["verify_mode"])
    if values.get("verify_flags") is not None:
        values["verify_flags"] = VerifyFlags(values["verify_flags"])
    config = Config()
    for name, value in values.items():
        if name == "logconfig_dict":
            value = _copy_log_config(value)
        elif isinstance(value, list):
            value = value.copy()
        if value is not None:
            setattr(config, name, value)
    config.gunicorn_config = cfg
    return config


class HypercornAsyncioWorker(Worker):
    CONFIG_KWARGS: ClassVar[dict[str, Any]] = {"worker_class": "asyncio"}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.config = _worker_config(self.cfg, self.CONFIG_KWARGS)

    def init_signals(self) -> None:
        for sig in self.SIGNALS:
            signal.signal(sig, signal.SIG_DFL)
        if sys.platform != "win32":
            signal.signal(signal.SIGUSR1, self.handle_usr1)
            signal.siginterrupt(signal.SIGUSR1, False)

    async def _asyncio_serve(self) -> None:
        loop = asyncio.get_running_loop()
        shutdown = asyncio.Event()

        def handle_signal(sig: signal.Signals) -> None:
            if sig != signal.SIGTERM:
                self.config.graceful_timeout = 0
            shutdown.set()

        async def shutdown_trigger() -> None:
            self.booted = True
            await shutdown.wait()

        for sig in _SHUTDOWN_SIGNALS:
            loop.add_signal_handler(sig, handle_signal, sig)
        async with asyncio.TaskGroup() as tasks:
            heartbeat = tasks.create_task(self.asyncio_callback_notify())
            try:
                await asyncio_serve(self.wsgi, self.config, shutdown_trigger=shutdown_trigger)
            finally:
                heartbeat.cancel()

    async def _trio_serve(self) -> None:
        import trio

        from hypercorn.trio import serve as trio_serve

        async def shutdown_trigger() -> None:
            self.booted = True
            if await anext(signals) != signal.SIGTERM:
                self.config.graceful_timeout = 0

        with trio.open_signal_receiver(*_SHUTDOWN_SIGNALS) as signals:
            async with trio.open_nursery() as nursery:
                nursery.start_soon(self.trio_callback_notify)
                try:
                    await trio_serve(self.wsgi, self.config, shutdown_trigger=shutdown_trigger)
                finally:
                    nursery.cancel_scope.cancel()

    def run(self) -> None:
        # Gunicorn sets booted before run(). Hypercorn starts its shutdown trigger
        # only after ASGI startup and listener creation have succeeded.
        self.booted = False
        # Gunicorn passes its listener wrappers (TCP or Unix) to the worker.
        self.config.sockets = transfer_sock(cast(list[BaseSocket], self.sockets))
        if self.config.worker_class == "trio":
            import trio

            trio.run(self._trio_serve)
        elif self.config.worker_class == "uvloop":
            import uvloop

            asyncio.run(self._asyncio_serve(), loop_factory=uvloop.new_event_loop)
        else:
            asyncio.run(self._asyncio_serve())

    async def asyncio_callback_notify(self) -> None:
        while True:
            self.notify()
            await asyncio.sleep(self.timeout)

    async def trio_callback_notify(self) -> None:
        import trio

        while True:
            self.notify()
            await trio.sleep(self.timeout)


class HypercornUvloopWorker(HypercornAsyncioWorker):
    CONFIG_KWARGS: ClassVar[dict[str, Any]] = {"worker_class": "uvloop"}


class HypercornTrioWorker(HypercornAsyncioWorker):
    CONFIG_KWARGS: ClassVar[dict[str, Any]] = {"worker_class": "trio"}


if __name__ == "__main__":
    from gunicorn.app.wsgiapp import run

    run()
