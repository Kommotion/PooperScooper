"""Unit tests for the localhost SomaFM HTTP relay and URL rewriter.

Completely offline: no live Discord, no live Lavalink, no live SomaFM network calls.
"""

from __future__ import annotations

import asyncio
import http.client
import socket
import threading
import time
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

import cogs.utils.somafm_relay as somafm_relay
from cogs.music import DEFAULT_RADIO_STATIONS
from cogs.utils.somafm_relay import (
    SOMAFM_RELAY_HOST,
    SOMAFM_RELAY_PORT,
    SOMAFM_UPSTREAM_USER_AGENT,
    _SomaFMRelayHandler,
    _SomaFMRelayServer,
    rewrite_somafm_stream_url,
    start_somafm_relay,
    stop_somafm_relay,
    stop_somafm_relay_async,
)


def test_rewrite_official_somafm_ice5_urls():
    somafm_stations = [s for s in DEFAULT_RADIO_STATIONS if "somafm.com" in s.url]
    assert len(somafm_stations) == 4
    for station in somafm_stations:
        slug = station.url.rsplit("/", 1)[-1]
        assert rewrite_somafm_stream_url(station.url) == (
            f"http://{SOMAFM_RELAY_HOST}:{SOMAFM_RELAY_PORT}/ice5/{slug}"
        )


def test_rewrite_http_and_other_ice_hosts():
    assert (
        rewrite_somafm_stream_url("http://ice5.somafm.com/groovesalad-128-mp3")
        == f"http://{SOMAFM_RELAY_HOST}:{SOMAFM_RELAY_PORT}/ice5/groovesalad-128-mp3"
    )
    assert (
        rewrite_somafm_stream_url("https://ice.somafm.com/dronezone-128-mp3")
        == f"http://{SOMAFM_RELAY_HOST}:{SOMAFM_RELAY_PORT}/ice/dronezone-128-mp3"
    )
    assert (
        rewrite_somafm_stream_url("https://ice1.somafm.com/christmas-128-mp3")
        == f"http://{SOMAFM_RELAY_HOST}:{SOMAFM_RELAY_PORT}/ice1/christmas-128-mp3"
    )
    assert (
        rewrite_somafm_stream_url("https://ice6.somafm.com/xmasrocks-128-mp3")
        == f"http://{SOMAFM_RELAY_HOST}:{SOMAFM_RELAY_PORT}/ice6/xmasrocks-128-mp3"
    )


@pytest.mark.parametrize(
    "unchanged",
    [
        "https://www.youtube.com/watch?v=jfKfPfyJRdk",
        "https://youtu.be/jfKfPfyJRdk",
        "bohemian rhapsody queen",
        "https://ice7.somafm.com/christmas-128-mp3",
        "https://evil.com/ice5/christmas-128-mp3",
        "https://somafm.com/christmas.pls",
        "https://ice5.somafm.com/../etc/passwd",
        "https://ice5.somafm.com/christmas-128-mp3?url=https://evil.com",
        "https://ice5.somafm.com/christmas/extra",
        "https://ice5.somafm.com:8443/christmas-128-mp3",
    ],
)
def test_rewrite_leaves_non_allowlisted_urls_and_queries_unchanged(unchanged):
    assert rewrite_somafm_stream_url(unchanged) == unchanged


