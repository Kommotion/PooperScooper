"""Tests for the Add to Quotes context menu cog and quote card renderer."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from io import BytesIO
import json
from types import SimpleNamespace

import discord
from PIL import Image
import pytest

from PooperScooper import initial_extensions
import cogs.quotes as quotes_mod
from cogs.quotes import (
    ADD_TO_QUOTES_NAME,
    MTS_DEFAULT_QUOTES_CHANNEL_ID,
    MTS_GUILD_ID,
    Quotes,
    build_quote_embed,
    format_quote_timestamp,
    resolve_quotes_channel_id,
)
import cogs.utils.quote_card as quote_card_mod
from cogs.utils.quote_card import (
    AVATAR_WIDTH,
    BG_COLOR,
    CARD_HEIGHT,
    CARD_WIDTH,
    QUOTE_FONT_SIZES,
    TEXT_WIDTH,
    _emoji_font,
    _quote_font,
    _truncate_lines,
    measure_mixed_text,
    render_quote_card,
    sanitize_quote_text,
    wrap_quote_text,
)
from cogs.utils.server_config import ServerConfig


def _make_png_bytes(color: tuple[int, int, int] = (220, 60, 40), size: tuple[int, int] = (256, 256)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeAvatar:
    def __init__(self, url: str = "https://cdn.discordapp.com/avatars/1/abc.png", data: bytes | None = None, fail: bool = False):
        self.url = url
        self._data = data if data is not None else _make_png_bytes((200, 120, 80))
        self._fail = fail

    def with_size(self, _size: int):
        return self

    def with_format(self, _fmt: str):
        return self

    async def read(self) -> bytes:
        if self._fail:
            raise RuntimeError("avatar download failed")
        return self._data


class _FakeChannel:
    def __init__(
        self,
        name: str = "quotes",
        channel_id: int = MTS_DEFAULT_QUOTES_CHANNEL_ID,
        *,
        guild_id: int | None = None,
        send_messages: bool = True,
        embed_links: bool = True,
        attach_files: bool = True,
        fail_send: bool = False,
        channel_type: discord.ChannelType = discord.ChannelType.text,
    ) -> None:
        self.name = name
        self.id = channel_id
        self.mention = f"<#{channel_id}>"
        self.guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
        self.type = channel_type
        self._perms = SimpleNamespace(
            send_messages=send_messages,
            embed_links=embed_links,
            attach_files=attach_files,
        )
        self._fail_send = fail_send
        self.sent: list[tuple[tuple, dict]] = []
        self._next_msg_id = 700000

    def permissions_for(self, _member):
        return self._perms

    async def send(self, *args, **kwargs):
        if self._fail_send:
            raise RuntimeError("discord send failed")
        self._next_msg_id += 1
        msg_id = self._next_msg_id
        guild_id = self.guild.id if self.guild is not None else MTS_GUILD_ID
        posted = SimpleNamespace(
            id=msg_id,
            jump_url=f"https://discord.com/channels/{guild_id}/{self.id}/{msg_id}",
        )
        self.sent.append((args, kwargs))
        return posted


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
        self.sent: list[tuple[tuple, dict]] = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return SimpleNamespace(args=args, kwargs=kwargs)


class _FakeTree:
    def __init__(self) -> None:
        self.commands: dict[tuple[str, discord.AppCommandType], object] = {}

    def add_command(self, cmd) -> None:
        self.commands[(cmd.name, cmd.type)] = cmd

    def remove_command(self, name: str, *, type: discord.AppCommandType) -> None:
        self.commands.pop((name, type), None)


class _FakeBot:
    def __init__(self, channels: dict[int, object] | None = None, fetch_channels: dict[int, object] | None = None) -> None:
        self.tree = _FakeTree()
        self._channels = dict(channels or {})
        self._fetch_channels = dict(fetch_channels or {})

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        if channel_id in self._fetch_channels:
            return self._fetch_channels[channel_id]
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel")


def _fake_author(
    *,
    display_name: str = "Kommotion",
    name: str = "kommotion",
    avatar: _FakeAvatar | None = None,
):
    av = avatar if avatar is not None else _FakeAvatar()
    return SimpleNamespace(
        display_name=display_name,
        global_name=display_name,
        name=name,
        guild_avatar=None,
        display_avatar=av,
    )


def _fake_message(
    *,
    message_id: int = 555001,
    content: str = "I'm only having one drink tonight.",
    clean_content: str | None = None,
    attachments: list | None = None,
    embeds: list | None = None,
    author=None,
    channel_name: str = "general",
    guild_id: int = MTS_GUILD_ID,
    channel_id: int = 123456,
    msg_type: discord.MessageType = discord.MessageType.default,
):
    return SimpleNamespace(
        id=message_id,
        content=content,
        clean_content=content if clean_content is None else clean_content,
        attachments=list(attachments or []),
        embeds=list(embeds or []),
        author=author or _fake_author(),
        channel=SimpleNamespace(id=channel_id, name=channel_name),
        jump_url=f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}",
        created_at=datetime(2026, 12, 19, 0, 52, tzinfo=timezone.utc),
        type=msg_type,
    )


def _fake_interaction(*, guild_id: int = MTS_GUILD_ID, quoter_name: str = "Nick", channel_name: str = "general"):
    guild = SimpleNamespace(
        id=guild_id,
        me=SimpleNamespace(id=999),
        get_channel=lambda _cid: None,
        get_thread=lambda _cid: None,
    )
    user = SimpleNamespace(id=42, display_name=quoter_name, name=quoter_name.lower())
    return SimpleNamespace(
        guild=guild,
        guild_id=guild_id,
        channel=SimpleNamespace(id=123456, name=channel_name),
        user=user,
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


def _assert_no_mentions(allowed_mentions) -> None:
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.users is False


# --- Renderer & wrapping tests ----------------------------------------------


def test_render_quote_card_valid_png_size_grayscale_and_fade():
    # Saturated bright color so grayscale conversion and fade are unmistakable.
    avatar_bytes = _make_png_bytes((255, 40, 20), size=(256, 256))
    png = render_quote_card(
        "I'm only having one drink tonight.",
        "Kommotion",
        "kommotion",
        "general",
        avatar_bytes,
    )

    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    img = Image.open(BytesIO(png))
    assert img.size == (CARD_WIDTH, CARD_HEIGHT)

    # Left edge should be pure grayscale (R == G == B) and brighter than background.
    left_pixel = img.getpixel((10, CARD_HEIGHT // 2))
    assert left_pixel[0] == left_pixel[1] == left_pixel[2]
    assert left_pixel[0] > BG_COLOR[0] + 40

    # Near the right edge of the avatar area, pixels should blend close to BG_COLOR.
    mid_pixel = img.getpixel((AVATAR_WIDTH // 2, CARD_HEIGHT // 2))
    fade_edge_pixel = img.getpixel((AVATAR_WIDTH - 12, CARD_HEIGHT // 2))
    assert left_pixel[0] > mid_pixel[0] > fade_edge_pixel[0]
    for channel_idx in range(3):
        assert abs(fade_edge_pixel[channel_idx] - BG_COLOR[channel_idx]) <= 5


def test_render_quote_card_handles_long_text_newlines_emoji_custom_emoji_and_none_avatar():
    long_text = (
        "Line one with unicode emoji 😂🔥👍 and custom <:pogchamp:123456> <a:party:999>\n\n"
        + ("This is a very long memorable quote that keeps going and going. " * 25)
    )
    png_none = render_quote_card(long_text, "Nick 🎉", "nick", "#general", None)
    img_none = Image.open(BytesIO(png_none))
    assert img_none.size == (CARD_WIDTH, CARD_HEIGHT)

    # Corrupt avatar bytes should also fall back gracefully without crashing.
    png_bad = render_quote_card("Short quote", "Nick", "nick", "general", b"not-an-image")
    img_bad = Image.open(BytesIO(png_bad))
    assert img_bad.size == (CARD_WIDTH, CARD_HEIGHT)

    assert sanitize_quote_text("hi <:wave:111> <a:spin:222>") == "hi :wave: :spin:"


def test_wrap_quote_text_respects_width_newlines_and_hard_breaks_long_words():
    font = _quote_font(28)
    max_width = 220

    text = "Short line\nAnother line with several words that should wrap cleanly\n" + ("A" * 60)
    lines = wrap_quote_text(text, font, max_width)

    assert len(lines) >= 4
    assert lines[0] == "Short line"
    for line in lines:
        assert measure_mixed_text(line, font) <= max_width + 1


def test_long_quote_truncation_appends_ellipsis_and_keeps_emoji_clusters(monkeypatch):
    smallest_size = QUOTE_FONT_SIZES[-1]
    font = _quote_font(smallest_size)
    efont = _emoji_font(smallest_size)

    # Full-width final line still gets shortened so the trailing ellipsis fits.
    long_quote = "word " * 400
    wrapped = wrap_quote_text(long_quote, font, TEXT_WIDTH, emoji_font=efont)
    assert len(wrapped) > 8
    truncated = _truncate_lines(wrapped, font, TEXT_WIDTH, 8, emoji_font=efont)
    assert len(truncated) == 8
    assert truncated[-1].endswith("…")
    assert measure_mixed_text(truncated[-1], font, efont) <= TEXT_WIDTH

    # Rendering the full card exercises truncation and produces a final line ending with "…".
    observed: list[list[str]] = []
    real_truncate = quote_card_mod._truncate_lines

    def spy_truncate(*args, **kwargs):
        result = real_truncate(*args, **kwargs)
        observed.append(result)
        return result

    monkeypatch.setattr(quote_card_mod, "_truncate_lines", spy_truncate)
    png = render_quote_card(long_quote, "Talker", "talker", "rant", None)
    img = Image.open(BytesIO(png))
    assert img.size == (CARD_WIDTH, CARD_HEIGHT)
    assert len(observed) == 1
    assert observed[0][-1].endswith("…")
    assert measure_mixed_text(observed[0][-1], font, efont) <= TEXT_WIDTH

    # Multi-codepoint emoji cluster at the cut boundary is removed intact, never split.
    cluster = "👨‍👩‍👧‍👦"
    emoji_line = "word " + cluster
    tight_width = int(measure_mixed_text(emoji_line, font, efont))
    emoji_truncated = _truncate_lines(
        [emoji_line, "dropped line"],
        font,
        tight_width,
        1,
        emoji_font=efont,
    )
    assert emoji_truncated[0].endswith("…")
    assert "\u200d" not in emoji_truncated[0]
    assert measure_mixed_text(emoji_truncated[0], font, efont) <= tight_width


def test_truncate_lines_non_positive_max_lines_returns_ellipsis():
    font = _quote_font(QUOTE_FONT_SIZES[-1])
    assert _truncate_lines(["first", "second"], font, TEXT_WIDTH, 0) == ["…"]
    assert _truncate_lines(["first", "second"], font, TEXT_WIDTH, -2) == ["…"]
    assert _truncate_lines([], font, TEXT_WIDTH, 0) == ["…"]


# --- Embed & timestamp tests ------------------------------------------------


def test_build_quote_embed_fields_limits_and_timestamp():
    raw_text = "Never trust a goblin with a flashlight."
    ts = datetime(2026, 12, 19, 0, 52, tzinfo=timezone.utc)  # 4:52 PM PST
    assert format_quote_timestamp(ts) == "Dec 18, 2026 at 4:52 PM"

    embed = build_quote_embed(
        quote_text=raw_text,
        image_attachments=[],
        has_card=True,
        author_display_name="Kommotion",
        author_avatar_url="https://cdn.discordapp.com/avatars/1/a.png",
        jump_url="https://discord.com/channels/1/2/3",
        quoter_display_name="Nick",
        created_at=ts,
    )

    assert raw_text in (embed.description or "")
    assert embed.author.name == "Kommotion"
    assert embed.author.icon_url == "https://cdn.discordapp.com/avatars/1/a.png"
    assert embed.image.url == "attachment://quote_card.png"
    assert any("[Jump to message](https://discord.com/channels/1/2/3)" in f.value for f in embed.fields)
    assert (embed.footer.text or "").startswith("Quoted by Nick")
    assert "Dec 18, 2026 at 4:52 PM" in (embed.footer.text or "")

    # Long text is truncated safely within Discord's 4096 description limit.
    huge_text = "x" * 6000
    huge_embed = build_quote_embed(
        quote_text=huge_text,
        image_attachments=[],
        has_card=True,
        author_display_name="Kommotion",
        author_avatar_url=None,
        jump_url="https://discord.com/channels/1/2/3",
        quoter_display_name="Nick",
        created_at=ts,
    )
    assert huge_embed.description is not None
    assert len(huge_embed.description) <= 4096
    assert huge_embed.description.endswith("…")


# --- ServerConfig & channel resolution tests --------------------------------


def test_server_config_quotes_channel_id_property():
    assert ServerConfig(1, {"quotes_channel_id": 123456789}).quotes_channel_id == 123456789
    assert ServerConfig(1, {"quotes_channel_id": "987654321"}).quotes_channel_id == 987654321
    assert ServerConfig(1, {}).quotes_channel_id is None
    assert ServerConfig(1, {"quotes_channel_id": None}).quotes_channel_id is None
    assert ServerConfig(1, {"quotes_channel_id": "not-an-id"}).quotes_channel_id is None
    assert ServerConfig(1, {"quotes_channel_id": True}).quotes_channel_id is None
    assert ServerConfig(1, {"quotes_channel_id": 0}).quotes_channel_id is None


def test_resolve_quotes_channel_id_mts_default_override_and_other_guild(monkeypatch):
    # MTS default when no server config exists.
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)
    assert resolve_quotes_channel_id(MTS_GUILD_ID) == MTS_DEFAULT_QUOTES_CHANNEL_ID
    assert resolve_quotes_channel_id(42) is None
    assert resolve_quotes_channel_id(None) is None

    # Per-server override works for other guilds and overrides MTS default.
    configs = {
        MTS_GUILD_ID: ServerConfig(MTS_GUILD_ID, {"quotes_channel_id": 7770001}),
        42: ServerConfig(42, {"quotes_channel_id": 8880002}),
        99: ServerConfig(99, {}),
    }
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda gid: configs.get(gid))
    assert resolve_quotes_channel_id(MTS_GUILD_ID) == 7770001
    assert resolve_quotes_channel_id(42) == 8880002
    assert resolve_quotes_channel_id(99) is None


# --- Message types: text-only, text+image, image-only, empty/embed-only -----


def test_text_only_quote_uses_to_thread_and_no_mentions(monkeypatch, tmp_path):
    dedup_file = tmp_path / "quotes_dedup.json"
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", dedup_file)
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)

    to_thread_funcs = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_funcs.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(quotes_mod.asyncio, "to_thread", spy_to_thread)

    quotes_ch = _FakeChannel("quotes", MTS_DEFAULT_QUOTES_CHANNEL_ID, guild_id=MTS_GUILD_ID)
    bot = _FakeBot(channels={MTS_DEFAULT_QUOTES_CHANNEL_ID: quotes_ch})
    cog = Quotes(bot)

    assert not dedup_file.exists()

    interaction = _fake_interaction(guild_id=MTS_GUILD_ID, quoter_name="Nick")
    msg = _fake_message(message_id=1001, content="Hello <@123>", clean_content="Hello @Bob")

    asyncio.run(cog.add_to_quotes(interaction, msg))

    assert interaction.response.deferred is True
    assert interaction.response.defer_kwargs == {"ephemeral": True, "thinking": True}
    assert quotes_mod.render_quote_card in to_thread_funcs

    assert len(quotes_ch.sent) == 1
    _args, kwargs = quotes_ch.sent[0]
    _assert_no_mentions(kwargs["allowed_mentions"])
    assert kwargs["file"].filename == "quote_card.png"
    embed = kwargs["embed"]
    assert "Hello @Bob" in embed.description
    assert embed.image.url == "attachment://quote_card.png"
    assert embed.author.name == "Kommotion"
    assert embed.footer.text.startswith("Quoted by Nick")

    assert len(interaction.followup.sent) == 1
    reply_args, reply_kwargs = interaction.followup.sent[0]
    assert f"<#{MTS_DEFAULT_QUOTES_CHANNEL_ID}>" in reply_args[0]
    assert "https://discord.com/channels/" in reply_args[0]
    assert reply_kwargs["ephemeral"] is True
    _assert_no_mentions(reply_kwargs["allowed_mentions"])
    assert dedup_file.is_file()


def test_text_plus_image_quote_keeps_card_and_links_attachment(monkeypatch, tmp_path):
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", tmp_path / "quotes_dedup.json")
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)

    quotes_ch = _FakeChannel("quotes", MTS_DEFAULT_QUOTES_CHANNEL_ID, guild_id=MTS_GUILD_ID)
    bot = _FakeBot(channels={MTS_DEFAULT_QUOTES_CHANNEL_ID: quotes_ch})
    cog = Quotes(bot)

    img_att = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/1/2/pic.png",
        filename="pic.png",
        content_type="image/png",
    )
    msg = _fake_message(message_id=1002, content="Look at this!", attachments=[img_att])
    interaction = _fake_interaction(guild_id=MTS_GUILD_ID)

    asyncio.run(cog.add_to_quotes(interaction, msg))

    assert len(quotes_ch.sent) == 1
    _args, kwargs = quotes_ch.sent[0]
    assert "file" in kwargs
    embed = kwargs["embed"]
    assert embed.image.url == "attachment://quote_card.png"
    assert any("https://cdn.discordapp.com/attachments/1/2/pic.png" in f.value for f in embed.fields)


def test_image_only_quote_posts_attached_image_without_crashing(monkeypatch, tmp_path):
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", tmp_path / "quotes_dedup.json")
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)

    quotes_ch = _FakeChannel("quotes", MTS_DEFAULT_QUOTES_CHANNEL_ID, guild_id=MTS_GUILD_ID)
    bot = _FakeBot(channels={MTS_DEFAULT_QUOTES_CHANNEL_ID: quotes_ch})
    cog = Quotes(bot)

    img_att = SimpleNamespace(
        url="https://cdn.discordapp.com/attachments/1/2/meme.webp",
        filename="meme.webp",
        content_type=None,  # extension fallback
    )
    msg = _fake_message(message_id=1003, content="   ", clean_content="   ", attachments=[img_att])
    interaction = _fake_interaction(guild_id=MTS_GUILD_ID)

    asyncio.run(cog.add_to_quotes(interaction, msg))

    assert len(quotes_ch.sent) == 1
    _args, kwargs = quotes_ch.sent[0]
    assert "file" not in kwargs
    _assert_no_mentions(kwargs["allowed_mentions"])
    embed = kwargs["embed"]
    assert embed.image.url == "https://cdn.discordapp.com/attachments/1/2/meme.webp"
    assert embed.author.name == "Kommotion"
    assert any("[Jump to message]" in f.value for f in embed.fields)
    assert embed.footer.text.startswith("Quoted by Nick")


@pytest.mark.parametrize(
    "msg_kwargs",
    [
        {"content": "", "clean_content": "", "attachments": []},
        {"content": "   \n\t  ", "clean_content": "   \n\t  ", "attachments": []},
        {"content": "", "clean_content": "", "embeds": [discord.Embed(title="Embed only")]},
        {
            "content": "",
            "clean_content": "",
            "attachments": [
                SimpleNamespace(url="https://cdn.example/file.pdf", filename="file.pdf", content_type="application/pdf")
            ],
        },
        {"content": "pinned a message", "clean_content": "pinned a message", "msg_type": discord.MessageType.pins_add},
    ],
)
def test_empty_embed_only_and_system_messages_rejected(monkeypatch, tmp_path, msg_kwargs):
    dedup_file = tmp_path / "quotes_dedup.json"
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", dedup_file)
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)

    quotes_ch = _FakeChannel("quotes", MTS_DEFAULT_QUOTES_CHANNEL_ID, guild_id=MTS_GUILD_ID)
    bot = _FakeBot(channels={MTS_DEFAULT_QUOTES_CHANNEL_ID: quotes_ch})
    cog = Quotes(bot)

    interaction = _fake_interaction(guild_id=MTS_GUILD_ID)
    msg = _fake_message(message_id=1004, **msg_kwargs)

    asyncio.run(cog.add_to_quotes(interaction, msg))

    assert quotes_ch.sent == []
    assert not dedup_file.exists()
    assert len(interaction.followup.sent) == 1
    reply_args, reply_kwargs = interaction.followup.sent[0]
    assert "nothing to quote" in reply_args[0].lower()
    assert reply_kwargs["ephemeral"] is True
    _assert_no_mentions(reply_kwargs["allowed_mentions"])


# --- Deduplication tests ----------------------------------------------------


def test_dedup_prevents_repost_returns_existing_link_and_isolates_guilds(monkeypatch, tmp_path):
    dedup_file = tmp_path / "quotes_dedup.json"
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", dedup_file)

    guild_a = MTS_GUILD_ID
    guild_b = 424242
    ch_a_id = MTS_DEFAULT_QUOTES_CHANNEL_ID
    ch_b_id = 999888

    configs = {
        guild_a: None,
        guild_b: ServerConfig(guild_b, {"quotes_channel_id": ch_b_id}),
    }
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda gid: configs.get(gid))

    ch_a = _FakeChannel("quotes-a", ch_a_id, guild_id=guild_a)
    ch_b = _FakeChannel("quotes-b", ch_b_id, guild_id=guild_b)
    bot = _FakeBot(channels={ch_a_id: ch_a, ch_b_id: ch_b})
    cog = Quotes(bot)

    # First quote in guild A posts and records.
    msg_a = _fake_message(message_id=5000, content="Historic words", guild_id=guild_a)
    inter1 = _fake_interaction(guild_id=guild_a)
    asyncio.run(cog.add_to_quotes(inter1, msg_a))
    assert len(ch_a.sent) == 1

    saved = json.loads(dedup_file.read_text(encoding="utf-8"))
    rec = saved[str(guild_a)]["5000"]
    assert rec["channel_id"] == ch_a_id
    posted_quote_id = rec["quote_message_id"]

    # Second attempt on the same message does NOT post and links to existing quote.
    inter2 = _fake_interaction(guild_id=guild_a)
    asyncio.run(cog.add_to_quotes(inter2, msg_a))
    assert len(ch_a.sent) == 1
    reply_args, reply_kwargs = inter2.followup.sent[0]
    assert "already in quotes" in reply_args[0].lower()
    assert f"https://discord.com/channels/{guild_a}/{ch_a_id}/{posted_quote_id}" in reply_args[0]
    assert reply_kwargs["ephemeral"] is True
    _assert_no_mentions(reply_kwargs["allowed_mentions"])

    # Same message ID in a different guild is independent and posts normally.
    msg_b = _fake_message(message_id=5000, content="Historic words", guild_id=guild_b)
    inter3 = _fake_interaction(guild_id=guild_b)
    asyncio.run(cog.add_to_quotes(inter3, msg_b))
    assert len(ch_b.sent) == 1


def test_failed_post_does_not_record_dedup(monkeypatch, tmp_path):
    dedup_file = tmp_path / "quotes_dedup.json"
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", dedup_file)
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)

    failing_ch = _FakeChannel("quotes", MTS_DEFAULT_QUOTES_CHANNEL_ID, guild_id=MTS_GUILD_ID, fail_send=True)
    bot = _FakeBot(channels={MTS_DEFAULT_QUOTES_CHANNEL_ID: failing_ch})
    cog = Quotes(bot)

    interaction = _fake_interaction(guild_id=MTS_GUILD_ID)
    msg = _fake_message(message_id=6001, content="Try posting me")

    asyncio.run(cog.add_to_quotes(interaction, msg))

    assert not dedup_file.exists()
    assert len(interaction.followup.sent) == 1
    reply_args, reply_kwargs = interaction.followup.sent[0]
    assert "wrong" in reply_args[0].lower()
    assert reply_kwargs["ephemeral"] is True
    _assert_no_mentions(reply_kwargs["allowed_mentions"])


# --- Channel lookup & permission errors -------------------------------------


def test_unconfigured_guild_missing_channel_and_missing_permissions(monkeypatch, tmp_path):
    dedup_file = tmp_path / "quotes_dedup.json"
    monkeypatch.setattr(quotes_mod, "QUOTES_DEDUP_PATH", dedup_file)
    monkeypatch.setattr(quotes_mod, "get_guild_config", lambda _gid: None)

    bot = _FakeBot(channels={})
    cog = Quotes(bot)
    msg = _fake_message(message_id=7001, content="Quote me")

    # Unconfigured non-MTS guild.
    inter_unconf = _fake_interaction(guild_id=11111)
    asyncio.run(cog.add_to_quotes(inter_unconf, msg))
    assert "No quotes channel is set up for this server." in inter_unconf.followup.sent[0][0][0]
    _assert_no_mentions(inter_unconf.followup.sent[0][1]["allowed_mentions"])

    # Configured (MTS) but channel missing from both cache and fetch_channel.
    inter_missing = _fake_interaction(guild_id=MTS_GUILD_ID)
    asyncio.run(cog.add_to_quotes(inter_missing, msg))
    assert "quotes channel" in inter_missing.followup.sent[0][0][0].lower()
    _assert_no_mentions(inter_missing.followup.sent[0][1]["allowed_mentions"])

    # Channel present but missing attach_files permission.
    no_perm_ch = _FakeChannel(
        "quotes",
        MTS_DEFAULT_QUOTES_CHANNEL_ID,
        guild_id=MTS_GUILD_ID,
        attach_files=False,
    )
    bot_no_perm = _FakeBot(channels={MTS_DEFAULT_QUOTES_CHANNEL_ID: no_perm_ch})
    cog_no_perm = Quotes(bot_no_perm)
    inter_no_perm = _fake_interaction(guild_id=MTS_GUILD_ID)
    asyncio.run(cog_no_perm.add_to_quotes(inter_no_perm, msg))
    assert no_perm_ch.sent == []
    assert "permission" in inter_no_perm.followup.sent[0][0][0].lower()
    assert not dedup_file.exists()


# --- Cog lifecycle & extension registration ---------------------------------


def test_cog_registers_and_unregisters_context_menu_and_extension_listed():
    assert "cogs.quotes" in initial_extensions

    bot = _FakeBot()
    cog = Quotes(bot)

    key = (ADD_TO_QUOTES_NAME, discord.AppCommandType.message)
    assert key in bot.tree.commands
    menu = bot.tree.commands[key]
    assert menu.name == "Add to Quotes"
    assert menu.type == discord.AppCommandType.message

    asyncio.run(cog.cog_unload())
    assert key not in bot.tree.commands
