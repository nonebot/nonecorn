# Nonecorn
专为nonebot优化的asgi服务器


其前身是hypercorn。 

nonecorn保持同步上游 ，api兼容的同时，修复了很多bug，加入了很多新功能，
比如
- 专为nonebot设置的更大更快的ws缓冲区，方便以base64发送文件

- Gunicorn 集成，支持 asyncio、uvloop 和 Trio，支持优雅关闭

- multiprocessing模块修复，避免出现在win上关不掉的问题 ~~uvicorn：啊嚏~~

- 新扩展 ```http.response.zerocopysend```

- 新扩展 ```http.trailingheaders.send``` 发送trailer header

- type Literal["http.trailingheaders.send"]
- headers Iterable[[byte string, byte string]]
- more_body bool 默认false

允许send receive event 里面的meta key
- headers Iterable[[byte string, byte string]] 就是trailer
- flush bool True则无视http/2的优先级规则直接发送 默认False

## Gunicorn 配置

安装 Gunicorn 和所选的异步后端后，可以用以下命令启动应用。

```sh
gunicorn -k hypercorn.workers.HypercornUvloopWorker -c gunicorn.conf.py app:app
```

也可使用 `HypercornAsyncioWorker` 或 `HypercornTrioWorker`。三个 worker 使用相同的映射规则。
普通 `gunicorn` 在导入 worker 前解析命令行，Nonecorn 专有选项请放进 Python 配置文件。

```python
# gunicorn.conf.py
read_timeout = 30
include_server_header = False
websocket_enable_per_message_deflate = False
h2_max_concurrent_streams = 128
```

要直接使用 Nonecorn 专有命令行选项，可提前加载扩展配置。旧的下划线拼写也可用，如 `--read_timeout`。

```sh
python -m hypercorn.workers -k hypercorn.workers.HypercornAsyncioWorker \
    --read-timeout 30 --no-include-server-header app:app
```

同一选项按 Gunicorn 的命令行、环境变量、配置文件顺序取值。显式设置的 Nonecorn 选项优先于对应的 Gunicorn 别名，例如 `verify_mode` 优先于 `cert_reqs`，`h2_max_inbound_frame_size` 优先于 `http2_max_frame_size`。自定义 worker 的 `CONFIG_KWARGS` 优先级最高。

通过 Gunicorn 的 `BaseApplication` 在程序中启动时，请在创建应用实例前导入 `hypercorn.workers`。这样在 `load_config()` 中调用 `self.cfg.set("http_protocols", "h1")` 或 `self.cfg.set("http2_cleartext", "off")` 就能显式关闭对应协议。若先创建配置再导入 worker，Gunicorn 已经无法区分这两个值和它自身的默认值。

- TLS 支持证书和私钥合并的 PEM 文件。加密私钥的 `keyfile_password` 只从 Python 配置中读取，建议通过环境变量提供。需要校验客户端证书时，设置 `cert_reqs = 2` 和 `ca_certs`。
- 未指定协议时保留 Nonecorn 默认的 TLS ALPN 协商和两种 h2c 路径，支持直接发送 HTTP/2 前言，也支持 HTTP/1.1 的 `Upgrade: h2c`。升级请求需带 `HTTP2-Settings` 和 `Connection: Upgrade, HTTP2-Settings`，且不带请求体。
- `h2_initial_window_size` 的范围为 0 到 2³¹−1 字节。设为 0 时，服务端仍向客户端通告零窗口，收到 SETTINGS 确认并接受请求头后，给仍可上传的每个流发放 65,535 字节额度。后续额度随请求体的处理进度补充。`h2_max_inbound_frame_size` 的范围为 16,384 到 16,777,215 字节。越界配置会在加载时被拒绝。
- 在 Gunicorn 27 中，可以设置 `http_protocols = "h2,h1"` 和 `http2_cleartext = "both"`，显式开启的 h2c 遵循 `forwarded_allow_ips` 的来源限制。`"upgrade"` 仅允许 HTTP/1.1 升级，`"prior-knowledge"` 要求受信任的客户端直接发送 HTTP/2 前言，`"off"` 禁用两种明文方式。TLS 连接通过 ALPN 协商。
- WSGI 的 `header_map` 支持 `drop`、`refuse` 和 `dangerous`。建议保留默认的 `drop`，避免含下划线的请求头和连字符形式映射到相同的环境变量。显式设置 `wsgi_drop_underscore_headers` 会覆盖该选项。