class _FakeUpstreamResponse:
    def __init__(self, *, status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.status = status
        self.headers = headers or {}
        self._bio = BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self._bio.read(size)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_relay_allowlist_and_upstream_headers(monkeypatch):
    upstream_calls: list[dict] = []

    def fake_urlopen(req, timeout=None):
        upstream_calls.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "headers": {k.lower(): v for k, v in req.header_items()},
            }
        )
        return _FakeUpstreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/mpeg",
                "icy-name": "Christmas Lounge",
                "icy-metaint": "16000",
                "Accept-Ranges": "none",
            },
            body=b"" if req.get_method() == "HEAD" else b"MP3STREAMBYTES",
        )

    monkeypatch.setattr(somafm_relay, "urlopen", fake_urlopen)

    stop_somafm_relay()
    port = start_somafm_relay(port=0)
    assert port is not None and port > 0
    try:
        # Idempotent start returns same port.
        assert start_somafm_relay(port=0) == port

        # Allowlisted GET with Apache-HttpClient User-Agent succeeds and forwards headers.
        req = Request(
            f"http://127.0.0.1:{port}/ice5/christmas-128-mp3",
            headers={
                "User-Agent": "Apache-HttpClient/4.5.13 (Java/17.0.1)",
                "Icy-MetaData": "1",
                "Accept": "*/*",
            },
            method="GET",
        )
        with urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "audio/mpeg"
            assert resp.headers.get("icy-name") == "Christmas Lounge"
            assert resp.headers.get("icy-metaint") == "16000"
            assert resp.read() == b"MP3STREAMBYTES"

        assert len(upstream_calls) == 1
        assert upstream_calls[0]["url"] == "https://ice5.somafm.com/christmas-128-mp3"
        assert upstream_calls[0]["method"] == "GET"
        assert upstream_calls[0]["headers"]["user-agent"] == SOMAFM_UPSTREAM_USER_AGENT
        assert upstream_calls[0]["headers"]["icy-metadata"] == "1"

        # Allowlisted HEAD also works.
        head_req = Request(
            f"http://127.0.0.1:{port}/ice5/groovesalad-128-mp3",
            headers={"User-Agent": "Apache-HttpClient/4.5.13 (Java/17.0.1)"},
            method="HEAD",
        )
        with urlopen(head_req, timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "audio/mpeg"
            assert resp.read() == b""
        assert len(upstream_calls) == 2
        assert upstream_calls[1]["method"] == "HEAD"

        # Disallowed paths must NOT contact upstream and must return 4xx.
        from urllib.error import HTTPError

        for bad_path in (
            "/evil/christmas-128-mp3",
            "/ice7/christmas-128-mp3",
            "/ice5/christmas-128-mp3?url=https://evil.com",
            "/ice5/../etc/passwd",
            "/ice5/christmas/extra",
            "/",
        ):
            bad_req = Request(
                f"http://127.0.0.1:{port}{bad_path}",
                headers={"User-Agent": "Apache-HttpClient/4.5.13 (Java/17.0.1)"},
            )
            with pytest.raises(HTTPError) as exc_info:
                urlopen(bad_req, timeout=5)
            assert 400 <= exc_info.value.code < 500
        assert len(upstream_calls) == 2
    finally:
        stop_somafm_relay()
        # Idempotent stop.
        stop_somafm_relay()


class _FakeEphemeralUpstream:
    """Minimal raw-TCP fake upstream bound strictly to 127.0.0.1:0."""

    def __init__(self, handler_fn) -> None:
        self._handler_fn = handler_fn
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._client_threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._serve, daemon=True)
        self._accept_thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._run_conn, args=(conn,), daemon=True)
            self._client_threads.append(t)
            t.start()

    def _run_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            # Drain HTTP request headers.
            buf = b""
            while b"\r\n\r\n" not in buf:
                data = conn.recv(4096)
                if not data:
                    return
                buf += data
            self._handler_fn(conn, self._stop)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._accept_thread.join(timeout=2)
        for t in self._client_threads:
            t.join(timeout=2)


def _redirect_urlopen_to_upstream(monkeypatch, upstream_port: int) -> None:
    real_urlopen = somafm_relay.urlopen

    def redirected(req, timeout=None):
        parts = urlsplit(req.full_url)
        local_url = f"http://127.0.0.1:{upstream_port}{parts.path}"
        local_req = Request(local_url, headers=dict(req.header_items()), method=req.get_method())
        return real_urlopen(local_req, timeout=timeout)

    monkeypatch.setattr(somafm_relay, "urlopen", redirected)


def test_relay_handler_has_finite_timeout_and_nonblocking_server_close():
    assert isinstance(_SomaFMRelayHandler.timeout, (int, float))
    assert _SomaFMRelayHandler.timeout > 0
    assert _SomaFMRelayServer.daemon_threads is True
    assert _SomaFMRelayServer.block_on_close is False


def test_relay_mid_stream_timeout_does_not_inject_error_into_body(monkeypatch):
    def stall_after_first_chunk(conn: socket.socket, stop_event: threading.Event) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: audio/mpeg\r\n"
            b"icy-name: Test Stream\r\n"
            b"\r\n"
            b"AUDIO_FRAME_ONE"
        )
        # Hold socket open without sending more bytes so upstream read times out.
        stop_event.wait(timeout=3.0)

    upstream = _FakeEphemeralUpstream(stall_after_first_chunk)
    _redirect_urlopen_to_upstream(monkeypatch, upstream.port)
    monkeypatch.setattr(somafm_relay, "_UPSTREAM_TIMEOUT_SECONDS", 0.3)

    stop_somafm_relay()
    relay_port = start_somafm_relay(port=0)
    assert relay_port is not None and relay_port != SOMAFM_RELAY_PORT
    try:
        with urlopen(f"http://127.0.0.1:{relay_port}/ice5/christmas-128-mp3", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "audio/mpeg"
            body = resp.read()
        assert body == b"AUDIO_FRAME_ONE"
        assert b"502" not in body
        assert b"HTTP/" not in body
        assert b"<html" not in body.lower()
        assert b"bad gateway" not in body.lower()
    finally:
        stop_somafm_relay()
        upstream.close()


def test_relay_mid_stream_incomplete_read_does_not_inject_error_into_body(monkeypatch):
    def truncate_chunked_stream(conn: socket.socket, _stop_event: threading.Event) -> None:
        payload = b"CLEAN_MP3_BYTES"
        chunk_hex = f"{len(payload):x}".encode("ascii")
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: audio/mpeg\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"\r\n"
            + chunk_hex
            + b"\r\n"
            + payload
            + b"\r\n"
            + b"10\r\nPART"
        )
        # Close mid-chunk so http.client raises IncompleteRead on the next read.

    upstream = _FakeEphemeralUpstream(truncate_chunked_stream)
    _redirect_urlopen_to_upstream(monkeypatch, upstream.port)

    stop_somafm_relay()
    relay_port = start_somafm_relay(port=0)
    assert relay_port is not None and relay_port != SOMAFM_RELAY_PORT
    try:
        with urlopen(f"http://127.0.0.1:{relay_port}/ice5/groovesalad-128-mp3", timeout=5) as resp:
            assert resp.status == 200
            body = resp.read()
        assert body.startswith(b"CLEAN_MP3_BYTES")
        assert b"502" not in body
        assert b"HTTP/" not in body
        assert b"<html" not in body.lower()
    finally:
        stop_somafm_relay()
        upstream.close()


