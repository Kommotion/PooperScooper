"""Offline unit tests for live radio song-title metadata fetchers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest

from cogs.utils.radio_metadata import (
    fetch_icy_title,
    fetch_radio_song_title,
    fetch_radioparadise_title,
    fetch_somafm_title,
    format_radio_song_title,
    is_youtube_station_url,
    parse_icy_metadata_block,
    parse_icy_stream_title,
    parse_radioparadise_payload,
    parse_somafm_songs_payload,
    radioparadise_channel,
    somafm_channel_slug,
    station_supports_live_titles,
)


def _build_icy_block(text: str) -> bytes:
    """Encode an ICY metadata block: 1 length byte (len/16) + NUL-padded payload."""
    if not text:
        return b"\x00"
    raw = text.encode("utf-8")
    blocks = (len(raw) + 15) // 16
    padded = raw.ljust(blocks * 16, b"\x00")
    return bytes([blocks]) + padded


class _FakeStreamReader:
    def __init__(self, data: bytes) -> None:
        self._buf = bytearray(data)

    async def readexactly(self, n: int) -> bytes:
        if len(self._buf) < n:
            raise asyncio.IncompleteReadError(bytes(self._buf), n)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_data=None,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        self.status = status
        self._json_data = json_data
        self.headers = headers or {}
        self.content = _FakeStreamReader(body)

    async def json(self, content_type=None):
        return self._json_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _FakeClientSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)

    async def close(self):
        return None


def test_somafm_slug_mapping_covers_all_20_configured_stations_and_relay():
    mts_path = Path(__file__).resolve().parents[1] / "server_configs" / "932057681307512922.json"
    data = json.loads(mts_path.read_text(encoding="utf-8"))
    somafm_urls = [
        row["url"]
        for row in data["music"]["radio_stations"]
        if "somafm.com" in row["url"]
    ]
    assert len(somafm_urls) == 20
    slugs = [somafm_channel_slug(u) for u in somafm_urls]
    assert slugs == [
        "christmas",
        "xmasrocks",
        "groovesalad",
        "dronezone",
        "fluid",
        "metal",
        "poptron",
        "thetrip",
        "dubstep",
        "indiepop",
        "u80s",
        "seventies",
        "reggae",
        "folkfwd",
        "digitalis",
        "secretagent",
        "illstreet",
        "deepspaceone",
        "lush",
        "bootliquor",
    ]
    # Also works on rewritten localhost relay URLs just in case.
    assert somafm_channel_slug("http://127.0.0.1:2335/ice5/groovesalad-128-mp3") == "groovesalad"
    assert somafm_channel_slug("https://strm112.1.fm/highvoltage_mobile_mp3") is None


def test_youtube_stations_are_omitted_and_make_no_network_calls():
    yt_urls = [
        "https://www.youtube.com/watch?v=4t4AQ15yj1M",
        "https://www.youtube.com/watch?v=5yx6BWlEVcY",
        "https://www.youtube.com/watch?v=7NOSDKb0HlU",
        "https://www.youtube.com/watch?v=4xDzrJKXOOY",
        "https://youtu.be/4xDzrJKXOOY",
    ]
    for url in yt_urls:
        assert is_youtube_station_url(url) is True
        assert station_supports_live_titles(url) is False

    def boom(_url, _kwargs):
        raise AssertionError("YouTube station must never trigger an HTTP request")

    session = _FakeClientSession(boom)
    for url in yt_urls:
        assert asyncio.run(fetch_radio_song_title(url, session=session)) is None
    assert session.calls == []


def test_parse_somafm_songs_json_fixture():
    fixture = {
        "id": "groovesalad",
        "songs": [
            {
                "title": "Teardrop",
                "artist": "Massive Attack",
                "album": "Mezzanine",
                "date": "1732990000",
            },
            {
                "title": "Previous Song",
                "artist": "Other Artist",
            },
        ],
    }
    assert parse_somafm_songs_payload(fixture) == "Massive Attack – Teardrop"
    assert parse_somafm_songs_payload({"id": "groovesalad", "songs": []}) is None
    assert parse_somafm_songs_payload({"songs": [{"artist": "", "title": "Only Title"}]}) is None
    assert parse_somafm_songs_payload(None) is None

    # End-to-end fetch_radio_song_title dispatches SomaFM URLs to somafm.com/songs/<slug>.json.
    session = _FakeClientSession(lambda _url, _kw: _FakeResponse(json_data=fixture))
    result = asyncio.run(
        fetch_radio_song_title("https://ice5.somafm.com/groovesalad-128-mp3", session=session)
    )
    assert result == "Massive Attack – Teardrop"
    assert len(session.calls) == 1
    assert session.calls[0][0] == "https://somafm.com/songs/groovesalad.json"


def test_parse_icy_stream_title_blocks_and_junk_filtering():
    # Standard "Artist - Title" with trailing NUL padding.
    block = b"StreamTitle='Iron Maiden - The Trooper';StreamUrl='';\x00\x00\x00"
    assert parse_icy_metadata_block(block) == "Iron Maiden – The Trooper"

    # Apostrophes inside artist and song title are preserved.
    apos_block = b"StreamTitle='Guns N' Roses - Sweet Child O' Mine';StreamUrl='';\x00"
    assert parse_icy_metadata_block(apos_block) == "Guns N' Roses – Sweet Child O' Mine"

    # HTML entities and extra whitespace are cleaned up.
    assert parse_icy_stream_title("  Simon &amp; Garfunkel  -  The Sound of Silence  ") == (
        "Simon & Garfunkel – The Sound of Silence"
    )

    # Numeric song titles and alphanumeric band names are allowed when paired cleanly.
    assert format_radio_song_title("Prince", "1999") == "Prince – 1999"
    assert format_radio_song_title("M83", "Midnight City") == "M83 – Midnight City"
    assert format_radio_song_title("blink-182", "All the Small Things") == "blink-182 – All the Small Things"

    # Junk titles, bare asset IDs, filenames, empty blocks, and station ads are rejected.
    for junk in (
        b"",
        b"\x00\x00\x00\x00",
        b"StreamTitle='';\x00",
        b"StreamTitle='STAR90S_99812';\x00",
        b"StreamTitle='181-star90s_128k.mp3';\x00",
        b"StreamTitle='00012345';\x00",
        b"StreamTitle='AD_BREAK_04 - SPOT_01';\x00",
        b"StreamTitle='181.FM - Commercial Free';\x00",
        b"StreamTitle='https://181.fm/promo';\x00",
        b"StreamTitle='BareTitleWithoutArtist';\x00",
    ):
        assert parse_icy_metadata_block(junk) is None


def test_fetch_icy_title_skips_empty_first_block_and_reads_second():
    metaint = 16
    stream_bytes = (
        b"A" * metaint
        + _build_icy_block("")  # empty first metadata block (common on 181.FM)
        + b"B" * metaint
        + _build_icy_block("StreamTitle='Foo Fighters - Everlong';StreamUrl='';")
    )
    session = _FakeClientSession(
        lambda _url, _kw: _FakeResponse(
            status=200,
            headers={"icy-metaint": str(metaint)},
            body=stream_bytes,
        )
    )
    title = asyncio.run(fetch_icy_title("https://strm112.1.fm/highvoltage_mobile_mp3", session=session))
    assert title == "Foo Fighters – Everlong"
    assert session.calls[0][1]["headers"]["Icy-MetaData"] == "1"


def test_radioparadise_api_preferred_and_icy_fallback():
    assert radioparadise_channel("https://stream.radioparadise.com/mp3-192") == 0
    assert radioparadise_channel("https://stream.radioparadise.com/mellow-192") == 1
    assert parse_radioparadise_payload({"artist": "Robert Plant", "title": "Poison"}) == "Robert Plant – Poison"

    # API succeeds -> no ICY stream request made.
    session_ok = _FakeClientSession(
        lambda _url, _kw: _FakeResponse(json_data={"artist": "Robert Plant", "title": "Poison"})
    )
    result = asyncio.run(
        fetch_radio_song_title("https://stream.radioparadise.com/mp3-192", session=session_ok)
    )
    assert result == "Robert Plant – Poison"
    assert [url for url, _ in session_ok.calls] == [
        "https://api.radioparadise.com/api/now_playing?chan=0"
    ]

    # API fails (500) -> falls back cleanly to ICY on the stream URL.
    metaint = 8
    icy_body = b"X" * metaint + _build_icy_block("StreamTitle='Radiohead - Karma Police';")

    def api_fail_then_icy(url: str, _kw):
        if "api.radioparadise.com" in url:
            return _FakeResponse(status=500)
        return _FakeResponse(status=200, headers={"icy-metaint": str(metaint)}, body=icy_body)

    session_fb = _FakeClientSession(api_fail_then_icy)
    result_fb = asyncio.run(
        fetch_radio_song_title("https://stream.radioparadise.com/mp3-192", session=session_fb)
    )
    assert result_fb == "Radiohead – Karma Police"
    assert len(session_fb.calls) == 2


def test_fetch_failures_return_none_silently():
    def raise_err(_url, _kw):
        raise aiohttp.ClientError("connection reset")

    session = _FakeClientSession(raise_err)
    assert asyncio.run(fetch_somafm_title("groovesalad", session=session)) is None
    assert asyncio.run(fetch_radioparadise_title(0, session=session)) is None
    assert asyncio.run(fetch_icy_title("http://listen.181fm.com/181-hardrock_128k.mp3", session=session)) is None


def test_fetch_radio_song_title_returns_none_when_icy_missing_or_empty():
    # Stream without icy-metaint header (e.g. IMER Tropicalisima / La Popular) -> None, no raise.
    no_icy_session = _FakeClientSession(
        lambda _u, _kw: _FakeResponse(status=200, headers={"content-type": "audio/mpeg"})
    )
    assert asyncio.run(
        fetch_radio_song_title("https://s2.mexside.net/8022/stream", session=no_icy_session)
    ) is None

    # Stream with icy-metaint header but empty StreamTitle=''; -> None, no raise.
    class _EmptyMetaReader:
        def __init__(self) -> None:
            self._chunks = [b"x" * 16, bytes([2]), b"StreamTitle='';".ljust(32, b"\x00")]

        async def readexactly(self, n: int) -> bytes:
            chunk = self._chunks.pop(0)
            assert len(chunk) == n
            return chunk

    class _EmptyIcyResponse(_FakeResponse):
        def __init__(self) -> None:
            super().__init__(status=200, headers={"icy-metaint": "16"})
            self.content = _EmptyMetaReader()

    empty_icy_session = _FakeClientSession(lambda _u, _kw: _EmptyIcyResponse())
    assert asyncio.run(
        fetch_radio_song_title("https://s2.mexside.net/8026/stream", session=empty_icy_session)
    ) is None


def test_icy_somafm_and_radioparadise_time_out_without_blocking_event_loop():
    """C) Hung ICY readexactly / SomaFM / Radio Paradise bodies hit strict total timeout off-loop."""

    class _HungStreamReader:
        async def readexactly(self, _n: int) -> bytes:
            await asyncio.sleep(60)
            return b""

    class _HungIcyResponse(_FakeResponse):
        def __init__(self) -> None:
            super().__init__(status=200, headers={"icy-metaint": "16"})
            self.content = _HungStreamReader()

    class _HungJsonResponse(_FakeResponse):
        async def json(self, content_type=None):
            await asyncio.sleep(60)
            return {}

    async def scenario():
        ticks = 0
        stop_ticker = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not stop_ticker.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        try:
            icy_session = _FakeClientSession(lambda _u, _kw: _HungIcyResponse())
            assert await asyncio.wait_for(
                fetch_icy_title("https://strm112.1.fm/highvoltage_mobile_mp3", session=icy_session, timeout=0.08),
                timeout=1.0,
            ) is None

            somafm_session = _FakeClientSession(lambda _u, _kw: _HungJsonResponse())
            assert await asyncio.wait_for(
                fetch_somafm_title("groovesalad", session=somafm_session, timeout=0.08),
                timeout=1.0,
            ) is None

            rp_session = _FakeClientSession(lambda _u, _kw: _HungJsonResponse())
            assert await asyncio.wait_for(
                fetch_radioparadise_title(0, session=rp_session, timeout=0.08),
                timeout=1.0,
            ) is None

            assert ticks >= 5, f"Event loop appeared blocked during metadata timeouts (ticks={ticks})"
        finally:
            stop_ticker.set()
            await ticker_task

    asyncio.run(scenario())


def test_raw_socket_shoutcast_v1_fallback_enforces_total_timeout_without_blocking_loop():
    """C) Slow/trickling Shoutcast v1 raw socket hits total deadline in a thread without blocking loop."""
    import socket
    import threading
    import time

    stop_server = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]

    def server_loop():
        while not stop_server.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                conn.settimeout(0.5)
                try:
                    conn.recv(1024)
                except OSError:
                    pass
                # Send ICY 200 OK headers, then trickle 1 byte every 30ms forever
                # (would defeat a naive per-recv socket timeout!).
                conn.sendall(b"ICY 200 OK\r\nicy-metaint: 8192\r\n\r\n")
                while not stop_server.is_set():
                    try:
                        conn.sendall(b"A")
                    except OSError:
                        break
                    time.sleep(0.03)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    thread = threading.Thread(target=server_loop, daemon=True)
    thread.start()

    async def scenario():
        ticks = 0
        stop_ticker = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not stop_ticker.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        def bad_status(_url, _kw):
            raise aiohttp.http_exceptions.BadStatusLine("ICY 200 OK")

        ticker_task = asyncio.create_task(ticker())
        try:
            session = _FakeClientSession(bad_status)
            started = time.monotonic()
            result = await asyncio.wait_for(
                fetch_icy_title(f"http://127.0.0.1:{port}/stream", session=session, timeout=0.18),
                timeout=1.5,
            )
            elapsed = time.monotonic() - started
            assert result is None
            assert elapsed < 0.8
            assert ticks >= 5, f"Event loop blocked during raw-socket ICY fallback (ticks={ticks})"
        finally:
            stop_ticker.set()
            await ticker_task

    try:
        asyncio.run(scenario())
    finally:
        stop_server.set()
        srv.close()
        thread.join(timeout=1.0)
