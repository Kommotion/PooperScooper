"""Unit tests for the localhost SomaFM HTTP relay and URL rewriter.

Completely offline: no live Discord, no live Lavalink, no live SomaFM network calls.
"""

from __future__ import annotations

from io import BytesIO
from urllib.request import Request, urlopen

import pytest

import cogs.utils.somafm_relay as somafm_relay
from cogs.music import DEFAULT_RADIO_STATIONS
from cogs.utils.somafm_relay import (
    SOMAFM_RELAY_HOST,
    SOMAFM_RELAY_PORT,
    SOMAFM_UPSTREAM_USER_AGENT,
    rewrite_somafm_stream_url,
    start_somafm_relay,
    stop_somafm_relay,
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
