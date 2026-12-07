"""Regression tests for TrackEnd events where Lavalink re-encodes the track.

Lavalink encodes playback position into the track's base64 `encoded` string on
every TrackEnd event, so a natural finish arrives with a different `encoded`
value than the track sent to play() or received in TrackStart (position 0).

Completely offline: pure asyncio + mocks, no live Discord, no Lavalink, no network.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
import wavelink

import cogs.music as music_module
from cogs.music import MusicEntry, track_identity, tracks_match
from tests.test_music_resilience import _Clock, _FakeCtx, _music, _setup_voice, playable


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    async def no_title(*_args, **_kwargs):
        return None

    monkeypatch.setattr(wavelink.Playable, "search", boom)
    monkeypatch.setattr(wavelink.Pool, "fetch_tracks", boom)
    monkeypatch.setattr(music_module, "fetch_radio_song_title", no_title)


def _make_playable(
    identifier: str,
    title: str | None = None,
    *,
    encoded: str | None = None,
    position: int = 0,
    length: int = 180_000,
    uri: str | None = None,
    source_name: str = "youtube",
) -> wavelink.Playable:
    default_uri = (
        f"https://open.spotify.com/track/{identifier}"
        if source_name == "spotify"
        else f"https://www.youtube.com/watch?v={identifier}"
    )
    return wavelink.Playable(
        data={
            "encoded": encoded or f"enc-{identifier}-pos-{position}",
            "info": {
                "identifier": identifier,
                "isSeekable": True,
                "author": "Artist",
                "length": length,
                "isStream": False,
                "position": position,
                "title": title or identifier,
                "uri": uri if uri is not None else default_uri,
                "sourceName": source_name,
            },
            "pluginInfo": {},
        }
    )


def _reencode_at_end(
    track: wavelink.Playable,
    *,
    encoded: str | None = None,
    position: int | None = None,
) -> wavelink.Playable:
    end_pos = track.length if position is None else position
    return _make_playable(
        track.identifier,
        track.title,
        encoded=encoded or f"{track.encoded}-reencoded-{end_pos}",
        position=end_pos,
        length=track.length,
        uri=track.uri,
        source_name=track.source,
    )


def test_reencoded_finished_event_advances_session():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        start_track = playable("yt-song-1", "Finished Song", length=180_000)
        ended_track = _reencode_at_end(start_track)
        assert ended_track.encoded != start_track.encoded
        assert ended_track.position == 180_000
        assert ended_track.identifier == start_track.identifier
        assert ended_track.uri == start_track.uri

        session = music._session(guild.id)
        session.current_entry = MusicEntry(start_track, ctx)
        session.active_lavalink_track = start_track
        session.playback_token = 1
        session.active_playback_token = 1
        session.signaled_playback_token = 0
        session.next_song.clear()

        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=ended_track, reason="finished")
        )

        assert session.next_song.is_set()
        assert session.signaled_playback_token == 1
        assert session.last_end_reason == "finished"

    asyncio.run(scenario())


def test_reencoded_duplicate_finished_event_does_not_signal_twice():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        start_track = playable("yt-dup-1", "Duplicate End Song", length=180_000)
        ended_first = _reencode_at_end(start_track, encoded="enc-dup-end-1", position=180_000)
        ended_second = _reencode_at_end(start_track, encoded="enc-dup-end-2", position=180_000)

        session = music._session(guild.id)
        session.current_entry = MusicEntry(start_track, ctx)
        session.active_lavalink_track = start_track
        session.playback_token = 4
        session.active_playback_token = 4
        session.signaled_playback_token = 0
        session.next_song.clear()

        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=ended_first, reason="finished")
        )
        assert session.next_song.is_set()
        assert session.signaled_playback_token == 4

        session.next_song.clear()
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(player=player, track=ended_second, reason="finished")
        )
        assert not session.next_song.is_set()
        assert session.signaled_playback_token == 4

    asyncio.run(scenario())


def test_reencoded_late_end_for_retired_old_track_is_still_ignored(caplog):
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        old_track = playable("old-track-1", "Old Song", length=180_000)
        new_track = playable("new-track-2", "New Song", length=200_000)
        old_reencoded = _reencode_at_end(old_track)
        assert old_reencoded.encoded != old_track.encoded

        session = music._session(guild.id)
        session.retired_tracks.append(old_track)
        session.current_entry = MusicEntry(new_track, ctx)
        session.active_lavalink_track = None
        session.playback_token = 2
        session.active_playback_token = 2
        session.signaled_playback_token = 0
        session.next_song.clear()
        # Simulate player.play(new_track) having overwritten player._previous.
        player._previous = new_track

        with caplog.at_level(logging.INFO, logger=music_module.__name__):
            # Case 1: before TrackStart sets active_lavalink_track, retired_tracks catches it.
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(
                    player=player, track=old_reencoded, reason="finished"
                )
            )
            assert not session.next_song.is_set()
            assert session.signaled_playback_token == 0

            # Case 2: after TrackStart sets active_lavalink_track, still ignored.
            session.active_lavalink_track = new_track
            await music.on_wavelink_track_end(
                wavelink.TrackEndEventPayload(
                    player=player, track=old_reencoded, reason="stopped"
                )
            )
            assert not session.next_song.is_set()
            assert session.signaled_playback_token == 0

        info_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert any(
            "42" in msg
            and "finished" in msg
            and "Old Song" in msg
            and "old-track-1" in msg
            and "New Song" in msg
            for msg in info_messages
        )

    asyncio.run(scenario())


def test_reencoded_suppressed_stopped_event_is_swallowed_once():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        active_track = playable("suppressed-1", "Stopped Song", length=180_000)
        reencoded_stopped = _reencode_at_end(active_track, position=45_000)
        assert reencoded_stopped.encoded != active_track.encoded

        session = music._session(guild.id)
        session.current_entry = MusicEntry(active_track, ctx)
        session.active_lavalink_track = active_track
        session.playback_token = 3
        session.active_playback_token = 3
        session.signaled_playback_token = 0
        session.next_song.clear()
        music._suppress_stopped_track(session)

        # First re-encoded stopped event matches suppressed_stopped_tracks and is swallowed.
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(
                player=player, track=reencoded_stopped, reason="stopped"
            )
        )
        assert not session.next_song.is_set()
        assert session.signaled_playback_token == 0
        assert session.suppressed_stopped_tracks == ()
        assert session.suppressed_stopped_token == 0

        # Suppression only applies once: a subsequent stopped event advances.
        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(
                player=player, track=reencoded_stopped, reason="stopped"
            )
        )
        assert session.next_song.is_set()
        assert session.signaled_playback_token == 3

    asyncio.run(scenario())


def test_reencoded_mirrored_spotify_to_youtube_track_advances():
    async def scenario():
        clock = _Clock(1000.0)
        music = _music(clock)
        guild, vc_chan, player = _setup_voice(guild_id=42)
        ctx = _FakeCtx(guild, voice_channel=vc_chan)

        spotify_entry_track = _make_playable(
            "sp-4b93D55xv3YCH5mT4p6HPn",
            "Mirrored Track",
            encoded="enc-spotify-original",
            position=0,
            length=210_000,
            source_name="spotify",
        )
        yt_active = _make_playable(
            "yt-KDxJlW6cxRk",
            "Mirrored Track (Official Audio)",
            encoded="enc-yt-start-pos-0",
            position=0,
            length=210_000,
            source_name="youtube",
        )
        yt_ended_reencoded = _reencode_at_end(
            yt_active,
            encoded="enc-yt-end-pos-210000",
            position=210_000,
        )
        assert yt_ended_reencoded.identifier != spotify_entry_track.identifier
        assert yt_ended_reencoded.encoded != yt_active.encoded

        session = music._session(guild.id)
        session.current_entry = MusicEntry(spotify_entry_track, ctx)
        session.active_lavalink_track = yt_active
        session.playback_token = 5
        session.active_playback_token = 5
        session.signaled_playback_token = 0
        session.next_song.clear()

        await music.on_wavelink_track_end(
            wavelink.TrackEndEventPayload(
                player=player, track=yt_ended_reencoded, reason="finished"
            )
        )

        assert session.next_song.is_set()
        assert session.signaled_playback_token == 5
        assert session.last_end_reason == "finished"

    asyncio.run(scenario())


def test_tracks_match_unit_cases():
    base = _make_playable("id-abc", "Song A", encoded="enc-1", position=0)
    reencoded = _reencode_at_end(base, encoded="enc-2", position=180_000)
    other = _make_playable("id-xyz", "Song B", encoded="enc-3", position=0)

    # Same object and re-encoded same identifier.
    assert tracks_match(base, base) is True
    assert tracks_match(base, reencoded) is True

    # Different everything.
    assert tracks_match(base, other) is False

    # None-safe on either or both sides.
    assert tracks_match(None, base) is False
    assert tracks_match(base, None) is False
    assert tracks_match(None, None) is False

    # Same identifier across source vs sourceName, and when either lacks source.
    with_source = SimpleNamespace(
        encoded="enc-a", identifier="shared-id", source="youtube", uri=None
    )
    with_source_name = SimpleNamespace(
        encoded="enc-b", identifier="shared-id", sourceName="youtube", uri=None
    )
    without_source = SimpleNamespace(encoded="enc-c", identifier="shared-id", uri=None)
    different_source = SimpleNamespace(
        encoded="enc-d", identifier="shared-id", source="spotify", uri=None
    )
    assert tracks_match(with_source, with_source_name) is True
    assert tracks_match(with_source, without_source) is True
    assert tracks_match(without_source, with_source_name) is True
    assert tracks_match(with_source, different_source) is False

    # Same URI only (different encoded and identifier).
    uri_left = SimpleNamespace(
        encoded="enc-u1", identifier="id-u1", source="http", uri="https://example.com/song.mp3"
    )
    uri_right = SimpleNamespace(
        encoded="enc-u2", identifier="id-u2", source="http", uri="https://example.com/song.mp3"
    )
    assert tracks_match(uri_left, uri_right) is True

    # Empty strings do not produce false matches.
    empty_left = SimpleNamespace(encoded="", identifier="", source="", uri="")
    empty_right = SimpleNamespace(encoded="", identifier="", source="", uri="")
    assert tracks_match(empty_left, empty_right) is False

    # track_identity remains unchanged (prefers encoded as dict key).
    assert track_identity(base) == ("encoded", "enc-1")
    assert track_identity(reencoded) == ("encoded", "enc-2")
