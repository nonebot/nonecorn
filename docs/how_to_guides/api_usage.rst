.. _api_usage:

API Usage
=========

Most usage of Hypercorn is expected to be via the command line, as
explained in the :ref:`usage` documentation. Alternatively it is
possible to use Hypercorn programmatically via the ``serve`` function
available for either the asyncio or trio :ref:`workers` (note the
asyncio ``serve`` can be used with uvloop). This can be done as
follows, first you need to create a Hypercorn Config instance,

.. code-block:: python

    from hypercorn.config import Config

    config = Config()
    config.bind = ["localhost:8080"]  # As an example configuration setting

Then assuming you have an ASGI or WSGI framework instance called
``app``, using asyncio,

.. code-block:: python

    import asyncio
    from hypercorn.asyncio import serve

    asyncio.run(serve(app, config))

The same for Trio,

.. code-block:: python

    import trio
    from hypercorn.trio import serve

    trio.run(serve, app, config)

The same for uvloop,

.. code-block:: python

    import asyncio

    import uvloop
    from hypercorn.asyncio import serve

    uvloop.install()
    asyncio.run(serve(app, config))

Features caveat
---------------

The API usage assumes that you wish to control how the event loop is
configured and where the event loop runs. Therefore the configuration
options to change the worker class and number of workers have no
affect when using serve.

Graceful shutdown
-----------------

To shutdown the app the ``serve`` function takes an additional
``shutdown_trigger`` argument that will be awaited by Hypercorn. If
the ``shutdown_trigger`` returns it will trigger a graceful
shutdown. An example use of this functionality is to shutdown on
receipt of a TERM signal,

.. code-block:: python

    import asyncio
    import signal

    shutdown_event = asyncio.Event()

    def _signal_handler(*_: Any) -> None:
            shutdown_event.set()

    loop = asyncio.get_event_loop()
    loop.add_signal_handler(signal.SIGTERM, _signal_handler)
    loop.run_until_complete(
        serve(app, config, shutdown_trigger=shutdown_event.wait)
    )

No signal handling
------------------

If you don't want any signal handling you can set the
``shutdown_trigger`` to return an awaitable that doesn't complete, for
example returning an empty Future,

.. code-block:: python

    loop.run_until_complete(
        serve(app, config, shutdown_trigger=lambda: asyncio.Future())
    )

SSL Error reporting
-------------------

SSLErrors can be raised during the SSL handshake with the connecting
client. These errors are handled by the event loop and reported via
the loop's exception handler. Using Hypercorn via the command line
will mean that these errors are ignored. To ignore (or otherwise
handle) these errors when using the API configure the event loop
exception handler,

.. code-block:: python

    def _exception_handler(loop, context):
        exception = context.get("exception")
        if isinstance(exception, ssl.SSLError):
            pass  # Handshake failure
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(_exception_handler)

Informational responses
-----------------------

Nonecorn advertises ``http.response.early_hint`` and
``http.response.informational`` on HTTP/1.1, HTTP/2 and HTTP/3. An application
can send either message multiple times before ``http.response.start``.
The application must still send a final response.

Use the ASGI Early Hints extension to send a 103 response with one
``Link`` header per entry in ``links``. The Gunicorn-compatible informational
message accepts an integer ``status`` and optional ``headers`` for other
informational responses or a 103 with additional fields.

.. code-block:: python

    extensions = scope.get("extensions", {})
    if "http.response.informational" in extensions:
        await send({"type": "http.response.informational", "status": 102})
    if "http.response.early_hint" in extensions:
        await send({
            "type": "http.response.early_hint",
            "links": [b"</style.css>; rel=preload; as=style"],
        })
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"OK"})

Status codes 100 through 199 are allowed except 101, which is reserved
for protocol upgrades. Omit ``Content-Length`` and ``Transfer-Encoding``.
On HTTP/1.1, HTTP/2 and HTTP/3, Nonecorn automatically replies to
``Expect: 100-continue`` when waiting for a request body. Applications
can call ``receive()`` directly. An explicit 100 and the automatic reply
are sent at most once between them. Some older HTTP/1.1
clients may mishandle 103, as described in `RFC 8297 section 3
<https://www.rfc-editor.org/rfc/rfc8297#section-3>`_.

HTTP/2 stream priority
----------------------

For HTTP/2 requests, including h2c, Nonecorn exposes the Gunicorn-compatible
``http.response.priority`` extension. Applications can read the client's
initial stream priority from the HTTP scope.