def test_relay_http_exception_before_headers_returns_502(monkeypatch):
    def close_without_status_line(conn: socket.socket, _stop_event: threading.Event) -> None:
        # Closing immediately triggers http.client.RemoteDisconnected (an HTTPException).
        return

    upstream = _FakeEphemeralUpstream(close_without_status_line)
    _redirect_urlopen_to_upstream(monkeypatch, upstream.port)

    stop_somafm_relay()
    relay_port = start_somafm_relay(port=0)
    assert relay_port is not None and relay_port != SOMAFM_RELAY_PORT
    try:
        with pytest.raises(HTTPError) as exc_info:
            urlopen(f"http://127.0.0.1:{relay_port}/ice5/christmas-128-mp3", timeout=5)
        assert exc_info.value.code == 502

        # Also verify explicit BadStatusLine / IncompleteRead before headers map to 502.
        for exc in (http.client.BadStatusLine("garbage"), http.client.IncompleteRead(b"partial")):
            def raise_exc(_req, timeout=None, _exc=exc):
                raise _exc

            monkeypatch.setattr(somafm_relay, "urlopen", raise_exc)
            with pytest.raises(HTTPError) as exc_info2:
                urlopen(f"http://127.0.0.1:{relay_port}/ice5/christmas-128-mp3", timeout=5)
            assert exc_info2.value.code == 502
    finally:
        stop_somafm_relay()
        upstream.close()


def test_relay_shutdown_closes_active_streaming_connection(monkeypatch):
    upstream_started = threading.Event()
    handler_threads: list[threading.Thread] = []
    orig_handle_stream = _SomaFMRelayHandler._handle_stream

    def tracking_handle_stream(self, method: str) -> None:
        handler_threads.append(threading.current_thread())
        return orig_handle_stream(self, method)

    monkeypatch.setattr(_SomaFMRelayHandler, "_handle_stream", tracking_handle_stream)

    def endless_stream(conn: socket.socket, stop_event: threading.Event) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: audio/mpeg\r\n"
            b"\r\n"
            b"LIVE_STREAM_START"
        )
        upstream_started.set()
        # Keep streaming open until the relay closes our connection or test tears down.
        while not stop_event.is_set():
            try:
                conn.settimeout(0.2)
                data = conn.recv(16)
                if data == b"":
                    break
            except TimeoutError:
                continue
            except OSError:
                break

    upstream = _FakeEphemeralUpstream(endless_stream)
    _redirect_urlopen_to_upstream(monkeypatch, upstream.port)

    stop_somafm_relay()
    relay_port = start_somafm_relay(port=0)
    assert relay_port is not None and relay_port != SOMAFM_RELAY_PORT
    try:
        conn = http.client.HTTPConnection("127.0.0.1", relay_port, timeout=5)
        conn.request("GET", "/ice5/christmas-128-mp3")
        resp = conn.getresponse()
        assert resp.status == 200
        initial = resp.read(len(b"LIVE_STREAM_START"))
        assert initial == b"LIVE_STREAM_START"
        assert upstream_started.wait(timeout=2)

        server = somafm_relay._relay_server
        assert server is not None
        assert len(server._active_clients) >= 1
        assert len(server._active_upstreams) >= 1
        assert len(handler_threads) == 1

        # Shutdown must promptly close the active client & upstream connections.
        t0 = time.monotonic()
        stop_somafm_relay()
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        assert len(server._active_clients) == 0
        assert len(server._active_upstreams) == 0

        # Handler thread must exit promptly once connections are closed.
        handler_threads[0].join(timeout=2.0)
        assert not handler_threads[0].is_alive()

        # Reading the rest of the response must end promptly (EOF or disconnect), not hang.
        try:
            trailing = resp.read()
            assert trailing == b""
        except OSError:
            pass
        finally:
            conn.close()
    finally:
        stop_somafm_relay()
        upstream.close()


def test_stop_somafm_relay_async_uses_to_thread(monkeypatch):
    called_via_to_thread: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        called_via_to_thread.append(func)
        return await real_to_thread(func, *args, **kwargs)

    stopped = {"called": False}

    def fake_stop():
        stopped["called"] = True

    monkeypatch.setattr(somafm_relay.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(somafm_relay, "stop_somafm_relay", fake_stop)

    asyncio.run(stop_somafm_relay_async())
    assert stopped["called"] is True
    assert fake_stop in called_via_to_thread
