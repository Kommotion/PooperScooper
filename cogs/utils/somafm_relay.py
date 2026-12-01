"""Localhost HTTP relay for SomaFM Icecast streams.

SomaFM's ice*.somafm.com servers return HTTP 403 to Lavalink/lavaplayer's
default User-Agent ("Apache-HttpClient/4.5.13 (Java/17.0.1)"). This module
runs a local 127.0.0.1-only HTTP relay that fetches allowlisted SomaFM stream
URLs with User-Agent "Java/17.0.1" and streams bytes through to Lavalink.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import re
import socket
import sys
import threading
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

SOMAFM_RELAY_HOST = "127.0.0.1"
SOMAFM_RELAY_PORT = 2335
SOMAFM_UPSTREAM_USER_AGENT = "Java/17.0.1"

_ALLOWLIST_HOST_RE = re.compile(r"^ice(?:[1-6])?\.somafm\.com$", re.IGNORECASE)
_ALLOWLIST_SLUG_RE = re.compile(r"^/[a-z0-9-]+$")
_RELAY_PATH_RE = re.compile(r"^/([a-z0-9]+)/([a-z0-9-]+)$")

_FORWARD_REQUEST_HEADERS = ("Icy-Metadata", "Icy-MetaData", "Range", "Accept")
_STREAM_CHUNK_SIZE = 16384
_UPSTREAM_TIMEOUT_SECONDS = 15
_CLIENT_TIMEOUT_SECONDS = 30

_relay_lock = threading.Lock()
_relay_server: _SomaFMRelayServer | None = None
_relay_thread: threading.Thread | None = None


def _is_client_disconnect(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    if isinstance(exc, OSError):
        if exc.errno in (errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE, errno.EBADF, errno.ENOTCONN):
            return True
        if getattr(exc, "winerror", None) in (10038, 10053, 10054, 10057, 10058):
            return True
    return False


def _extract_upstream_socket(resp: object) -> socket.socket | None:
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if isinstance(sock, socket.socket):
        return sock
    for attr in ("sock", "_sock"):
        candidate = getattr(resp, attr, None)
        if isinstance(candidate, socket.socket):
            return candidate
    return None


def _ensure_upstream_timeout(resp: object, timeout: float) -> None:
    sock = _extract_upstream_socket(resp)
    if sock is None:
        return
    try:
        if sock.gettimeout() is None:
            sock.settimeout(timeout)
    except OSError:
        pass


def _close_socket(sock: object) -> None:
    if sock is None:
        return
    shutdown = getattr(sock, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    close = getattr(sock, "close", None)
    if callable(close):
        try:
            close()
        except OSError:
            pass


def _close_upstream(resp: object) -> None:
    if resp is None:
        return
    sock = _extract_upstream_socket(resp)
    if sock is not None:
        _close_socket(sock)
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _parse_relay_target(raw_path: str) -> tuple[str, str] | None:
    """Validate a relay request path and return (upstream_url, host) or None."""
    parts = urlsplit(raw_path)
    if parts.query or parts.fragment:
        return None
    match = _RELAY_PATH_RE.fullmatch(parts.path)
    if not match:
        return None
    ice_sub, slug_name = match.groups()
    host = f"{ice_sub}.somafm.com"
    slug = f"/{slug_name}"
    if not _ALLOWLIST_HOST_RE.fullmatch(host) or not _ALLOWLIST_SLUG_RE.fullmatch(slug):
        return None
    return f"https://{host}{slug}", host


def rewrite_somafm_stream_url(
    url: str,
    *,
    relay_host: str = SOMAFM_RELAY_HOST,
    relay_port: int = SOMAFM_RELAY_PORT,
) -> str:
    """Rewrite allowlisted SomaFM ice* stream URLs to the localhost relay.

    Non-SomaFM URLs, search queries, unknown hosts, query strings, and invalid
    paths are returned unchanged.
    """
    if not isinstance(url, str):
        return url
    stripped = url.strip()
    if not stripped:
        return url
    parts = urlsplit(stripped)
    if parts.scheme.lower() not in ("http", "https"):
        return url
    if parts.query or parts.fragment or parts.username or parts.password or parts.port is not None:
        return url
    hostname = (parts.hostname or "").lower()
    if not _ALLOWLIST_HOST_RE.fullmatch(hostname):
        return url
    if not _ALLOWLIST_SLUG_RE.fullmatch(parts.path):
        return url
    ice_sub = hostname.split(".", 1)[0]
    return f"http://{relay_host}:{relay_port}/{ice_sub}{parts.path}"


class _SomaFMRelayHandler(BaseHTTPRequestHandler):
    """HTTP handler that proxies allowlisted SomaFM ice* streams."""

    timeout = _CLIENT_TIMEOUT_SECONDS

    def setup(self) -> None:
        super().setup()
        server = self.server if isinstance(self.server, _SomaFMRelayServer) else None
        if server is not None and not server.register_client(self.connection):
            self.close_connection = True

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            server = self.server if isinstance(self.server, _SomaFMRelayServer) else None
            if server is not None:
                server.unregister_client(self.connection)

    def log_message(self, format: str, *args) -> None:
        log.debug("SomaFM relay: " + format, *args)

    def _safe_send_error(self, code: int, message: str) -> None:
        try:
            self.send_error(code, message)
        except OSError as send_exc:
            if not _is_client_disconnect(send_exc):
                log.debug("SomaFM relay failed to send %s response: %s", code, send_exc)

    def _handle_stream(self, method: str) -> None:
        target = _parse_relay_target(self.path)
        if target is None:
            self._safe_send_error(403, "Forbidden")
            return

        upstream_url, _host = target
        req_headers: dict[str, str] = {"User-Agent": SOMAFM_UPSTREAM_USER_AGENT}
        for header_name in _FORWARD_REQUEST_HEADERS:
            value = self.headers.get(header_name)
            if value is not None:
                req_headers[header_name] = value

        req = Request(upstream_url, headers=req_headers, method=method)
        server = self.server if isinstance(self.server, _SomaFMRelayServer) else None
        headers_sent = False
        resp = None
        try:
            resp = urlopen(req, timeout=_UPSTREAM_TIMEOUT_SECONDS)
            _ensure_upstream_timeout(resp, _UPSTREAM_TIMEOUT_SECONDS)
            if server is not None and not server.register_upstream(resp):
                self.close_connection = True
                return

            with resp:
                self.send_response(resp.status)
                for key, value in resp.headers.items():
                    lower = key.lower()
                    if lower in ("content-type", "content-length", "accept-ranges") or lower.startswith("icy-"):
                        self.send_header(key, value)
                headers_sent = True
                self.end_headers()

                if method == "HEAD":
                    return

                read_chunk = getattr(resp, "read1", resp.read)
                while True:
                    chunk = read_chunk(_STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except HTTPError as exc:
            if not headers_sent:
                self._safe_send_error(exc.code, exc.reason or "Upstream error")
            else:
                log.warning("SomaFM relay upstream HTTP error after headers for %s: %s", upstream_url, exc)
                self.close_connection = True
        except (URLError, HTTPException, TimeoutError) as exc:
            if not headers_sent:
                if server is None or not server.is_closing:
                    log.warning("SomaFM relay upstream error for %s: %s", upstream_url, exc)
                    self._safe_send_error(502, "Bad Gateway")
                else:
                    self.close_connection = True
            else:
                if server is None or not server.is_closing:
                    log.warning("SomaFM relay stream interrupted for %s: %s", upstream_url, exc)
                self.close_connection = True
        except OSError as exc:
            if _is_client_disconnect(exc) or (server is not None and server.is_closing):
                self.close_connection = True
                return
            if not headers_sent:
                log.warning("SomaFM relay I/O error before headers for %s: %s", upstream_url, exc)
                self._safe_send_error(502, "Bad Gateway")
            else:
                log.warning("SomaFM relay I/O error for %s: %s", upstream_url, exc)
                self.close_connection = True
        except ValueError:
            if server is not None and server.is_closing:
                self.close_connection = True
                return
            raise
        finally:
            if resp is not None:
                if server is not None:
                    server.unregister_upstream(resp)
                _close_upstream(resp)

    def do_GET(self) -> None:
        self._handle_stream("GET")

    def do_HEAD(self) -> None:
        self._handle_stream("HEAD")


class _SomaFMRelayServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass) -> None:
        super().__init__(server_address, RequestHandlerClass)
        self._active_lock = threading.Lock()
        self._active_clients: dict[int, socket.socket] = {}
        self._active_upstreams: dict[int, object] = {}
        self._closing = False

    @property
    def is_closing(self) -> bool:
        return self._closing

    def register_client(self, conn: socket.socket) -> bool:
        with self._active_lock:
            if self._closing:
                closing = True
            else:
                closing = False
                self._active_clients[id(conn)] = conn
        if closing:
            _close_socket(conn)
            return False
        return True

    def unregister_client(self, conn: socket.socket) -> None:
        with self._active_lock:
            self._active_clients.pop(id(conn), None)

    def register_upstream(self, resp: object) -> bool:
        with self._active_lock:
            if self._closing:
                closing = True
            else:
                closing = False
                self._active_upstreams[id(resp)] = resp
        if closing:
            _close_upstream(resp)
            return False
        return True

    def unregister_upstream(self, resp: object) -> None:
        with self._active_lock:
            self._active_upstreams.pop(id(resp), None)

    def close_active_connections(self) -> None:
        with self._active_lock:
            self._closing = True
            clients = list(self._active_clients.values())
            upstreams = list(self._active_upstreams.values())
            self._active_clients.clear()
            self._active_upstreams.clear()
        for resp in upstreams:
            _close_upstream(resp)
        for conn in clients:
            _close_socket(conn)

    def server_close(self) -> None:
        self.close_active_connections()
        super().server_close()

    def handle_error(self, request, client_address) -> None:
        if self._closing:
            return
        _, exc, _ = sys.exc_info()
        if exc is not None and (_is_client_disconnect(exc) or isinstance(exc, TimeoutError)):
            return
        super().handle_error(request, client_address)


def start_somafm_relay(
    host: str = SOMAFM_RELAY_HOST,
    port: int = SOMAFM_RELAY_PORT,
) -> int | None:
    """Start the localhost SomaFM HTTP relay if not already running.

    Idempotent and thread-safe. Returns the bound port, or None if binding failed.
    """
    global _relay_server, _relay_thread
    with _relay_lock:
        if _relay_server is not None:
            return int(_relay_server.server_address[1])
        try:
            server = _SomaFMRelayServer((host, port), _SomaFMRelayHandler)
        except OSError as exc:
            log.warning("Could not start SomaFM relay on %s:%s: %s", host, port, exc)
            return None
        bound_port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            name="somafm-relay",
            daemon=True,
        )
        _relay_server = server
        _relay_thread = thread
        thread.start()
        log.info("Started SomaFM HTTP relay on http://%s:%s", host, bound_port)
        return bound_port


def stop_somafm_relay() -> None:
    """Stop the localhost SomaFM HTTP relay if running. Idempotent and thread-safe."""
    global _relay_server, _relay_thread
    with _relay_lock:
        server = _relay_server
        thread = _relay_thread
        _relay_server = None
        _relay_thread = None

    if server is not None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.close_active_connections()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)


async def stop_somafm_relay_async() -> None:
    """Async wrapper for stop_somafm_relay that runs shutdown off the event loop."""
    await asyncio.to_thread(stop_somafm_relay)