.. code-block:: python

    priority = scope.get("extensions", {}).get("http.response.priority")
    if priority is not None:
        weight = priority["weight"]
        parent_stream_id = priority["depends_on"]

``weight`` ranges from 1 to 256 and defaults to 16. For client requests,
``depends_on`` defaults to 0, the root of the HTTP/2 dependency tree.
For server push, it defaults to the ID of the stream carrying the
``PUSH_PROMISE`` (see `RFC 7540 section 5.3.5
<https://www.rfc-editor.org/rfc/rfc7540#section-5.3.5>`_). Priority information in
HEADERS takes precedence over an earlier PRIORITY frame. For future streams,
Nonecorn retains the latest explicit priority for each stream in the
connection's bounded priority tree until the stream opens or is discarded.

Treat these fields as a read-only snapshot. Later PRIORITY frames update
the server's scheduling without changing the scope. There is no matching
``send()`` message. The fields describe the legacy HTTP/2 dependency tree
defined in `RFC 7540 section 5.3 <https://www.rfc-editor.org/rfc/rfc7540#section-5.3>`_.
The RFC 9218 ``Priority`` header remains available in ``scope["headers"]``.

Sending files from ASGI
-----------------------

On HTTP/1 connections, check for
``http.response.zerocopysend`` in ``scope["extensions"]``. Pass an open
integer file descriptor and keep it open until ``send`` returns. For
example, after sending ``http.response.start``, send a file with

.. code-block:: python

    if "http.response.zerocopysend" in scope["extensions"]:
        with open(path, "rb") as file:
            await send({"type": "http.response.zerocopysend", "file": file.fileno()})
    else:
        await send({"type": "http.response.pathsend", "path": path})

The asyncio worker uses the event loop's file transfer support. The
uvloop and Trio workers use ``os.sendfile`` where available. If you
already have a file path, ``http.response.pathsend`` selects this fast
path automatically and also works over TLS, HTTP/2 and HTTP/3.

Kernel TLS on Linux
-------------------

Set ``use_ktls = True`` in the server configuration or pass
``--use-ktls`` to the command line to request kernel TLS for HTTPS.
The default is off. The asyncio, uvloop and Trio workers also accept
``use_ktls = True`` in a Gunicorn Python configuration file.

.. code-block:: console

    $ hypercorn --certfile cert.pem --keyfile key.pem --use-ktls module:app

This requires Linux kernel TLS support, a Python build exposing
``ssl.OP_ENABLE_KTLS``, an OpenSSL build with kTLS support and a compatible
negotiated cipher. The worker checks each TCP connection after its TLS
handshake. Only when the kernel confirms transmit offload can HTTPS
HTTP/1 responses use ``os.sendfile``. This also applies to HTTP/1.1
WebSocket denial responses. Other TLS connections continue to use
encrypted writes. HTTP/2 keeps its normal framing and flow control.
HTTP/3 uses QUIC and is unaffected.

Reading TLS information in ASGI
-------------------------------

When the server terminates TLS, each HTTPS or WSS scope has its own
``scope["extensions"]["tls"]`` dictionary. A plaintext connection from
a reverse proxy has no TLS extension, even if the proxy forwards the
original HTTPS scheme.

.. code-block:: python

    tls = scope.get("extensions", {}).get("tls")
    if tls is not None:
        chain = tls["client_cert_chain"]
        client_cert = chain[0] if chain else None

The extension reports ``spec_version`` as ``"0.3"``. The chain is a tuple
of PEM strings in the order sent by the client, leaf first. It is empty
when no client certificate is available. The presence of the extension
alone does not establish a client identity.

For compatibility, the dictionary also includes ``server_cert`` (the
server's leaf certificate), ``client_cert_name``, ``client_cert_error``,
``tls_version`` and ``cipher_suite``. The last two are numeric protocol
codes. Unavailable metadata is ``None``.

HTTP/3 uses TLS 1.3. The cipher suite is available after the handshake
and may be absent on early requests. The QUIC listener does not request
client certificates, so ``client_cert_chain`` is empty and
``client_cert_name`` is ``None`` even after the handshake.

For client certificate authentication, use HTTPS over TCP and omit
``quic_bind``. The server rejects a QUIC listener at startup if
``verify_mode`` is ``ssl.CERT_OPTIONAL`` or ``ssl.CERT_REQUIRED``.
Setting ``ca_certs`` alone does not enable client authentication.

Forcing ASGI or WSGI mode
-------------------------

The ``serve`` function takes a ``mode`` argument that can be
``"asgi"`` or ``"wsgi"`` to force the app to be considered ASGI or
WSGI as required.
