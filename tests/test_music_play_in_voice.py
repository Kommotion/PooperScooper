"""Play in voice message context menu tests. Mocked only: no Discord, no Lavalink."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest
import wavelink
from discord.ext import commands

from cogs.music import (
    BOT_SPAM_CHANNEL_NAME,
    MTS_GUILD_ID,
    PLAY_IN_VOICE_NAME,
    ChannelContext,
    EphemeralContext,
    Music,
    PlayableTarget,
    first_playable_from_message,
    play_in_voice_card_channel,
)


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("live Lavalink call")

    monkeypatch.setattr(wavelink.Playable, "search", boom)


class _FakeChannel:
    def __init__(self, name: str = "general", channel_id: int = 1, can_send: bool = True) -> None:
        self.name = name
        self.id = channel_id
        self.mention = f"#{name}"
        self.sent = []
        self._can_send = can_send

    def permissions_for(self, _member):
        return SimpleNamespace(send_messages=self._can_send)

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return SimpleNamespace(args=args, kwargs=kwargs)


class _FakeResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.defer_kwargs = None

    def is_done(self) -> bool:
        return self.deferred

    async def defer(self, **kwargs):
        self.deferred = True
        self.defer_kwargs = kwargs


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return SimpleNamespace(args=args, kwargs=kwargs)


class _FakeTyping:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _FakeCtx:
    def __init__(self, guild, channel, author, interaction) -> None:
        self.guild = guild
        self.channel = channel
        self.author = author
        self.interaction = interaction
        self.message = SimpleNamespace(author=author)
        self.sent = []

    def typing(self):
        return _FakeTyping()

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return SimpleNamespace(args=args, kwargs=kwargs)


def _fake_interaction(*, guild, channel, in_voice: bool = True):
    voice = SimpleNamespace(channel=SimpleNamespace(id=999, name="Voice")) if in_voice else None
    user = SimpleNamespace(id=7, voice=voice)
    return SimpleNamespace(
        guild=guild,
        channel=channel,
        user=user,
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


def _fake_music() -> Music:
    music = Music.__new__(Music)
    music._sessions = {}
    music._lavalink_ready = lambda: True
    return music


# --- first_playable_from_message --------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
        "https://spotify.link/abc123",
        "https://soundcloud.com/artist/track-name",
        "https://m.soundcloud.com/artist/track-name",
        "https://on.soundcloud.com/xyz99",
    ],
)
def test_first_playable_from_message_supported_hosts(url: str):
    msg = SimpleNamespace(content=f"listen to {url}", attachments=[])
    assert first_playable_from_message(msg) == PlayableTarget(url=url, label=None)


def test_first_playable_from_message_first_link_wins_and_non_music_skipped():
    msg = SimpleNamespace(
        content="check https://example.com/blog then https://youtu.be/first111 and https://open.spotify.com/track/222",
        attachments=[],
    )
    assert first_playable_from_message(msg) == PlayableTarget(
        url="https://youtu.be/first111",
        label=None,
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://notyoutube.com/watch?v=123",
        "https://youtube.com.evil.example/watch?v=123",
        "https://notsoundcloud.com/a/b",
        "https://open.spotify.com.evil.example/track/123",
    ],
)
def test_first_playable_from_message_rejects_lookalike_hosts(bad_url: str):
    msg = SimpleNamespace(content=bad_url, attachments=[])
    assert first_playable_from_message(msg) is None


def test_first_playable_from_message_angle_brackets_and_trailing_punctuation():
    msg1 = SimpleNamespace(content="<https://youtu.be/abc123>.", attachments=[])
    assert first_playable_from_message(msg1) == PlayableTarget(url="https://youtu.be/abc123", label=None)

    msg2 = SimpleNamespace(content="(https://open.spotify.com/track/123),!?", attachments=[])
    assert first_playable_from_message(msg2) == PlayableTarget(
        url="https://open.spotify.com/track/123",
        label=None,
    )


def test_first_playable_from_message_audio_attachments_and_priority():
    by_ct = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/1/2/clip.bin",
        filename="clip.bin",
        content_type="AUDIO/MPEG; charset=utf-8",
    )
    msg_ct = SimpleNamespace(content="", attachments=[by_ct])
    assert first_playable_from_message(msg_ct) == PlayableTarget(
        url="https://cdn.discordapp.com/attachments/1/2/clip.bin",
        label="clip.bin",
    )

    by_ext = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/1/2/song.flac",
        filename="song.flac",
        content_type=None,
    )
    msg_ext = SimpleNamespace(content=None, attachments=[by_ext])
    assert first_playable_from_message(msg_ext) == PlayableTarget(
        url="https://cdn.discordapp.com/attachments/1/2/song.flac",
        label="song.flac",
    )

    # Content link wins over attachment.
    msg_both = SimpleNamespace(
        content="https://youtu.be/winner1",
        attachments=[by_ext],
    )
    assert first_playable_from_message(msg_both) == PlayableTarget(
        url="https://youtu.be/winner1",
        label=None,
    )

    # Non-audio attachment ignored.
    png = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/1/2/pic.png",
        filename="pic.png",
        content_type="image/png",
    )
    assert first_playable_from_message(SimpleNamespace(content="", attachments=[png])) is None


def test_first_playable_from_message_empty_or_missing_attrs():
    assert first_playable_from_message(None) is None
    assert first_playable_from_message(SimpleNamespace()) is None
    assert first_playable_from_message(SimpleNamespace(content=None, attachments=[])) is None


# --- play_in_voice_card_channel ---------------------------------------------


def test_play_in_voice_card_channel_mts_and_other_guilds():
    invoking = _FakeChannel("general", 10)
    bot_spam = _FakeChannel(BOT_SPAM_CHANNEL_NAME, 20)
    mts_guild = SimpleNamespace(id=MTS_GUILD_ID, text_channels=[invoking, bot_spam], me=SimpleNamespace(id=1))
    assert play_in_voice_card_channel(mts_guild, invoking) is bot_spam

    decorated = _FakeChannel("🤖｜bot-spam", 21)
    mts_decorated = SimpleNamespace(id=MTS_GUILD_ID, text_channels=[invoking, decorated], me=SimpleNamespace(id=1))
    assert play_in_voice_card_channel(mts_decorated, invoking) is decorated

    mts_missing = SimpleNamespace(id=MTS_GUILD_ID, text_channels=[invoking], me=SimpleNamespace(id=1))
    assert play_in_voice_card_channel(mts_missing, invoking) is None

    other_guild = SimpleNamespace(id=42, text_channels=[invoking, bot_spam], me=SimpleNamespace(id=1))
    assert play_in_voice_card_channel(other_guild, invoking) is invoking


# --- ChannelContext ---------------------------------------------------------


def test_channel_context_override():
    default_ch = _FakeChannel("general", 1)
    override_ch = _FakeChannel("bot-spam", 2)
    base = SimpleNamespace(channel=default_ch, guild=SimpleNamespace(id=42))

    ctx_default = ChannelContext(base)
    assert ctx_default.channel is default_ch
    asyncio.run(ctx_default.send("hello"))
    assert len(default_ch.sent) == 1
    assert len(override_ch.sent) == 0

    ctx_override = ChannelContext(base, channel=override_ch)
    assert ctx_override.channel is override_ch
    asyncio.run(ctx_override.send("card"))
    assert len(override_ch.sent) == 1
    assert len(default_ch.sent) == 1


# --- play_in_voice callback -------------------------------------------------


def test_play_in_voice_nothing_playable(monkeypatch):
    music = _fake_music()
    play_calls = []

    async def fake_play(*args, **kwargs):
        play_calls.append((args, kwargs))

    music._play = fake_play
    invoking = _FakeChannel("general", 10)
    guild = SimpleNamespace(id=42, text_channels=[invoking], me=SimpleNamespace(id=1))
    interaction = _fake_interaction(guild=guild, channel=invoking, in_voice=True)
    message = SimpleNamespace(content="just text and https://example.com", attachments=[])

    asyncio.run(music.play_in_voice(interaction, message))

    assert interaction.response.deferred is True
    assert interaction.response.defer_kwargs == {"ephemeral": True, "thinking": True}
    assert play_calls == []
    assert len(interaction.followup.sent) == 1
    args, kwargs = interaction.followup.sent[0]
    assert "Nothing playable" in args[0]
    assert kwargs["ephemeral"] is True


def test_play_in_voice_user_not_in_voice():
    music = _fake_music()
    play_calls = []

    async def fake_play(*args, **kwargs):
        play_calls.append((args, kwargs))

    music._play = fake_play
    invoking = _FakeChannel("general", 10)
    guild = SimpleNamespace(id=42, text_channels=[invoking], me=SimpleNamespace(id=1))
    interaction = _fake_interaction(guild=guild, channel=invoking, in_voice=False)
    message = SimpleNamespace(content="https://youtu.be/dQw4w9WgXcQ", attachments=[])

    asyncio.run(music.play_in_voice(interaction, message))

    assert play_calls == []
    assert len(interaction.followup.sent) == 1
    args, kwargs = interaction.followup.sent[0]
    assert "Join a voice channel" in args[0]
    assert kwargs["ephemeral"] is True


def test_play_in_voice_mts_missing_bot_spam():
    music = _fake_music()
    play_calls = []

    async def fake_play(*args, **kwargs):
        play_calls.append((args, kwargs))

    music._play = fake_play
    invoking = _FakeChannel("general", 10)
    mts_guild = SimpleNamespace(id=MTS_GUILD_ID, text_channels=[invoking], me=SimpleNamespace(id=1))
    interaction = _fake_interaction(guild=mts_guild, channel=invoking, in_voice=True)
    message = SimpleNamespace(content="https://youtu.be/dQw4w9WgXcQ", attachments=[])

    asyncio.run(music.play_in_voice(interaction, message))

    assert play_calls == []
    assert len(interaction.followup.sent) == 1
    args, kwargs = interaction.followup.sent[0]
    assert "bot-spam" in args[0]
    assert kwargs["ephemeral"] is True


def test_play_in_voice_success_routing_and_queued_reply(monkeypatch):
    music = _fake_music()
    play_calls = []

    async def fake_join(_ctx):
        return None

    async def fake_play(ctx, url, **kwargs):
        play_calls.append((ctx, url, kwargs))
        await kwargs["queued_reply"]([SimpleNamespace(title="Test Song")], 1, 0)

    music._join_author_voice = fake_join
    music._play = fake_play

    async def fake_from_interaction(interaction):
        return _FakeCtx(interaction.guild, interaction.channel, interaction.user, interaction)

    monkeypatch.setattr(commands.Context, "from_interaction", fake_from_interaction)

    # Non-MTS guild: entry_ctx posts to invoking channel.
    invoking_other = _FakeChannel("general", 10)
    other_guild = SimpleNamespace(id=42, text_channels=[invoking_other], me=SimpleNamespace(id=1))
    inter_other = _fake_interaction(guild=other_guild, channel=invoking_other, in_voice=True)
    msg = SimpleNamespace(content="https://youtu.be/dQw4w9WgXcQ", attachments=[])

    asyncio.run(music.play_in_voice(inter_other, msg))

    assert len(play_calls) == 1
    ctx_arg, url_arg, kwargs = play_calls[0]
    assert isinstance(ctx_arg, EphemeralContext)
    assert url_arg == "https://youtu.be/dQw4w9WgXcQ"
    entry_ctx = kwargs["entry_ctx"]
    assert isinstance(entry_ctx, ChannelContext)
    assert entry_ctx.channel is invoking_other
    asyncio.run(entry_ctx.send("Now playing"))
    assert len(invoking_other.sent) == 1
    assert len(inter_other.followup.sent) == 1
    reply_args, reply_kwargs = inter_other.followup.sent[0]
    assert reply_args[0] == "Queued: Test Song"
    assert reply_kwargs["ephemeral"] is True

    # MTS guild: entry_ctx posts to bot-spam, never to invoking channel.
    play_calls.clear()
    invoking_mts = _FakeChannel("general", 10)
    bot_spam = _FakeChannel("bot-spam", 20)
    mts_guild = SimpleNamespace(id=MTS_GUILD_ID, text_channels=[invoking_mts, bot_spam], me=SimpleNamespace(id=1))
    inter_mts = _fake_interaction(guild=mts_guild, channel=invoking_mts, in_voice=True)

    asyncio.run(music.play_in_voice(inter_mts, msg))

    assert len(play_calls) == 1
    mts_entry_ctx = play_calls[0][2]["entry_ctx"]
    assert isinstance(mts_entry_ctx, ChannelContext)
    assert mts_entry_ctx.channel is bot_spam
    asyncio.run(mts_entry_ctx.send("Now playing"))
    assert len(bot_spam.sent) == 1
    assert len(invoking_mts.sent) == 0


def test_play_in_voice_menu_metadata():
    assert inspect.iscoroutinefunction(Music.play_in_voice)
    assert PLAY_IN_VOICE_NAME == "Play in voice"
