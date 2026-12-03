"""A read-only debuginfod server for a symbol store (0.100.0).

debuginfod is the HTTP protocol of elfutils for fetching debug files by GNU
build id. This server answers the part clients need to symbolize a binary:

* ``GET /buildid/<id>/debuginfo``: the stored symbol file
  (``application/octet-stream``, with its ``Content-Length``);
* ``/buildid/<id>/executable``: always 404 (no executables are kept);
* any other path, or an id that is not stored: 404; an id that is not 40 or 64
  lower-case hex characters: 400; any method but GET and HEAD: 405.

Nothing secret is in the store and the server writes nothing. It binds
``127.0.0.1`` unless told otherwise (``piceli builder serve --symbols-port``);
bind a private address (a tailnet address) to reach it from other machines.
It is not an authenticated service: do not bind a public address.

Importing this module runs nothing.
"""

from __future__ import annotations

import os
import shutil
import socket
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from piceli.artifacts.symbol_store import BUILD_ID, SymbolStore

DEFAULT_BIND = "127.0.0.1"


class SymbolsServer(ThreadingHTTPServer):
    """A ``ThreadingHTTPServer`` that serves the files of ``store``."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: SymbolStore) -> None:
        self.store = store
        if ":" in address:
            self.address_family = socket.AF_INET6
        super().__init__(address, _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: SymbolsServer
    server_version = "piceli-symbols"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self._answer(head=False)

    def do_HEAD(self) -> None:
        self._answer(head=True)

    def _refuse_method(self) -> None:
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse_method

    def _plain(self, status: HTTPStatus, head: bool) -> None:
        body = status.phrase.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _answer(self, head: bool) -> None:
        # The path is never decoded: an id with ``%`` or ``..`` cannot match.
        parts = urlsplit(self.path).path.split("/")
        if len(parts) != 4 or parts[:2] != ["", "buildid"]:
            return self._plain(HTTPStatus.NOT_FOUND, head)
        build_id, kind = parts[2], parts[3]
        if BUILD_ID.fullmatch(build_id) is None:
            return self._plain(HTTPStatus.BAD_REQUEST, head)
        if kind != "debuginfo":  # "executable" and anything else
            return self._plain(HTTPStatus.NOT_FOUND, head)
        stream = self.server.store.open(build_id)
        if stream is None:
            return self._plain(HTTPStatus.NOT_FOUND, head)
        with stream:
            size = os.fstat(stream.fileno()).st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            if not head:
                shutil.copyfileobj(stream, self.wfile, 1024 * 1024)

    def log_message(self, format: str, *args: Any) -> None:
        """Quiet: ``builder serve`` says what matters."""


def parse_listen(value: str, bind: str | None = None) -> tuple[str, int]:
    """``(address, port)`` of ``--symbols-port``: ``PORT``, ``ADDR:PORT`` or
    ``[V6ADDR]:PORT``; ``bind`` (``--symbols-bind``) names the address when
    the value is a bare port.

    :raises ValueError: a bad port or address, or two different addresses.
    """
    text = value.strip()
    address = None
    if text.startswith("["):  # [::1]:8002
        host, _, rest = text[1:].partition("]")
        if not rest.startswith(":"):
            raise ValueError(f"expected [ADDR]:PORT, got {value!r}")
        address, text = host, rest[1:]
    elif ":" in text:
        address, _, text = text.rpartition(":")
    if not text.isdigit() or not 0 <= int(text) <= 65535:
        raise ValueError(f"the port must be 0-65535, got {value!r}")
    if address is not None and not address:
        raise ValueError(f"no address before the port in {value!r}")
    if address is not None and bind is not None and bind != address:
        raise ValueError(
            f"--symbols-port names {address} and --symbols-bind {bind}: give one"
        )
    return address or bind or DEFAULT_BIND, int(text)


def start(
    store: SymbolStore, address: str, port: int
) -> tuple[SymbolsServer, threading.Thread]:
    """Serve ``store`` on ``address:port`` (port 0: a free one, see
    ``server.server_address``) in a daemon thread. Stop it with
    :func:`stop`."""
    server = SymbolsServer((address, port), store)
    thread = threading.Thread(
        target=server.serve_forever, name="piceli-symbols", daemon=True
    )
    thread.start()
    return server, thread


def stop(server: SymbolsServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)
