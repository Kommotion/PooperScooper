"""Unit tests for built-in anonymous confessions, polls, and reply threads."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import tempfile
import threading
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView
from PIL import Image, PngImagePlugin
import pytest

import cogs.confessions as confessions_mod
import cogs.utils.confessions_store as confessions_store_mod
import cogs.utils.confessions_video as confessions_video_mod
from cogs.confessions import (
    CONFESSADMIN_USAGE,
    MAX_IMAGE_BYTES,
    OLD_CONFESSIONS_BOT_ID,
    POLL_DURATION_SECONDS,
    SYNC_ARCHIVED_THREADS_LIMIT,
    TEST_REQUEST_MAX_AGE_SECONDS,
    TEST_REQUEST_PATH,
    TEST_RESULT_PATH,
    THREAD_AUTO_ARCHIVE_MINUTES,
    UNSUPPORTED_ADMIN_GUILD_MESSAGE,
    UNSUPPORTED_GUILD_MESSAGE,
    ConfessionModal,
    Confessions,
    ImageTooLargeError,
    InvalidImageError,
    PollModal,
    PollVoteButton,
    ReplyButton,
    ReplyModal,
    StickyConfessButton,
    StickyPollButton,
    build_confession_embed,
    build_poll_embed,
    build_poll_view,
    build_reply_embed,
    build_reply_view,
    build_sticky_view,
    random_confession_colour,
    strip_image_metadata,
    validate_and_clean_image,
)
from cogs.utils.confessions_video import (
    MAX_VIDEO_BYTES,
    CleanedVideo,
    VideoProcessingError,
    VideoTimeoutError,
    VideoTooLargeError,
    VideoUnavailableError,
    clean_video_bytes,
    clean_video_bytes_async,
    find_ffmpeg_binary,
)
from cogs.utils.confessions_store import (
    DEFAULT_DB_PATH,
    DEFAULT_NEXT_NUMBER,
    MTS_CONFESSIONS_CHANNEL_ID,
    MTS_GUILD_ID,
    SUPPORT_DB_PATH,
    SUPPORT_DEFAULT_NEXT_NUMBER,
    SUPPORT_GUILD_ID,
    SUPPORT_TEST_CHANNEL_ID,
    SUPPORTED_GUILDS,
    ConfessionsStore,
)
from cogs.utils.constants import DATA_DIR, POOPER_APP_ID
from PooperScooper import _HALLOWEEN_EXTENSIONS, initial_extensions


def _mentions_none(allowed: discord.AllowedMentions | None) -> bool:
    assert allowed is not None
    return (
        allowed.everyone is False
        and allowed.roles is False
        and allowed.users is False
        and allowed.replied_user is False
    )


def _make_valid_png_bytes(
    size: tuple[int, int] = (8, 8),
    color: tuple[int, int, int, int] = (88, 101, 242, 255),
) -> bytes:
    buf = BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_valid_animated_gif_bytes() -> bytes:
    buf = BytesIO()
    f1 = Image.new("RGB", (6, 6), (255, 0, 0))
    f2 = Image.new("RGB", (6, 6), (0, 255, 0))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


class FakeAttachment:
    def __init__(
        self,
        data: bytes | None = None,
        *,
        filename: str = "my_personal_photo_nick.png",
        content_type: str | None = "image/png",
        size: int | None = None,
    ) -> None:
        self._data = _make_valid_png_bytes() if data is None else data
        self.filename = filename
        self.content_type = content_type
        self.size = len(self._data) if size is None else size
        self.url = f"https://cdn.discordapp.com/attachments/secret/{filename}"
        self.read_calls = 0

    async def read(self) -> bytes:
        self.read_calls += 1
        return self._data


class FakeMember:
    def __init__(
        self,
        user_id: int,
        *,
        name: str | None = None,
        display_name: str | None = None,
        manage_messages: bool = False,
    ) -> None:
        self.id = user_id
        self.name = name or f"user_{user_id}"
        self.display_name = display_name or self.name
        self.guild_permissions = discord.Permissions(manage_messages=manage_messages)


class FakeThread:
    def __init__(
        self,
        thread_id: int,
        name: str,
        *,
        parent_id: int | None = None,
        auto_archive_duration: int = 4320,
        archived: bool = False,
        history_messages: list[FakeMessage] | None = None,
        history_error: Exception | None = None,
    ) -> None:
        self.id = thread_id
        self.name = name
        self.parent_id = parent_id
        self.auto_archive_duration = auto_archive_duration
        self.archived = archived
        self.sent: list[dict] = []
        self.messages: dict[int, FakeMessage] = {}
        self.history_messages: list[FakeMessage] = list(history_messages or [])
        self.history_error = history_error
        self.history_calls: int = 0
        self._next_id = thread_id * 100

    async def send(self, content=None, **kwargs):
        self._next_id += 1
        msg = FakeMessage(
            self._next_id,
            channel=self,
            content=content or "",
            embed=kwargs.get("embed"),
            view=kwargs.get("view"),
            file=kwargs.get("file"),
            allowed_mentions=kwargs.get("allowed_mentions"),
        )
        self.messages[msg.id] = msg
        self.sent.append({"message": msg, "content": content, **kwargs})
        return msg

    async def fetch_message(self, message_id: int):
        msg = self.messages.get(int(message_id))
        if msg is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        return msg

    async def edit(self, **kwargs):
        if "archived" in kwargs:
            self.archived = bool(kwargs["archived"])
        return self

    async def history(self, *, limit: int = 100):
        self.history_calls += 1
        if self.history_error is not None:
            raise self.history_error
        for msg in self.history_messages[:limit]:
            yield msg


class FakeMessage:
    def __init__(
        self,
        message_id: int,
        *,
        channel=None,
        author=None,
        content: str = "",
        embed: discord.Embed | None = None,
        embeds: list[discord.Embed] | None = None,
        components: list[object] | None = None,
        view: discord.ui.View | None = None,
        file: discord.File | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
        thread: FakeThread | None = None,
    ) -> None:
        self.id = message_id
        self.channel = channel
        self.author = author
        self.content = content
        if embeds is not None:
            self.embeds = list(embeds)
        elif embed is not None:
            self.embeds = [embed]
        else:
            self.embeds = []
        self.components = list(components or [])
        self.view = view
        self.file = file
        self.allowed_mentions = allowed_mentions
        self.edits: list[dict] = []
        self.deleted = False
        self.thread: FakeThread | None = thread
        self.create_thread_calls: list[dict] = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "view" in kwargs:
            self.view = kwargs["view"]
        if "embed" in kwargs:
            self.embeds = [kwargs["embed"]] if kwargs["embed"] is not None else []
        return self

    async def delete(self):
        self.deleted = True
        if self.channel is not None and hasattr(self.channel, "messages"):
            self.channel.messages.pop(self.id, None)

    async def create_thread(self, *, name: str, auto_archive_duration: int = 1440):
        self.create_thread_calls.append(
            {"name": name, "auto_archive_duration": auto_archive_duration}
        )
        thread_id = self.id + 50000
        parent_id = getattr(self.channel, "id", None)
        thread = FakeThread(
            thread_id,
            name=name,
            parent_id=parent_id,
            auto_archive_duration=auto_archive_duration,
        )
        self.thread = thread
        if self.channel is not None and hasattr(self.channel, "register_thread"):
            self.channel.register_thread(thread)
        return thread


class FakeTextChannel:
    def __init__(
        self,
        channel_id: int = MTS_CONFESSIONS_CHANNEL_ID,
        name: str = "confessions",
        *,
        guild_id: int | None = MTS_GUILD_ID,
        guild=None,
        channel_type: discord.ChannelType = discord.ChannelType.text,
        bot_channels: dict | None = None,
        history_messages: list[FakeMessage] | None = None,
        history_error: Exception | None = None,
        archived_thread_list: list[FakeThread] | None = None,
        archived_threads_error: Exception | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild_id = guild_id
        self.guild = guild if guild is not None else (SimpleNamespace(id=guild_id) if guild_id is not None else None)
        self.type = channel_type
        self.sent: list[dict] = []
        self.messages: dict[int, FakeMessage] = {}
        self.threads: dict[int, FakeThread] = {}
        self._bot_channels = bot_channels
        self._next_id = 10000
        self.history_messages: list[FakeMessage] = list(history_messages or [])
        self.history_error = history_error
        self.archived_thread_list: list[FakeThread] = list(archived_thread_list or [])
        self.archived_threads_error = archived_threads_error
        self.archived_threads_limit_seen: list[int] = []

    def register_thread(self, thread: FakeThread) -> None:
        self.threads[thread.id] = thread
        if self._bot_channels is not None:
            self._bot_channels[thread.id] = thread

    async def send(self, content=None, **kwargs):
        self._next_id += 1
        msg = FakeMessage(
            self._next_id,
            channel=self,
            content=content or "",
            embed=kwargs.get("embed"),
            view=kwargs.get("view"),
            file=kwargs.get("file"),
            allowed_mentions=kwargs.get("allowed_mentions"),
        )
        self.messages[msg.id] = msg
        self.sent.append({"message": msg, "content": content, **kwargs})
        return msg

    async def fetch_message(self, message_id: int):
        msg = self.messages.get(int(message_id))
        if msg is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        return msg

    async def history(self, *, limit: int = 100):
        if self.history_error is not None:
            raise self.history_error
        for msg in self.history_messages[:limit]:
            yield msg

    async def archived_threads(self, *, limit: int = 50, private: bool = False):
        self.archived_threads_limit_seen.append(limit)
        if self.archived_threads_error is not None:
            raise self.archived_threads_error
        for thread in self.archived_thread_list[:limit]:
            yield thread


class FakeGuild:
    def __init__(
        self,
        guild_id: int = MTS_GUILD_ID,
        *,
        channels: dict[int, object] | None = None,
        active_thread_list: list[FakeThread] | None = None,
        active_threads_error: Exception | None = None,
        filesize_limit: int | None = None,
    ) -> None:
        self.id = guild_id
        self.channels: dict[int, object] = dict(channels or {})
        self.active_thread_list: list[FakeThread] = list(active_thread_list or [])
        self.active_threads_error = active_threads_error
        if filesize_limit is not None:
            self.filesize_limit = filesize_limit

    def get_channel(self, channel_id: int):
        return self.channels.get(int(channel_id))

    def get_thread(self, thread_id: int):
        for thread in self.active_thread_list:
            if thread.id == int(thread_id):
                return thread
        return None

    async def active_threads(self):
        if self.active_threads_error is not None:
            raise self.active_threads_error
        return list(self.active_thread_list)


class FakeTree:
    def __init__(self) -> None:
        self.commands: dict[tuple[str, discord.AppCommandType], object] = {}

    def add_command(self, cmd) -> None:
        self.commands[(cmd.name, cmd.type)] = cmd

    def get_command(self, name: str, *, type: discord.AppCommandType):
        return self.commands.get((name, type))

    def remove_command(self, name: str, *, type: discord.AppCommandType):
        return self.commands.pop((name, type), None)


class FakeBot:
    def __init__(
        self,
        *,
        channels: dict[int, object] | None = None,
        guilds: dict[int, FakeGuild] | None = None,
        user_id: int = POOPER_APP_ID,
    ) -> None:
        self.user = SimpleNamespace(id=user_id, name="PooperScooper")
        self.channels: dict[int, object] = dict(channels or {})
        self.guilds_map: dict[int, FakeGuild] = dict(guilds or {})
        self.tree = FakeTree()
        self.dynamic_items: list[type] = []
        self.cogs: dict[str, object] = {}
        self.is_owner = AsyncMock(return_value=False)

    def get_channel(self, channel_id: int):
        return self.channels.get(int(channel_id))

    async def fetch_channel(self, channel_id: int):
        ch = self.channels.get(int(channel_id))
        if ch is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        return ch

    def get_guild(self, guild_id: int):
        return self.guilds_map.get(int(guild_id))

    def get_cog(self, name: str):
        return self.cogs.get(name)

    def add_dynamic_items(self, *items) -> None:
        for item in items:
            if item not in self.dynamic_items:
                self.dynamic_items.append(item)

    def remove_dynamic_items(self, *items) -> None:
        for item in items:
            if item in self.dynamic_items:
                self.dynamic_items.remove(item)

    async def wait_until_ready(self) -> None:
        return None


class FakeInteractionResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.messages: list[dict] = []
        self.modals: list[discord.ui.Modal] = []

    def is_done(self) -> bool:
        return self.deferred or bool(self.messages) or bool(self.modals)

    async def defer(self, **kwargs) -> None:
        self.deferred = True

    async def send_message(self, content=None, **kwargs) -> None:
        self.messages.append({"content": content, **kwargs})

    async def send_modal(self, modal: discord.ui.Modal) -> None:
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send(self, content=None, **kwargs) -> None:
        self.messages.append({"content": content, **kwargs})


def _make_interaction(
    user: FakeMember,
    *,
    bot: FakeBot | None = None,
    guild_id: int | None = MTS_GUILD_ID,
    manage_messages: bool | None = None,
) -> SimpleNamespace:
    guild = None if guild_id is None else SimpleNamespace(id=guild_id)
    has_mm = user.guild_permissions.manage_messages if manage_messages is None else manage_messages
    return SimpleNamespace(
        user=user,
        guild=guild,
        guild_id=guild_id,
        client=bot,
        permissions=discord.Permissions(manage_messages=has_mm),
        response=FakeInteractionResponse(),
        followup=FakeFollowup(),
    )


def _all_replies(interaction: SimpleNamespace) -> list[dict]:
    return [*interaction.response.messages, *interaction.followup.messages]


def _make_ctx(
    bot: FakeBot,
    cog: Confessions,
    *,
    owner: bool,
    command,
    guild_id: int | None = MTS_GUILD_ID,
    author: FakeMember | None = None,
    subcommand_passed: str | None = None,
) -> SimpleNamespace:
    bot.is_owner = AsyncMock(return_value=owner)
    guild = None if guild_id is None else SimpleNamespace(id=guild_id)
    return SimpleNamespace(
        author=author or FakeMember(1, name="Nick"),
        guild=guild,
        channel=FakeTextChannel(999, "admin", guild_id=guild_id),
        bot=bot,
        cog=cog,
        reply=AsyncMock(),
        send=AsyncMock(),
        prefix="!",
        view=StringView(""),
        command=command,
        invoked_parents=[],
        invoked_with=command.name,
        subcommand_passed=subcommand_passed,
    )


def _setup_cog(
    tmp_path,
    *,
    now_ref: list[float] | None = None,
):
    db_path = tmp_path / "confessions.sqlite3"
    store = ConfessionsStore(db_path)
    guild = FakeGuild(MTS_GUILD_ID)
    guilds = {MTS_GUILD_ID: guild}
    bot = FakeBot(guilds=guilds)
    channel = FakeTextChannel(
        MTS_CONFESSIONS_CHANNEL_ID,
        "confessions",
        guild_id=MTS_GUILD_ID,
        guild=guild,
        bot_channels=bot.channels,
    )
    bot.channels[channel.id] = channel
    guild.channels[channel.id] = channel

    clock = now_ref if now_ref is not None else [1_750_000_000.0]
    cog = Confessions(
        bot,
        store=store,
        now_fn=lambda: clock[0],
    )
    bot.cogs["Confessions"] = cog
    return store, bot, channel, cog, clock


def _setup_dual_cog(
    tmp_path,
    *,
    now_ref: list[float] | None = None,
):
    mts_store = ConfessionsStore(
        tmp_path / "confessions.sqlite3",
        default_next_number=DEFAULT_NEXT_NUMBER,
        confessions_channel_id=MTS_CONFESSIONS_CHANNEL_ID,
    )
    support_store = ConfessionsStore(
        tmp_path / "confessions_test.sqlite3",
        default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
        confessions_channel_id=SUPPORT_TEST_CHANNEL_ID,
    )

    mts_guild = FakeGuild(MTS_GUILD_ID)
    support_guild = FakeGuild(SUPPORT_GUILD_ID)
    bot = FakeBot(guilds={MTS_GUILD_ID: mts_guild, SUPPORT_GUILD_ID: support_guild})

    mts_channel = FakeTextChannel(
        MTS_CONFESSIONS_CHANNEL_ID,
        "confessions",
        guild_id=MTS_GUILD_ID,
        guild=mts_guild,
        bot_channels=bot.channels,
    )
    support_channel = FakeTextChannel(
        SUPPORT_TEST_CHANNEL_ID,
        "test-channel",
        guild_id=SUPPORT_GUILD_ID,
        guild=support_guild,
        bot_channels=bot.channels,
    )
    bot.channels[mts_channel.id] = mts_channel
    bot.channels[support_channel.id] = support_channel
    mts_guild.channels[mts_channel.id] = mts_channel
    support_guild.channels[support_channel.id] = support_channel

    clock = now_ref if now_ref is not None else [1_750_000_000.0]
    cog = Confessions(
        bot,
        store=mts_store,
        support_store=support_store,
        now_fn=lambda: clock[0],
    )
    bot.cogs["Confessions"] = cog
    return mts_store, support_store, bot, mts_channel, support_channel, cog, clock


# ----------------------------------------------------------------------
# Registration, store & counter persistence
# ----------------------------------------------------------------------


def test_registration_constants_and_command_shape():
    assert DEFAULT_DB_PATH == DATA_DIR / "confessions.sqlite3"
    assert DEFAULT_NEXT_NUMBER == 3418
    assert MTS_GUILD_ID == 932057681307512922
    assert MTS_CONFESSIONS_CHANNEL_ID == 1081794970815570010
    assert SUPPORT_DB_PATH == DATA_DIR / "confessions_test.sqlite3"
    assert SUPPORT_GUILD_ID == 1045144253627637830
    assert SUPPORT_TEST_CHANNEL_ID == 1045149015756521493
    assert SUPPORT_DEFAULT_NEXT_NUMBER == 1
    assert set(SUPPORTED_GUILDS.keys()) == {MTS_GUILD_ID, SUPPORT_GUILD_ID}

    assert "cogs.confessions" in initial_extensions
    assert "cogs.confessions" not in _HALLOWEEN_EXTENSIONS
    assert initial_extensions.index("cogs.confessions") == initial_extensions.index("cogs.predictions") + 1

    app_cmds = {cmd.name: cmd for cmd in Confessions.__cog_app_commands__}
    assert set(app_cmds.keys()) == {"confess"}

    # Removed slash commands, context menu, and mod/ban helpers must not exist
    for removed_cog_attr in (
        "poll",
        "reply",
        "confess_delete",
        "confess_ban",
        "confess_unban",
        "delete_confession_context_menu",
        "_resolve_mod_context",
        "_delete_tracked_entry",
    ):
        assert not hasattr(Confessions, removed_cog_attr)
    assert not hasattr(confessions_mod, "_has_manage_messages")
    assert not hasattr(confessions_mod, "UNSUPPORTED_MOD_GUILD_MESSAGE")
    assert not hasattr(confessions_store_mod, "BanRecord")
    for removed_store_attr in ("ban_user", "unban_user", "is_banned", "_row_to_ban"):
        assert not hasattr(ConfessionsStore, removed_store_attr)

    assert Confessions.confessadmin.hidden is True
    assert set(Confessions.confessadmin.all_commands.keys()) == {
        "status",
        "set-counter",
        "sync-counter",
    }
    assert not hasattr(confessions_mod, "PreviewButton")
    assert not hasattr(confessions_mod, "build_preview_view")
    assert not hasattr(confessions_mod, "_generate_preview_png")
    assert not hasattr(confessions_mod, "PREVIEW_GUILD_ID")
    assert not hasattr(confessions_mod, "PREVIEW_CHANNEL_ID")
    assert not hasattr(confessions_mod, "PREVIEW_REQUEST_PATH")
    assert not hasattr(confessions_mod, "PREVIEW_RESULT_PATH")
    assert not hasattr(Confessions, "run_preview")
    assert not hasattr(Confessions, "confessadmin_preview")
    assert not hasattr(Confessions, "process_preview_request")
    assert not hasattr(Confessions, "check_preview_request")
    assert not hasattr(ConfessionsStore, "is_enabled")
    assert not hasattr(ConfessionsStore, "set_enabled")
    assert not hasattr(ConfessionsStore, "set_confessions_channel_id")
    assert not hasattr(Confessions, "_check_cutover_gate")
    assert not hasattr(Confessions, "_is_owner_test_mode")


def test_store_wal_mode_shared_counter_and_reopen_persistence(tmp_path):
    db_path = tmp_path / "nested" / "confessions.sqlite3"
    store1 = ConfessionsStore(db_path)
    try:
        assert db_path.is_file()
        conn = sqlite3.connect(db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            conn.close()

        assert store1.get_next_number() == 3418
        assert store1.get_latest_sticky() == (None, None)

        n1 = store1.allocate_number()
        n2 = store1.allocate_number()
        n3 = store1.allocate_number()
        assert (n1, n2, n3) == (3418, 3419, 3420)
        assert store1.get_next_number() == 3421

        store1.save_entry(n1, "confession", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 5001, content="first")
        store1.save_entry(n2, "poll", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 5002, content="q?")
        store1.create_poll(n2, "q?", ["Yes", "No"], 1_800_000_000.0, 5002, MTS_CONFESSIONS_CHANNEL_ID)
        store1.save_entry(
            n3,
            "reply",
            MTS_GUILD_ID,
            9001,
            5003,
            content="reply text",
            thread_id=9001,
            parent_number=n1,
        )
        store1.set_latest_sticky(5002, n2)

        with pytest.raises(ValueError):
            store1.set_next_number(0)
    finally:
        store1.close()

    # Reopen from disk and confirm everything persisted without author_id or bans
    store2 = ConfessionsStore(db_path)
    try:
        cols = [r["name"] for r in store2._conn.execute("PRAGMA table_info(entries)").fetchall()]
        assert "author_id" not in cols
        tables = {
            r["name"]
            for r in store2._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "bans" not in tables

        assert store2.get_next_number() == 3421
        assert store2.allocate_number() == 3421
        assert store2.get_latest_sticky() == (5002, 3419)
        entry1 = store2.get_entry(3418)
        assert entry1 is not None and entry1.kind == "confession"
        assert not hasattr(entry1, "author_id")
        assert store2.get_entry(3419).kind == "poll"
        assert store2.get_entry(3420).parent_number == 3418
        assert store2.get_entry_by_message_id(5003).number == 3420
        assert store2.get_poll(3419).options == ("Yes", "No")
        summary = store2.get_status_summary(MTS_GUILD_ID)
        assert "enabled" not in summary
        assert "banned_users" not in summary
        assert summary["confessions_channel_id"] == MTS_CONFESSIONS_CHANNEL_ID
        assert summary["next_number"] == 3422
        assert summary["active_polls"] == 1
    finally:
        store2.close()


def test_store_migration_removes_author_id_and_bans_idempotently_and_preserves_data(tmp_path):
    legacy_db = tmp_path / "legacy_privacy.sqlite3"
    secret_author_1 = 98765432109876543
    secret_author_2 = 87654321098765432
    secret_banned_user = 76543210987654321
    secret_ban_reason = "unique-legacy-ban-reason-marker"

    # Build a legacy database with the old schema (author_id NOT NULL + bans table)
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE entries (
                number INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                thread_id INTEGER,
                parent_number INTEGER,
                author_id INTEGER NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                has_image INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                deleted_at REAL
            );
            CREATE INDEX idx_entries_message_id ON entries(message_id);
            CREATE TABLE polls (
                entry_number INTEGER PRIMARY KEY,
                question TEXT NOT NULL,
                options_json TEXT NOT NULL,
                ends_at REAL NOT NULL,
                ended INTEGER NOT NULL DEFAULT 0,
                message_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL
            );
            CREATE TABLE poll_votes (
                entry_number INTEGER NOT NULL,
                voter_id INTEGER NOT NULL,
                option_index INTEGER NOT NULL,
                voted_at REAL NOT NULL,
                PRIMARY KEY (entry_number, voter_id)
            );
            CREATE TABLE bans (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                banned_by INTEGER NOT NULL,
                banned_at REAL NOT NULL,
                reason TEXT,
                source_number INTEGER,
                PRIMARY KEY (guild_id, user_id)
            );
            """
        )
        with conn:
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (
                    ("next_number", "4105"),
                    ("latest_sticky_message_id", "88002"),
                    ("latest_sticky_entry_number", "4103"),
                ),
            )
            conn.execute(
                """
                INSERT INTO entries (
                    number, kind, guild_id, channel_id, message_id,
                    thread_id, parent_number, author_id, content,
                    has_image, created_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    4102,
                    "confession",
                    MTS_GUILD_ID,
                    MTS_CONFESSIONS_CHANNEL_ID,
                    88001,
                    99001,
                    None,
                    secret_author_1,
                    "Preserved confession",
                    1,
                    1_750_000_000.0,
                    None,
                ),
            )
            conn.execute(
                """
                INSERT INTO entries (
                    number, kind, guild_id, channel_id, message_id,
                    thread_id, parent_number, author_id, content,
                    has_image, created_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    4103,
                    "poll",
                    MTS_GUILD_ID,
                    MTS_CONFESSIONS_CHANNEL_ID,
                    88002,
                    None,
                    None,
                    secret_author_2,
                    "Preserved poll?",
                    0,
                    1_750_000_100.0,
                    None,
                ),
            )
            conn.execute(
                """
                INSERT INTO entries (
                    number, kind, guild_id, channel_id, message_id,
                    thread_id, parent_number, author_id, content,
                    has_image, created_at, deleted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    4104,
                    "reply",
                    MTS_GUILD_ID,
                    99001,
                    88003,
                    99001,
                    4102,
                    secret_author_2,
                    "Preserved reply",
                    0,
                    1_750_000_200.0,
                    None,
                ),
            )
            conn.execute(
                """
                INSERT INTO polls (
                    entry_number, question, options_json, ends_at,
                    ended, message_id, channel_id
                ) VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    4103,
                    "Preserved poll?",
                    json.dumps(["Alpha", "Beta"]),
                    1_750_086_500.0,
                    88002,
                    MTS_CONFESSIONS_CHANNEL_ID,
                ),
            )
            conn.execute(
                """
                INSERT INTO poll_votes (entry_number, voter_id, option_index, voted_at)
                VALUES (?, ?, ?, ?)
                """,
                (4103, 55501, 0, 1_750_000_150.0),
            )
            conn.execute(
                """
                INSERT INTO bans (guild_id, user_id, banned_by, banned_at, reason, source_number)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    MTS_GUILD_ID,
                    secret_banned_user,
                    1,
                    1_750_000_050.0,
                    secret_ban_reason,
                    4102,
                ),
            )
    finally:
        conn.close()

    # Open with ConfessionsStore -> runs privacy migration
    store = ConfessionsStore(legacy_db)
    try:
        cols = [r["name"] for r in store._conn.execute("PRAGMA table_info(entries)").fetchall()]
        assert "author_id" not in cols
        tables = {
            r["name"]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "bans" not in tables

        # All other data preserved intact
        assert store.get_next_number() == 4105
        assert store.get_latest_sticky() == (88002, 4103)

        e_conf = store.get_entry(4102)
        assert e_conf is not None
        assert e_conf.kind == "confession"
        assert e_conf.message_id == 88001
        assert e_conf.thread_id == 99001
        assert e_conf.content == "Preserved confession"
        assert e_conf.has_image is True
        assert not hasattr(e_conf, "author_id")

        e_poll = store.get_entry(4103)
        assert e_poll is not None and e_poll.kind == "poll"
        e_reply = store.get_entry(4104)
        assert e_reply is not None and e_reply.parent_number == 4102

        poll = store.get_poll(4103)
        assert poll is not None
        assert poll.question == "Preserved poll?"
        assert poll.options == ("Alpha", "Beta")
        assert store.get_poll_vote_counts(4103) == [1, 0]

        # Existing voter can still change their single vote; second voter adds a vote
        changed, counts = store.record_vote(4103, 55501, 1, voted_at=1_750_000_300.0)
        assert changed is True
        assert counts == [0, 1]
        changed2, counts2 = store.record_vote(4103, 55502, 0, voted_at=1_750_000_310.0)
        assert changed2 is True
        assert counts2 == [1, 1]
    finally:
        store.close()

    # Check raw SQLite files on disk do not retain old ban reason or author ID bytes
    raw_bytes = b"".join(p.read_bytes() for p in tmp_path.glob("legacy_privacy.sqlite3*"))
    assert secret_ban_reason.encode("utf-8") not in raw_bytes
    assert secret_author_1.to_bytes(8, "big") not in raw_bytes
    assert secret_author_2.to_bytes(8, "big") not in raw_bytes
    assert secret_banned_user.to_bytes(8, "big") not in raw_bytes

    # Reopening is completely idempotent and preserves all data
    reopened = ConfessionsStore(legacy_db)
    try:
        cols2 = [r["name"] for r in reopened._conn.execute("PRAGMA table_info(entries)").fetchall()]
        assert "author_id" not in cols2
        assert reopened.get_next_number() == 4105
        assert reopened.get_latest_sticky() == (88002, 4103)
        assert reopened.get_entry(4102).content == "Preserved confession"
        assert reopened.get_poll_vote_counts(4103) == [1, 1]
    finally:
        reopened.close()


def test_store_migration_survives_checkpoint_failure(tmp_path, monkeypatch):
    legacy_db = tmp_path / "checkpoint_fail.sqlite3"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE entries (
                number INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                thread_id INTEGER,
                parent_number INTEGER,
                author_id INTEGER NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                has_image INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                deleted_at REAL
            );
            CREATE TABLE bans (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                banned_by INTEGER NOT NULL,
                banned_at REAL NOT NULL,
                reason TEXT,
                source_number INTEGER,
                PRIMARY KEY (guild_id, user_id)
            );
            """
        )
        with conn:
            conn.execute(
                """
                INSERT INTO entries VALUES (1, 'confession', ?, ?, 101, NULL, NULL, 999999, 'hi', 0, 1.0, NULL)
                """,
                (MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID),
            )
    finally:
        conn.close()

    called = {"count": 0}
    orig_checkpoint = ConfessionsStore._checkpoint_wal

    def _failing_checkpoint(self):
        called["count"] += 1
        # Simulate sqlite3.Error inside PRAGMA wal_checkpoint without crashing startup
        orig_exec = self._conn.execute

        class _FailingConn:
            def execute(self, sql, *args, **kwargs):
                if "wal_checkpoint" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return orig_exec(sql, *args, **kwargs)

        real_conn = self._conn
        self._conn = _FailingConn()
        try:
            orig_checkpoint(self)
        finally:
            self._conn = real_conn

    monkeypatch.setattr(ConfessionsStore, "_checkpoint_wal", _failing_checkpoint)
    store = ConfessionsStore(legacy_db)
    try:
        assert called["count"] == 1
        cols = [r["name"] for r in store._conn.execute("PRAGMA table_info(entries)").fetchall()]
        assert "author_id" not in cols
        assert store.get_entry(1).content == "hi"
    finally:
        store.close()


def test_fresh_store_posts_immediately_to_live_confessions_and_legacy_db_ignored(tmp_path):
    # 1. Fresh store posts immediately to live #confessions with no enable step
    store_fresh, bot_fresh, live_fresh, cog_fresh, clock_fresh = _setup_cog(tmp_path / "fresh")
    alice = FakeMember(101, name="alice")
    try:
        async def run_fresh():
            inter = _make_interaction(alice, bot=bot_fresh)
            await cog_fresh.confess.callback(cog_fresh, inter, "Live immediately!", None)
            assert len(live_fresh.sent) == 1
            assert live_fresh.sent[0]["embed"].title == "Anonymous Confession (#3418)"
            assert _all_replies(inter)[0]["ephemeral"] is True

            inter_p = _make_interaction(alice, bot=bot_fresh)
            await cog_fresh.submit_poll(inter_p, question="Immediate poll?", options=["Yes", "No"])
            assert len(live_fresh.sent) == 2
            clock_fresh[0] += POLL_DURATION_SECONDS + 5
            assert await cog_fresh.process_due_polls() == [3419]
            assert store_fresh.get_poll(3419).ended is True

        asyncio.run(run_fresh())
    finally:
        store_fresh.close()

    # 2. Existing DB with legacy enabled=0, redirected channel, legacy sticky in other channel,
    #    preserved counter/entries/polls/votes
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    legacy_db = legacy_dir / "confessions.sqlite3"
    seed = ConfessionsStore(legacy_db)
    other_channel_id = 555555555555555555
    try:
        seed.set_next_number(4100)
        seed.save_entry(4098, "confession", MTS_GUILD_ID, other_channel_id, 77001, content="old test entry")
        seed.save_entry(4099, "poll", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 77002, content="Due live poll?")
        seed.create_poll(4099, "Due live poll?", ["A", "B"], 1_749_999_990.0, 77002, MTS_CONFESSIONS_CHANNEL_ID)
        seed.record_vote(4099, 202, 0, voted_at=1_749_999_000.0)
        seed.set_latest_sticky(77001, 4098)
        with seed._conn:
            seed._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('enabled', '0')"
            )
            seed._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('confessions_channel_id', ?)",
                (str(other_channel_id),),
            )
    finally:
        seed.close()

    store = ConfessionsStore(legacy_db)
    clock = [1_750_000_000.0]
    guild = FakeGuild(MTS_GUILD_ID)
    bot = FakeBot(guilds={MTS_GUILD_ID: guild})
    live_channel = FakeTextChannel(
        MTS_CONFESSIONS_CHANNEL_ID,
        "confessions",
        guild_id=MTS_GUILD_ID,
        guild=guild,
        bot_channels=bot.channels,
    )
    other_channel = FakeTextChannel(
        other_channel_id,
        "old-redirect",
        guild_id=MTS_GUILD_ID,
        guild=guild,
        bot_channels=bot.channels,
    )
    other_sticky_msg = FakeMessage(77001, channel=other_channel, view=build_sticky_view(4098))
    other_channel.messages[other_sticky_msg.id] = other_sticky_msg

    live_poll_msg = FakeMessage(
        77002,
        channel=live_channel,
        embed=build_poll_embed(4099, "Due live poll?", ["A", "B"], 1_749_999_990.0),
    )
    live_channel.messages[live_poll_msg.id] = live_poll_msg

    bot.channels[live_channel.id] = live_channel
    bot.channels[other_channel.id] = other_channel
    guild.channels[live_channel.id] = live_channel
    guild.channels[other_channel.id] = other_channel

    cog = Confessions(
        bot,
        store=store,
        now_fn=lambda: clock[0],
    )
    bot.cogs["Confessions"] = cog
    try:
        assert store.get_next_number() == 4100
        assert store.get_entry(4098) is not None
        assert store.get_poll(4099) is not None
        assert store.get_poll_vote_counts(4099) == [1, 0]

        async def run_legacy():
            # Normal confession posts to LIVE #confessions (#4100), never redirected channel,
            # and legacy sticky pointer in another channel does not break posting or edit it
            inter1 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter1, "After legacy DB open", None)
            assert len(live_channel.sent) == 1
            assert other_channel.sent == []
            assert other_sticky_msg.edits == []
            assert live_channel.sent[0]["embed"].title == "Anonymous Confession (#4100)"
            assert store.get_next_number() == 4101
            assert store.get_latest_sticky() == (live_channel.sent[0]["message"].id, 4100)

            # Normal poll also posts to LIVE #confessions (#4101)
            inter2 = _make_interaction(alice, bot=bot)
            await cog.submit_poll(inter2, question="Live poll?", options=["One", "Two"])
            assert len(live_channel.sent) == 2
            assert other_channel.sent == []
            assert live_channel.sent[1]["embed"].title == "Anonymous Confession (#4101)"

            # Due legacy poll in live #confessions finalizes unconditionally
            ended = await cog.process_due_polls()
            assert ended == [4099]
            assert store.get_poll(4099).ended is True
            assert len(live_poll_msg.edits) == 1

            # Reply to an entry in another channel stays in its parent's thread
            inter3 = _make_interaction(alice, bot=bot)
            await cog.submit_reply(inter3, target_number=4098, text="Reply stays on parent thread")
            assert other_sticky_msg.thread is not None
            assert len(other_sticky_msg.thread.sent) == 1

        asyncio.run(run_legacy())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Embed builders & text / image / text+image confessions
# ----------------------------------------------------------------------


def test_embed_builders_formatting_and_no_metadata():
    c = random_confession_colour()
    assert isinstance(c, discord.Colour)

    # Text confession
    e_text = build_confession_embed(3418, "  hello menaces  ", colour=discord.Colour.blurple())
    assert e_text.title == "Anonymous Confession (#3418)"
    assert e_text.description == '"hello menaces"'
    assert e_text.colour == discord.Colour.blurple()
    assert e_text.footer.text is None
    assert e_text.timestamp is None
    assert e_text.author.name is None
    assert e_text.image.url is None

    # Image-only confession: description MUST be None (no placeholder text)
    e_img = build_confession_embed(3419, None, image_filename="confession_3419.png")
    assert e_img.title == "Anonymous Confession (#3419)"
    assert e_img.description is None
    assert e_img.image.url == "attachment://confession_3419.png"
    assert e_img.footer.text is None
    assert e_img.timestamp is None
    assert e_img.author.name is None

    e_img_ws = build_confession_embed(3420, "   \n ", image_filename="confession_3420.gif")
    assert e_img_ws.description is None

    # Reply embed
    e_rep = build_reply_embed(3421, "bold take honestly")
    assert e_rep.title == "Anonymous Reply (#3421)"
    assert e_rep.description == '"bold take honestly"'
    assert e_rep.footer.text is None
    assert e_rep.timestamp is None
    assert e_rep.author.name is None


def test_confess_slash_command_payload_requires_text_with_length_limits(tmp_path):
    store, _bot, _channel, cog, _ = _setup_cog(tmp_path)
    try:
        real_bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        payload = cog.confess.to_dict(real_bot.tree)
        assert payload["name"] == "confess"
        options = {opt["name"]: opt for opt in payload["options"]}
        assert set(options.keys()) == {"text", "attachment"}

        text_opt = options["text"]
        assert text_opt["type"] == discord.AppCommandOptionType.string.value
        assert text_opt["required"] is True
        assert text_opt["min_length"] == 1
        assert text_opt["max_length"] == 3900
        assert "popup" not in text_opt["description"].lower()
        assert "optional" not in text_opt["description"].lower()

        att_opt = options["attachment"]
        assert att_opt["type"] == discord.AppCommandOptionType.attachment.value
        assert att_opt["required"] is False
        assert "video" in att_opt["description"].lower()
        assert len(att_opt["description"]) <= 100
    finally:
        store.close()


def test_text_image_only_and_text_plus_image_confessions(tmp_path):
    store, bot, channel, cog, _clock = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            # 1. Text confession (including uncensored words and @everyone — AllowedMentions.none blocks pings)
            inter1 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter1, "fuck @everyone I drank all the ranch", None)
            assert inter1.response.modals == []
            assert len(channel.sent) == 1
            post1 = channel.sent[0]
            assert _mentions_none(post1["allowed_mentions"])
            assert post1["embed"].title == "Anonymous Confession (#3418)"
            assert post1["embed"].description == '"fuck @everyone I drank all the ranch"'
            assert post1["embed"].footer.text is None
            assert post1["embed"].timestamp is None
            assert post1["embed"].author.name is None
            assert "file" not in post1
            assert _all_replies(inter1)[0]["ephemeral"] is True
            assert "#3418" in _all_replies(inter1)[0]["content"]

            # 2. Image-only confession via the "Submit a confession!" button modal
            #    (re-uploaded bytes as fresh discord.File, NO placeholder description)
            img_bytes = _make_valid_png_bytes((10, 6), (20, 180, 90, 255))
            att = FakeAttachment(img_bytes, filename="leaked_real_name.png", content_type="image/png")
            inter_btn = _make_interaction(alice, bot=bot)
            await cog.handle_sticky_confess_button(inter_btn)
            assert len(inter_btn.response.modals) == 1
            modal = inter_btn.response.modals[0]
            assert isinstance(modal, ConfessionModal)
            modal.confession_label.component._value = ""
            modal.image_label.component._values = [att]
            inter2 = _make_interaction(alice, bot=bot)
            await modal.on_submit(inter2)
            assert len(channel.sent) == 2
            post2 = channel.sent[1]
            assert post2["embed"].title == "Anonymous Confession (#3419)"
            assert post2["embed"].description is None
            assert post2["embed"].image.url == "attachment://confession_3419.png"
            uploaded_file = post2["file"]
            assert isinstance(uploaded_file, discord.File)
            assert uploaded_file.filename == "confession_3419.png"
            assert "leaked_real_name" not in uploaded_file.filename
            uploaded_file.fp.seek(0)
            with Image.open(BytesIO(uploaded_file.fp.read())) as uploaded_im:
                assert uploaded_im.format == "PNG"
                assert uploaded_im.size == (10, 6)
            assert store.get_entry(3419).has_image is True
            assert _all_replies(inter2)[0]["ephemeral"] is True
            assert "#3419" in _all_replies(inter2)[0]["content"]

            # 3. Text + image confession via /confess posts immediately without modal
            gif_bytes = _make_valid_animated_gif_bytes()
            gif_att = FakeAttachment(gif_bytes, filename="reaction.gif", content_type="image/gif")
            inter3 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter3, "look at this gif", gif_att)
            assert inter3.response.modals == []
            assert len(channel.sent) == 3
            post3 = channel.sent[2]
            assert post3["embed"].title == "Anonymous Confession (#3420)"
            assert post3["embed"].description == '"look at this gif"'
            assert post3["embed"].image.url == "attachment://confession_3420.gif"
            assert post3["file"].filename == "confession_3420.gif"
            post3["file"].fp.seek(0)
            assert post3["file"].fp.read() == gif_bytes
            assert _all_replies(inter3)[0]["ephemeral"] is True
            assert "#3420" in _all_replies(inter3)[0]["content"]

            # 4. Invalid file type rejected cleanly
            bad_att = FakeAttachment(b"MZ\x90\x00exe", filename="virus.exe", content_type="application/octet-stream")
            inter4 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter4, "bad file", bad_att)
            assert inter4.response.modals == []
            assert len(channel.sent) == 3
            assert "only images, gifs, and videos" in _all_replies(inter4)[0]["content"].lower()

            # 5. Oversized image (> 25 MB) rejected cleanly
            huge_att = FakeAttachment(b"x", filename="huge.png", content_type="image/png", size=26 * 1024 * 1024)
            inter5 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter5, "too big", huge_att)
            assert inter5.response.modals == []
            assert len(channel.sent) == 3
            assert "25 mb" in _all_replies(inter5)[0]["content"].lower()

        asyncio.run(run())
    finally:
        store.close()


def test_confess_slash_rejects_missing_whitespace_or_too_long_without_modal_or_counter(tmp_path):
    store, bot, channel, cog, _clock = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    att = FakeAttachment(_make_valid_png_bytes(), filename="pic.png", content_type="image/png")
    try:
        async def run():
            start_next = store.get_next_number()
            invalid_inputs = [
                (None, None),
                (None, att),
                ("", None),
                ("", att),
                ("   \n\t  ", None),
                ("   \n\t  ", att),
            ]
            for text_val, att_val in invalid_inputs:
                inter = _make_interaction(alice, bot=bot)
                await cog.confess.callback(cog, inter, text_val, att_val)
                assert inter.response.modals == []
                replies = _all_replies(inter)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert "write a confession" in replies[0]["content"].lower()
                assert channel.sent == []
                assert store.get_next_number() == start_next

            for too_long in ("a" * 3901, " " + "a" * 3900 + " "):
                inter = _make_interaction(alice, bot=bot)
                await cog.confess.callback(cog, inter, too_long, att)
                assert inter.response.modals == []
                replies = _all_replies(inter)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert "too long" in replies[0]["content"].lower()
                assert "3900" in replies[0]["content"]
                assert channel.sent == []
                assert store.get_next_number() == start_next

            # Boundary: exactly 3900 characters succeeds without opening a modal
            inter_ok = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter_ok, "a" * 3900, None)
            assert inter_ok.response.modals == []
            assert len(channel.sent) == 1
            assert store.get_next_number() == start_next + 1
            assert _all_replies(inter_ok)[0]["ephemeral"] is True

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Polls: creation, anonymous voting, changing vote, expiry, ties, 0 votes
# ----------------------------------------------------------------------


def test_poll_creation_voting_vote_change_and_24h_expiry(tmp_path):
    clock = [1_750_000_000.0]
    store, bot, channel, cog, _ = _setup_cog(tmp_path, now_ref=clock)
    alice = FakeMember(101)
    bob = FakeMember(102)
    carol = FakeMember(103)
    try:
        async def run():
            # Sticky poll button opens PollModal
            inter_open = _make_interaction(alice, bot=bot)
            await cog.handle_sticky_poll_button(inter_open)
            assert len(inter_open.response.modals) == 1
            assert isinstance(inter_open.response.modals[0], PollModal)

            # Create poll (#3418)
            inter_create = _make_interaction(alice, bot=bot)
            await cog.submit_poll(
                inter_create,
                question="Best late night food?",
                options=["Tacos", "Pizza", "Ramen"],
            )
            assert len(channel.sent) == 1
            poll_msg = channel.sent[0]["message"]
            poll_embed = channel.sent[0]["embed"]
            poll_view = channel.sent[0]["view"]
            assert poll_embed.title == "Anonymous Confession (#3418)"
            assert '"Best late night food?"' in poll_embed.description
            assert f"<t:{int(clock[0] + POLL_DURATION_SECONDS)}:R>" in poll_embed.description
            assert poll_embed.footer.text is None
            assert poll_embed.timestamp is None
            assert poll_embed.author.name is None

            # Row 0 has 3 poll buttons, Row 1 has 3 sticky buttons
            poll_btns = [item for item in poll_view.children if isinstance(item, PollVoteButton)]
            sticky_btns = [
                item
                for item in poll_view.children
                if isinstance(item, (StickyConfessButton, StickyPollButton, ReplyButton))
            ]
            assert len(poll_btns) == 3
            assert all(b.row == 0 and b.item.disabled is False for b in poll_btns)
            assert len(sticky_btns) == 3
            assert all(b.row == 1 for b in sticky_btns)

            # Alice votes Tacos (0), Bob votes Pizza (1), Carol votes Tacos (0)
            i_a1 = _make_interaction(alice, bot=bot)
            await cog.handle_poll_vote(i_a1, 3418, 0)
            assert _all_replies(i_a1)[0]["ephemeral"] is True
            assert "recorded" in _all_replies(i_a1)[0]["content"].lower()

            # Alice clicks Tacos again -> idempotent ("already voted")
            i_a_dup = _make_interaction(alice, bot=bot)
            await cog.handle_poll_vote(i_a_dup, 3418, 0)
            assert "already voted" in _all_replies(i_a_dup)[0]["content"].lower()

            # Bob votes Pizza (1), then changes vote to Tacos (0) -> 1 vote per user
            await cog.handle_poll_vote(_make_interaction(bob, bot=bot), 3418, 1)
            assert store.get_poll_vote_counts(3418) == [1, 1, 0]
            await cog.handle_poll_vote(_make_interaction(bob, bot=bot), 3418, 0)
            assert store.get_poll_vote_counts(3418) == [2, 0, 0]

            # Carol votes Ramen (2)
            await cog.handle_poll_vote(_make_interaction(carol, bot=bot), 3418, 2)
            assert store.get_poll_vote_counts(3418) == [2, 0, 1]

            # Before 24h -> nothing expires
            clock[0] += POLL_DURATION_SECONDS - 1
            assert await cog.process_due_polls() == []
            assert store.get_poll(3418).ended is False

            # At 24h -> poll expires, buttons disabled, winner green, sticky preserved (still latest!)
            clock[0] += 1
            ended = await cog.process_due_polls()
            assert ended == [3418]
            assert store.get_poll(3418).ended is True

            assert len(poll_msg.edits) == 1
            ended_embed = poll_msg.embeds[0]
            ended_view = poll_msg.view
            assert "**Ended**" in ended_embed.description
            assert "2 votes" in ended_embed.description
            assert "Total votes:** 3" in ended_embed.description

            ended_poll_btns = [item for item in ended_view.children if isinstance(item, PollVoteButton)]
            ended_sticky_btns = [
                item
                for item in ended_view.children
                if isinstance(item, (StickyConfessButton, StickyPollButton, ReplyButton))
            ]
            assert len(ended_poll_btns) == 3
            assert all(b.item.disabled is True for b in ended_poll_btns)
            assert ended_poll_btns[0].item.label == "Tacos (2)"
            assert ended_poll_btns[0].item.style == discord.ButtonStyle.success
            assert ended_poll_btns[1].item.label == "Pizza (0)"
            assert ended_poll_btns[1].item.style == discord.ButtonStyle.secondary
            assert ended_poll_btns[2].item.label == "Ramen (1)"
            assert ended_poll_btns[2].item.style == discord.ButtonStyle.secondary
            # Still latest sticky -> sticky row stays!
            assert len(ended_sticky_btns) == 3

            # Voting after expiry is rejected
            i_late = _make_interaction(alice, bot=bot)
            await cog.handle_poll_vote(i_late, 3418, 1)
            assert "already ended" in _all_replies(i_late)[0]["content"].lower()

        asyncio.run(run())
    finally:
        store.close()


def test_poll_tie_and_zero_vote_styling():
    # Tie: both tied leaders get ButtonStyle.success (green)
    tie_view = build_poll_view(
        3418,
        ["Cats", "Dogs", "Birds"],
        ended=True,
        vote_counts=[4, 4, 1],
        include_sticky=False,
    )
    tie_btns = [i for i in tie_view.children if isinstance(i, PollVoteButton)]
    assert [b.item.style for b in tie_btns] == [
        discord.ButtonStyle.success,
        discord.ButtonStyle.success,
        discord.ButtonStyle.secondary,
    ]
    assert [b.item.label for b in tie_btns] == ["Cats (4)", "Dogs (4)", "Birds (1)"]
    assert all(b.item.disabled for b in tie_btns)

    # 0 votes: NO option highlighted green
    zero_view = build_poll_view(
        3419,
        ["Option A", "Option B"],
        ended=True,
        vote_counts=[0, 0],
        include_sticky=False,
    )
    zero_btns = [i for i in zero_view.children if isinstance(i, PollVoteButton)]
    assert all(b.item.style == discord.ButtonStyle.secondary for b in zero_btns)
    assert [b.item.label for b in zero_btns] == ["Option A (0)", "Option B (0)"]
    assert all(b.item.disabled for b in zero_btns)

    zero_embed = build_poll_embed(
        3419,
        "Nobody voted?",
        ["Option A", "Option B"],
        1_750_086_400.0,
        ended=True,
        vote_counts=[0, 0],
    )
    assert "✅" not in zero_embed.description
    assert "0%" in zero_embed.description


# ----------------------------------------------------------------------
# Sticky button rotation (confession -> confession, poll -> confession)
# ----------------------------------------------------------------------


def test_sticky_rotation_strips_old_confession_and_preserves_poll_vote_buttons(tmp_path):
    clock = [1_750_000_000.0]
    store, bot, channel, cog, _ = _setup_cog(tmp_path, now_ref=clock)
    alice = FakeMember(101)
    try:
        async def run():
            # 1. Confession #3418 gets sticky buttons
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="First confession")
            msg1 = channel.sent[0]["message"]
            assert msg1.view is not None
            assert len(msg1.view.children) == 3

            # 2. Poll #3419 posted -> strips sticky buttons (view=None) from confession #3418
            await cog.submit_poll(
                _make_interaction(alice, bot=bot),
                question="Drink tonight?",
                options=["Yes", "No"],
            )
            msg2 = channel.sent[1]["message"]
            assert msg1.view is None
            assert len(msg2.view.children) == 5  # 2 poll buttons + 3 sticky buttons

            # 3. Confession #3420 posted -> strips ONLY sticky buttons from poll #3419,
            #    PRESERVING its 2 PollVoteButton buttons!
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="After the poll")
            msg3 = channel.sent[2]["message"]
            assert msg2.view is not None
            remaining_on_poll = list(msg2.view.children)
            assert len(remaining_on_poll) == 2
            assert all(isinstance(b, PollVoteButton) for b in remaining_on_poll)
            assert all(b.item.disabled is False for b in remaining_on_poll)

            # And #3420 has the sticky buttons
            assert len(msg3.view.children) == 3
            assert store.get_latest_sticky() == (msg3.id, 3420)

            # 4. When poll #3419 later expires, it does NOT re-add sticky buttons because #3420 is sticky
            clock[0] += POLL_DURATION_SECONDS + 10
            assert await cog.process_due_polls() == [3419]
            after_end_items = list(msg2.view.children)
            assert len(after_end_items) == 2
            assert all(isinstance(b, PollVoteButton) and b.item.disabled for b in after_end_items)

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Reply thread creation, reuse, older confession replies, reply-to-reply
# ----------------------------------------------------------------------


def test_reply_thread_creation_reuse_and_older_confessions(tmp_path):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101)
    bob = FakeMember(102)
    try:
        async def run():
            # Post two confessions: #3418 and #3419
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Older confession")
            msg_old = channel.sent[0]["message"]
            await cog.submit_confession(_make_interaction(bob, bot=bot), text="Newer confession")

            # Reply button opens ReplyModal prefilled with default_target
            inter_modal = _make_interaction(bob, bot=bot)
            await cog.handle_reply_button(inter_modal, 3418)
            assert len(inter_modal.response.modals) == 1
            modal = inter_modal.response.modals[0]
            assert isinstance(modal, ReplyModal)
            assert modal.target_input.default == "3418"

            # First reply to older confession #3418 -> creates public thread with 3-day archive (4320)
            inter_r1 = _make_interaction(bob, bot=bot)
            await cog.submit_reply(inter_r1, target_number=3418, text="First anonymous reply!")
            assert len(msg_old.create_thread_calls) == 1
            assert msg_old.create_thread_calls[0] == {
                "name": "Confession Replies (#3418)",
                "auto_archive_duration": THREAD_AUTO_ARCHIVE_MINUTES,
            }
            thread = msg_old.thread
            assert thread is not None
            assert len(thread.sent) == 1
            r1 = thread.sent[0]
            assert _mentions_none(r1["allowed_mentions"])
            assert r1["embed"].title == "Anonymous Reply (#3420)"
            assert r1["embed"].description == '"First anonymous reply!"'
            assert r1["embed"].footer.text is None
            assert r1["embed"].timestamp is None
            assert r1["embed"].author.name is None
            r1_btns = list(r1["view"].children)
            assert len(r1_btns) == 1
            assert isinstance(r1_btns[0], ReplyButton)
            assert r1_btns[0].target_number == 3418
            assert store.get_entry(3418).thread_id == thread.id
            assert store.get_entry(3420).parent_number == 3418

            # Second reply to #3418 reuses existing thread (no second create_thread call)
            inter_r2 = _make_interaction(alice, bot=bot)
            await cog.submit_reply(inter_r2, target_number=3418, text="Second reply in same thread")
            assert len(msg_old.create_thread_calls) == 1
            assert len(thread.sent) == 2
            assert thread.sent[1]["embed"].title == "Anonymous Reply (#3421)"

            # Replying using a reply's number (#3420) resolves cleanly to parent #3418's thread
            inter_r3 = _make_interaction(bob, bot=bot)
            await cog.submit_reply(inter_r3, target_number=3420, text="Replying via reply number")
            assert len(thread.sent) == 3
            assert thread.sent[2]["embed"].title == "Anonymous Reply (#3422)"
            assert store.get_entry(3422).parent_number == 3418

            # None of the created entries store author_id
            for num in (3418, 3419, 3420, 3421, 3422):
                entry = store.get_entry(num)
                assert entry is not None
                assert not hasattr(entry, "author_id")

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Restart persistence: DynamicItem templates, from_custom_id, cog_load/unload
# ----------------------------------------------------------------------


def test_dynamic_items_restart_persistence_and_lifecycle(tmp_path):
    store, bot, _channel, cog, _ = _setup_cog(tmp_path)
    try:
        async def run():
            # Regex matching & from_custom_id parsing for all 4 DynamicItems
            dummy_inter = SimpleNamespace()
            dummy_btn = SimpleNamespace(label="Tacos")

            m_confess = StickyConfessButton.__discord_ui_compiled_template__.fullmatch("confess:submit")
            assert m_confess is not None
            b_confess = await StickyConfessButton.from_custom_id(dummy_inter, dummy_btn, m_confess)
            assert isinstance(b_confess, StickyConfessButton)
            assert b_confess.custom_id == "confess:submit"

            m_poll = StickyPollButton.__discord_ui_compiled_template__.fullmatch("confess:poll_open")
            assert m_poll is not None
            b_poll = await StickyPollButton.from_custom_id(dummy_inter, dummy_btn, m_poll)
            assert isinstance(b_poll, StickyPollButton)
            assert b_poll.custom_id == "confess:poll_open"

            m_reply = ReplyButton.__discord_ui_compiled_template__.fullmatch("confess:reply:3418")
            assert m_reply is not None
            b_reply = await ReplyButton.from_custom_id(dummy_inter, dummy_btn, m_reply)
            assert isinstance(b_reply, ReplyButton)
            assert b_reply.target_number == 3418
            assert b_reply.custom_id == "confess:reply:3418"

            m_vote = PollVoteButton.__discord_ui_compiled_template__.fullmatch("confess:poll:3419:2")
            assert m_vote is not None
            b_vote = await PollVoteButton.from_custom_id(dummy_inter, dummy_btn, m_vote)
            assert isinstance(b_vote, PollVoteButton)
            assert b_vote.entry_number == 3419
            assert b_vote.option_index == 2
            assert b_vote.custom_id == "confess:poll:3419:2"

            # cog_load registers dynamic items and does NOT register any Delete context menu
            await cog.cog_load()
            assert set(bot.dynamic_items) == {
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
            }
            assert bot.tree.commands == {}
            assert bot.tree.get_command("Delete", type=discord.AppCommandType.message) is None

            # cog_unload cleans up dynamic items
            await cog.cog_unload()
            assert bot.dynamic_items == []
            assert bot.tree.commands == {}

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Discord-native deletion: raw delete, bulk delete, offline parent, deleted poll
# ----------------------------------------------------------------------


def _raw_delete_event(guild_id: int | None, channel_id: int, message_id: int) -> SimpleNamespace:
    return SimpleNamespace(guild_id=guild_id, channel_id=channel_id, message_id=message_id)


def _raw_bulk_delete_event(
    guild_id: int | None,
    channel_id: int,
    message_ids: set[int] | list[int],
) -> SimpleNamespace:
    return SimpleNamespace(
        guild_id=guild_id,
        channel_id=channel_id,
        message_ids=set(message_ids),
    )


def test_raw_delete_and_bulk_delete_mark_entries_end_polls_and_clear_sticky(tmp_path):
    store, bot, channel, cog, _clock = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    bob = FakeMember(102, name="bob")
    try:
        async def run():
            # Post confession #3418, poll #3419, confession #3420 (sticky), and reply #3421 on #3418
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Confession one")
            msg1 = channel.sent[0]["message"]
            await cog.submit_poll(
                _make_interaction(alice, bot=bot),
                question="Poll two?",
                options=["Yes", "No"],
            )
            msg2 = channel.sent[1]["message"]
            await cog.submit_confession(_make_interaction(bob, bot=bot), text="Sticky confession three")
            msg3 = channel.sent[2]["message"]
            await cog.submit_reply(_make_interaction(bob, bot=bot), target_number=3418, text="Reply four")
            thread = msg1.thread
            assert thread is not None
            reply_msg = thread.sent[0]["message"]

            assert store.get_latest_sticky() == (msg3.id, 3420)

            # Unrelated channel & DM delete events are ignored
            unrelated_thread = FakeThread(777001, "General Thread", parent_id=999000)
            bot.channels[unrelated_thread.id] = unrelated_thread
            await cog.on_raw_message_delete(_raw_delete_event(MTS_GUILD_ID, 999000, msg1.id))
            await cog.on_raw_message_delete(_raw_delete_event(MTS_GUILD_ID, unrelated_thread.id, reply_msg.id))
            await cog.on_raw_message_delete(_raw_delete_event(None, MTS_CONFESSIONS_CHANNEL_ID, msg1.id))
            await cog.on_raw_message_delete(_raw_delete_event(123456789, MTS_CONFESSIONS_CHANNEL_ID, msg1.id))
            assert store.get_entry(3418).is_deleted is False
            assert store.get_entry(3421).is_deleted is False
            assert store.get_latest_sticky() == (msg3.id, 3420)

            # Single raw delete of reply #3421 inside reply thread marks ONLY reply #3421 deleted
            await cog.on_raw_message_delete(_raw_delete_event(MTS_GUILD_ID, thread.id, reply_msg.id))
            assert store.get_entry(3421).is_deleted is True
            assert store.get_entry(3418).is_deleted is False
            assert store.get_latest_sticky() == (msg3.id, 3420)

            # Single raw delete of poll #3419 (not sticky) marks it deleted, ends poll, keeps sticky #3420
            await cog.on_raw_message_delete(_raw_delete_event(MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, msg2.id))
            assert store.get_entry(3419).is_deleted is True
            assert store.get_poll(3419).ended is True
            assert store.get_latest_sticky() == (msg3.id, 3420)

            # Voting on deleted poll #3419 is rejected privately
            inter_vote = _make_interaction(alice, bot=bot)
            await cog.handle_poll_vote(inter_vote, 3419, 0)
            replies = _all_replies(inter_vote)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "removed" in replies[0]["content"].lower()
            assert store.get_poll_vote_counts(3419) == [0, 0]

            # Bulk delete of confession #3418 and sticky confession #3420 marks both deleted & clears sticky
            await cog.on_raw_bulk_message_delete(
                _raw_bulk_delete_event(MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, {msg1.id, msg3.id, 9999999})
            )
            assert store.get_entry(3418).is_deleted is True
            assert store.get_entry(3420).is_deleted is True
            assert store.get_latest_sticky() == (None, None)

        asyncio.run(run())
    finally:
        store.close()


def test_cross_server_deletion_events_are_strictly_isolated(tmp_path):
    mts_store, support_store, bot, mts_channel, support_channel, cog, _ = _setup_dual_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        mts_store.set_next_number(42)
        support_store.set_next_number(42)

        async def run():
            # Post colliding confession #42 and poll #43 (same numbers AND same FakeTextChannel message IDs)
            await cog.submit_confession(
                _make_interaction(alice, bot=bot, guild_id=MTS_GUILD_ID), text="MTS #42"
            )
            await cog.submit_confession(
                _make_interaction(alice, bot=bot, guild_id=SUPPORT_GUILD_ID), text="Support #42"
            )
            await cog.submit_poll(
                _make_interaction(alice, bot=bot, guild_id=MTS_GUILD_ID),
                question="MTS poll #43?",
                options=["A", "B"],
            )
            await cog.submit_poll(
                _make_interaction(alice, bot=bot, guild_id=SUPPORT_GUILD_ID),
                question="Support poll #43?",
                options=["X", "Y"],
            )

            mts_m42, mts_m43 = mts_channel.sent[0]["message"], mts_channel.sent[1]["message"]
            sup_m42, sup_m43 = support_channel.sent[0]["message"], support_channel.sent[1]["message"]
            assert mts_m42.id == sup_m42.id
            assert mts_m43.id == sup_m43.id

            # Mismatched guild/channel events are ignored by both servers
            await cog.on_raw_message_delete(
                _raw_delete_event(SUPPORT_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, mts_m42.id)
            )
            await cog.on_raw_message_delete(
                _raw_delete_event(MTS_GUILD_ID, SUPPORT_TEST_CHANNEL_ID, sup_m42.id)
            )
            assert mts_store.get_entry(42).is_deleted is False
            assert support_store.get_entry(42).is_deleted is False

            # Deleting #42 and #43 in Support ONLY affects Support
            await cog.on_raw_bulk_message_delete(
                _raw_bulk_delete_event(SUPPORT_GUILD_ID, SUPPORT_TEST_CHANNEL_ID, {sup_m42.id, sup_m43.id})
            )
            assert support_store.get_entry(42).is_deleted is True
            assert support_store.get_entry(43).is_deleted is True
            assert support_store.get_poll(43).ended is True
            assert support_store.get_latest_sticky() == (None, None)

            assert mts_store.get_entry(42).is_deleted is False
            assert mts_store.get_entry(43).is_deleted is False
            assert mts_store.get_poll(43).ended is False
            assert mts_store.get_latest_sticky() == (mts_m43.id, 43)

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_reply_refuses_missing_parent_with_and_without_thread_and_handles_transient_errors(tmp_path):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    bob = FakeMember(102, name="bob")
    try:
        async def run():
            # 1. Confession #3418 WITHOUT an existing thread, deleted while bot was offline
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Deleted before any reply")
            msg_no_thread = channel.sent[0]["message"]
            channel.messages.pop(msg_no_thread.id)  # Simulate offline Discord deletion (no raw event)

            next_before = store.get_next_number()
            inter1 = _make_interaction(bob, bot=bot)
            await cog.submit_reply(inter1, target_number=3418, text="Should be refused")
            r1 = _all_replies(inter1)
            assert len(r1) == 1 and r1[0]["ephemeral"] is True
            assert "removed" in r1[0]["content"].lower()
            assert store.get_entry(3418).is_deleted is True
            assert store.get_next_number() == next_before  # No counter number consumed!
            assert store.get_latest_sticky() == (None, None)

            # 2. Confession #3419 WITH an existing reply thread, then parent deleted while offline
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Has thread then deleted")
            msg_with_thread = channel.sent[1]["message"]
            await cog.submit_reply(_make_interaction(bob, bot=bot), target_number=3419, text="Initial reply")
            thread = msg_with_thread.thread
            assert thread is not None and len(thread.sent) == 1
            assert store.get_entry(3419).thread_id == thread.id

            # Delete parent message while leaving reply thread alive
            channel.messages.pop(msg_with_thread.id)
            next_before_2 = store.get_next_number()

            inter2 = _make_interaction(alice, bot=bot)
            await cog.submit_reply(inter2, target_number=3419, text="Reply after parent vanished")
            r2 = _all_replies(inter2)
            assert len(r2) == 1 and r2[0]["ephemeral"] is True
            assert "removed" in r2[0]["content"].lower()
            assert store.get_entry(3419).is_deleted is True
            assert len(thread.sent) == 1  # Nothing posted to the orphaned thread
            assert store.get_next_number() == next_before_2  # Counter untouched!

            # 2b. Replying via a reply number when parent vanished offline is also refused
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Parent for reply-num test")
            msg_parent_b = channel.sent[2]["message"]
            parent_b_num = store.get_entry_by_message_id(msg_parent_b.id).number
            await cog.submit_reply(_make_interaction(bob, bot=bot), target_number=parent_b_num, text="Child reply")
            child_reply_num = store.get_entry_by_message_id(msg_parent_b.thread.sent[0]["message"].id).number
            channel.messages.pop(msg_parent_b.id)
            next_before_2b = store.get_next_number()

            inter2b = _make_interaction(alice, bot=bot)
            await cog.submit_reply(inter2b, target_number=child_reply_num, text="Reply via child num")
            r2b = _all_replies(inter2b)
            assert len(r2b) == 1 and r2b[0]["ephemeral"] is True
            assert "removed" in r2b[0]["content"].lower()
            assert store.get_entry(parent_b_num).is_deleted is True
            assert store.get_next_number() == next_before_2b

            # 3. Transient fetch error must NOT mark entry deleted or consume counter
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Still alive")
            msg_alive = channel.sent[3]["message"]
            next_before_3 = store.get_next_number()
            orig_fetch = channel.fetch_message

            async def flaky_fetch(message_id: int):
                raise discord.HTTPException(SimpleNamespace(status=503, reason="Service Unavailable"), "transient")

            msg_alive_num = store.get_entry_by_message_id(msg_alive.id).number
            channel.fetch_message = flaky_fetch
            try:
                inter3 = _make_interaction(bob, bot=bot)
                await cog.submit_reply(inter3, target_number=msg_alive_num, text="Transient test")
                r3 = _all_replies(inter3)
                assert len(r3) == 1 and r3[0]["ephemeral"] is True
                assert "try again" in r3[0]["content"].lower()
                assert store.get_entry(msg_alive_num).is_deleted is False
                assert store.get_next_number() == next_before_3
            finally:
                channel.fetch_message = orig_fetch

            # Once transient issue clears, replying to that same confession succeeds
            inter4 = _make_interaction(bob, bot=bot)
            await cog.submit_reply(inter4, target_number=msg_alive_num, text="Works now!")
            assert store.get_entry(msg_alive_num).is_deleted is False
            assert msg_alive.thread is not None and len(msg_alive.thread.sent) == 1

        asyncio.run(run())
    finally:
        store.close()


def test_ending_and_voting_on_deleted_poll_behaves_safely(tmp_path, caplog):
    clock = [1_750_000_000.0]
    store, bot, channel, cog, _ = _setup_cog(tmp_path, now_ref=clock)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            # 1. Poll #3418 whose message is gone when fetch_message runs at expiry
            await cog.submit_poll(
                _make_interaction(alice, bot=bot),
                question="Vanished before fetch?",
                options=["Yes", "No"],
            )
            poll_msg_1 = channel.sent[0]["message"]
            channel.messages.pop(poll_msg_1.id)

            # 2. Poll #3419 whose message vanishes during edit() at expiry
            await cog.submit_poll(
                _make_interaction(alice, bot=bot),
                question="Vanished during edit?",
                options=["Left", "Right"],
            )
            poll_msg_2 = channel.sent[1]["message"]

            async def edit_not_found(**kwargs):
                raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")

            poll_msg_2.edit = edit_not_found

            sent_count_before = len(channel.sent)
            clock[0] += POLL_DURATION_SECONDS + 10.0

            with caplog.at_level(logging.WARNING, logger="cogs.confessions"):
                ended = await cog.process_due_polls()

            assert ended == [3418, 3419]
            assert store.get_poll(3418).ended is True
            assert store.get_entry(3418).is_deleted is True
            assert store.get_poll(3419).ended is True
            assert store.get_entry(3419).is_deleted is True
            assert store.get_latest_sticky() == (None, None)
            # Never reposted!
            assert len(channel.sent) == sent_count_before
            # Quietly handled (no warning logs for NotFound)
            assert caplog.records == []

            # Voting on either deleted poll is rejected privately
            for poll_num in (3418, 3419):
                inter_v = _make_interaction(alice, bot=bot)
                await cog.handle_poll_vote(inter_v, poll_num, 0)
                replies = _all_replies(inter_v)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert "removed" in replies[0]["content"].lower()
                with pytest.raises(ValueError, match="deleted"):
                    store.record_vote(poll_num, alice.id, 0)

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Unsupported guild and DM rejection
# ----------------------------------------------------------------------


def test_non_mts_guild_and_dm_rejection(tmp_path):
    mts_store, support_store, bot, mts_channel, support_channel, cog, _ = _setup_dual_cog(tmp_path)
    alice = FakeMember(101, manage_messages=True)
    try:
        async def run():
            for bad_gid in (None, 1234567890):
                for call in (
                    lambda inter: cog.confess.callback(cog, inter, "hi", None),
                    lambda inter: cog.submit_poll(inter, question="q?", options=["a", "b"]),
                    lambda inter: cog.submit_reply(inter, target_number=3418, text="hi"),
                    lambda inter: cog.handle_sticky_confess_button(inter),
                    lambda inter: cog.handle_sticky_poll_button(inter),
                    lambda inter: cog.handle_reply_button(inter, 3418),
                    lambda inter: cog.handle_poll_vote(inter, 3418, 0),
                ):
                    inter = _make_interaction(alice, bot=bot, guild_id=bad_gid)
                    await call(inter)
                    replies = _all_replies(inter)
                    assert len(replies) == 1
                    assert replies[0]["ephemeral"] is True
                    assert replies[0]["content"] == UNSUPPORTED_GUILD_MESSAGE
                    assert "menaces to sobriety" not in replies[0]["content"].lower()
                    assert "pooperscooper support" not in replies[0]["content"].lower()
                    assert inter.response.modals == []
            assert mts_channel.sent == []
            assert support_channel.sent == []

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


# ----------------------------------------------------------------------
# Owner-only !confessadmin commands
# ----------------------------------------------------------------------


def test_confessadmin_status_set_counter_sync_counter_and_owner_gate(tmp_path):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    try:
        async def run():
            # Non-owner receives no response
            for cmd, args in (
                (cog.confessadmin, ()),
                (cog.confessadmin_status, ()),
                (cog.confessadmin_set_counter, ("4000",)),
                (cog.confessadmin_sync_counter, ()),
            ):
                ctx = _make_ctx(bot, cog, owner=False, command=cmd)
                await cmd.callback(cog, ctx, *args)
                assert ctx.reply.await_count == 0
            assert store.get_next_number() == 3418

            # cog_command_error silently ignores CheckFailure for confessadmin
            err_ctx = _make_ctx(bot, cog, owner=False, command=cog.confessadmin)
            await cog.cog_command_error(err_ctx, commands.NotOwner("not owner"))
            assert err_ctx.reply.await_count == 0

            # Owner: !confessadmin (default status) — includes server & channel, no enabled/bans/test-mode fields
            ctx_root = _make_ctx(bot, cog, owner=True, command=cog.confessadmin)
            await cog.confessadmin.callback(cog, ctx_root)
            status_msg = ctx_root.reply.await_args.args[0]
            assert "Menaces to Sobriety" in status_msg
            assert "#3418" in status_msg
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in status_msg
            assert "Active polls" in status_msg
            assert "Banned users" not in status_msg
            assert "bans" not in CONFESSADMIN_USAGE.lower()
            assert "DISABLED" not in status_msg
            assert "ENABLED" not in status_msg
            assert "test mode" not in status_msg.lower()
            assert _mentions_none(ctx_root.reply.await_args.kwargs["allowed_mentions"])

            # Owner: unknown subcommand prints updated usage (no enable/disable/channel/preview)
            ctx_unknown = _make_ctx(
                bot,
                cog,
                owner=True,
                command=cog.confessadmin,
                subcommand_passed="enable",
            )
            await cog.confessadmin.callback(cog, ctx_unknown, rest="enable")
            usage_msg = ctx_unknown.reply.await_args.args[0]
            assert usage_msg == CONFESSADMIN_USAGE
            assert "set-counter" in usage_msg
            assert "sync-counter" in usage_msg
            assert "preview" not in usage_msg.lower()
            assert "!confessadmin enable" not in usage_msg
            assert "!confessadmin disable" not in usage_msg
            assert "!confessadmin channel" not in usage_msg

            # Owner: !confessadmin set-counter 4200
            ctx_set = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_set_counter)
            await cog.confessadmin_set_counter.callback(cog, ctx_set, "4200")
            assert store.get_next_number() == 4200
            assert "#4200" in ctx_set.reply.await_args.args[0]

            # Invalid set-counter rejected cleanly
            ctx_bad = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_set_counter)
            await cog.confessadmin_set_counter.callback(cog, ctx_bad, "0")
            assert store.get_next_number() == 4200
            assert "usage" in ctx_bad.reply.await_args.args[0].lower()

            # Owner: !confessadmin sync-counter scans recent #confessions history (never moves backwards!)
            old_bot_author = SimpleNamespace(id=OLD_CONFESSIONS_BOT_ID)
            channel.history_messages = [
                FakeMessage(1, author=old_bot_author, embed=build_confession_embed(4500, "older")),
                FakeMessage(2, author=old_bot_author, embed=build_reply_embed(4512, "highest reply")),
                FakeMessage(3, author=old_bot_author, embed=build_confession_embed(4505, "middle")),
            ]
            ctx_sync = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync)
            assert store.get_next_number() == 4513
            sync_reply = ctx_sync.reply.await_args.args[0]
            assert "#4512" in sync_reply
            assert "#4513" in sync_reply
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in sync_reply

            # sync-counter never moves backwards if channel only has lower numbers
            channel.history_messages = [
                FakeMessage(4, author=old_bot_author, embed=build_confession_embed(3500, "lower")),
            ]
            ctx_sync2 = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync2)
            assert store.get_next_number() == 4513

        asyncio.run(run())
    finally:
        store.close()



# ----------------------------------------------------------------------
# Manual !confessadmin sync-counter (Components V2, threads, author filter)
# ----------------------------------------------------------------------


def test_manual_sync_counter_components_v2_threads_author_filter_and_bounded_archived(tmp_path):
    store, bot, live_channel, cog, _ = _setup_cog(tmp_path)
    guild = bot.get_guild(MTS_GUILD_ID)
    old_bot = SimpleNamespace(id=OLD_CONFESSIONS_BOT_ID)
    pooper_bot = SimpleNamespace(id=POOPER_APP_ID)
    random_member = SimpleNamespace(id=987654321)

    # Components V2 Container -> TextDisplay poll message (no embed!)
    v2_container = SimpleNamespace(
        children=[
            SimpleNamespace(content="## Anonymous Confession (#3580)"),
            SimpleNamespace(
                children=[SimpleNamespace(content="Which option?")],
                accessory=SimpleNamespace(label="Vote"),
            ),
        ]
    )
    v2_poll_msg = FakeMessage(
        101,
        channel=live_channel,
        author=old_bot,
        components=[v2_container],
    )

    # Message with attached reply thread containing an even higher reply number (#3605)
    attached_thread = FakeThread(
        90001,
        "Confession Replies (#3575)",
        parent_id=MTS_CONFESSIONS_CHANNEL_ID,
        history_messages=[
            FakeMessage(201, author=old_bot, embed=build_reply_embed(3605, "thread reply from old bot")),
            # Member trying to spoof #999999 inside the thread MUST BE IGNORED
            FakeMessage(202, author=random_member, content="Anonymous Reply (#999999)"),
        ],
    )
    conf_msg = FakeMessage(
        102,
        channel=live_channel,
        author=old_bot,
        embed=build_confession_embed(3575, "regular confession"),
        thread=attached_thread,
    )

    # Member-authored message in #confessions trying to jump the counter MUST BE IGNORED
    spoof_msg = FakeMessage(
        103,
        channel=live_channel,
        author=random_member,
        content="Anonymous Confession (#999999) Anonymous Reply (#888888)",
        embed=build_confession_embed(999999, "spoofed embed"),
    )

    # Active thread in live #confessions with an even higher PooperScooper-authored reply (#3612)
    active_live_thread = FakeThread(
        90002,
        "Confession Replies (#3580)",
        parent_id=MTS_CONFESSIONS_CHANNEL_ID,
        history_messages=[
            FakeMessage(301, author=pooper_bot, embed=build_reply_embed(3612, "pooper reply")),
        ],
    )
    # Active thread in ANOTHER channel MUST BE IGNORED
    other_channel_thread = FakeThread(
        90003,
        "Unrelated Thread",
        parent_id=999888777666555444,
        history_messages=[
            FakeMessage(302, author=old_bot, embed=build_reply_embed(7777, "wrong channel")),
        ],
    )
    guild.active_thread_list = [active_live_thread, other_channel_thread]

    # Archived public thread in live #confessions with an even higher reply (#3620)
    archived_live_thread = FakeThread(
        90004,
        "Old Thread",
        parent_id=MTS_CONFESSIONS_CHANNEL_ID,
        archived=True,
        history_messages=[
            FakeMessage(401, author=old_bot, content="Anonymous Reply (#3620)"),
        ],
    )
    live_channel.archived_thread_list = [archived_live_thread]
    live_channel.history_messages = [v2_poll_msg, conf_msg, spoof_msg]

    try:
        async def run():
            # Startup (cog_load) NEVER automatically scans channel history
            await cog.cog_load()
            assert store.get_next_number() == DEFAULT_NEXT_NUMBER
            await cog.cog_unload()

            # Manual !confessadmin sync-counter scans Components V2 + threads + filters authors
            ctx_sync = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync)
            assert store.get_next_number() == 3621  # 3620 + 1; 999999 & 7777 ignored!
            reply_text = ctx_sync.reply.await_args.args[0]
            assert "#3620" in reply_text
            assert "#3621" in reply_text
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in reply_text

            # Never moves backwards below current next_number or highest stored entry + 1
            store.save_entry(3700, "confession", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 60001, content="live post")
            store.set_next_number(3650)
            ctx_sync2 = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync2)
            assert store.get_next_number() == 3701

            # Dict-shaped Components V2 also parsed
            live_channel.history_messages = [
                FakeMessage(
                    601,
                    author=old_bot,
                    components=[{"type": 17, "components": [{"type": 10, "content": "## Anonymous Confession (#3800)"}]}],
                ),
                FakeMessage(602, author=random_member, content="Anonymous Reply (#999999)"),
            ]
            ctx_sync3 = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync3)
            assert store.get_next_number() == 3801

            # Archived thread listing is bounded to SYNC_ARCHIVED_THREADS_LIMIT (50)
            store.set_next_number(3418)
            with store._conn:
                store._conn.execute("DELETE FROM entries")
            live_channel.history_messages = []
            guild.active_thread_list = []
            archived_threads = []
            for idx in range(65):
                archived_threads.append(
                    FakeThread(
                        95000 + idx,
                        f"Archived {idx}",
                        parent_id=MTS_CONFESSIONS_CHANNEL_ID,
                        archived=True,
                        history_messages=[
                            FakeMessage(
                                7000 + idx,
                                author=old_bot,
                                embed=build_reply_embed(3501 + idx, "archived reply"),
                            )
                        ],
                    )
                )
            live_channel.archived_thread_list = archived_threads
            ctx_sync4 = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync4)
            assert live_channel.archived_threads_limit_seen[-1] == SYNC_ARCHIVED_THREADS_LIMIT
            assert sum(t.history_calls for t in archived_threads[:50]) == 50
            assert sum(t.history_calls for t in archived_threads[50:]) == 0
            assert store.get_next_number() == 3551

            # History error is reported cleanly without changing counter
            live_channel.history_error = RuntimeError("discord 500")
            ctx_err = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_err)
            assert "discord 500" in ctx_err.reply.await_args.args[0]
            assert store.get_next_number() == 3551
            live_channel.history_error = None

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Multi-server isolation (MTS vs Pooperscooper Support)
# ----------------------------------------------------------------------


def test_support_guild_full_flow_and_mts_isolation(tmp_path):
    mts_store, support_store, bot, mts_channel, support_channel, cog, _ = _setup_dual_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    bob = FakeMember(102, name="bob")
    try:
        # Initial counters are completely independent: MTS=3418, Support=1
        assert mts_store.get_next_number() == 3418
        assert support_store.get_next_number() == 1

        async def run():
            # 1. Text confession in Pooperscooper Support posts ONLY to #test-channel (#1)
            inter_s1 = _make_interaction(alice, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await cog.confess.callback(cog, inter_s1, "Hello support test server!", None)
            assert len(support_channel.sent) == 1
            assert mts_channel.sent == []
            assert support_channel.sent[0]["embed"].title == "Anonymous Confession (#1)"
            assert support_store.get_entry(1) is not None
            assert support_store.get_entry(1).guild_id == SUPPORT_GUILD_ID
            assert support_store.get_entry(1).channel_id == SUPPORT_TEST_CHANNEL_ID
            assert mts_store.get_entry(1) is None
            assert mts_store.get_next_number() == 3418
            assert support_store.get_next_number() == 2

            # 2. Image confession via ConfessionModal in Support strips EXIF and posts to #test-channel (#2)
            img = Image.new("RGB", (4, 2), (10, 120, 200))
            exif = Image.Exif()
            exif[274] = 6
            exif[315] = "SupportSecretUser"
            buf = BytesIO()
            img.save(buf, format="JPEG", exif=exif.tobytes())
            att = FakeAttachment(buf.getvalue(), filename="nick_test.jpg", content_type="image/jpeg")

            inter_btn = _make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await cog.handle_sticky_confess_button(inter_btn)
            assert len(inter_btn.response.modals) == 1
            modal = inter_btn.response.modals[0]
            assert isinstance(modal, ConfessionModal)
            modal.confession_label.component._value = "Support image confession"
            modal.image_label.component._values = [att]
            inter_modal_sub = _make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await modal.on_submit(inter_modal_sub)

            assert len(support_channel.sent) == 2
            assert mts_channel.sent == []
            assert support_channel.sent[1]["embed"].title == "Anonymous Confession (#2)"
            uploaded = support_channel.sent[1]["file"]
            assert uploaded.filename == "confession_2.jpg"
            uploaded.fp.seek(0)
            with Image.open(BytesIO(uploaded.fp.read())) as im:
                assert im.size == (2, 4)
                assert dict(im.getexif()) == {}

            # 3. MTS submission still posts ONLY to MTS #confessions starting at #3418
            inter_m1 = _make_interaction(alice, bot=bot, guild_id=MTS_GUILD_ID)
            await cog.confess.callback(cog, inter_m1, "Real MTS confession", None)
            assert len(mts_channel.sent) == 1
            assert len(support_channel.sent) == 2
            assert mts_channel.sent[0]["embed"].title == "Anonymous Confession (#3418)"
            assert mts_store.get_entry(3418).guild_id == MTS_GUILD_ID
            assert mts_store.get_entry(3418).channel_id == MTS_CONFESSIONS_CHANNEL_ID
            assert support_store.get_entry(3418) is None
            assert mts_store.get_next_number() == 3419
            assert support_store.get_next_number() == 3

            # 4. Reply in Support creates thread on parent post in #test-channel (#3)
            inter_r_btn = _make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await cog.handle_reply_button(inter_r_btn, 1)
            assert len(inter_r_btn.response.modals) == 1
            assert isinstance(inter_r_btn.response.modals[0], ReplyModal)
            assert inter_r_btn.response.modals[0].target_input.default == "1"

            inter_rs = _make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await cog.submit_reply(inter_rs, target_number=1, text="Support thread reply")
            support_parent_msg = support_channel.sent[0]["message"]
            assert support_parent_msg.thread is not None
            assert support_parent_msg.thread.parent_id == SUPPORT_TEST_CHANNEL_ID
            assert len(support_parent_msg.thread.sent) == 1
            assert support_parent_msg.thread.sent[0]["embed"].title == "Anonymous Reply (#3)"
            assert mts_channel.sent[0]["message"].thread is None
            assert mts_store.get_next_number() == 3419
            assert support_store.get_next_number() == 4

            # 5. Replying to MTS #3418 from Support guild fails cleanly (does not cross-lookup MTS DB)
            inter_cross = _make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await cog.submit_reply(inter_cross, target_number=3418, text="cross-server attempt")
            assert "couldn't find confession #3418" in _all_replies(inter_cross)[0]["content"].lower()
            assert mts_channel.sent[0]["message"].thread is None

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_same_confession_number_isolated_across_reply_and_raw_delete(tmp_path):
    mts_store, support_store, bot, mts_channel, support_channel, cog, _ = _setup_dual_cog(tmp_path)
    mts_author = FakeMember(201, name="mts_author")
    support_author = FakeMember(301, name="support_author")
    try:
        # Force both servers to allocate the exact same confession number (#42 and #43)
        # Note: both FakeTextChannels also assign identical message IDs (10001, 10002),
        # exercising strict guild-scoped DB routing even on colliding message IDs.
        mts_store.set_next_number(42)
        support_store.set_next_number(42)

        async def run():
            await cog.confess.callback(
                cog, _make_interaction(mts_author, bot=bot, guild_id=MTS_GUILD_ID), "MTS #42", None
            )
            await cog.confess.callback(
                cog, _make_interaction(support_author, bot=bot, guild_id=SUPPORT_GUILD_ID), "Support #42", None
            )
            await cog.confess.callback(
                cog, _make_interaction(mts_author, bot=bot, guild_id=MTS_GUILD_ID), "MTS #43", None
            )
            await cog.confess.callback(
                cog, _make_interaction(support_author, bot=bot, guild_id=SUPPORT_GUILD_ID), "Support #43", None
            )

            mts_msg_42 = mts_channel.sent[0]["message"]
            sup_msg_42 = support_channel.sent[0]["message"]
            mts_msg_43 = mts_channel.sent[1]["message"]
            sup_msg_43 = support_channel.sent[1]["message"]
            assert mts_msg_42.id == sup_msg_42.id
            assert mts_msg_43.id == sup_msg_43.id

            # 1. Reply to #42 in Support ONLY touches Support's #42 thread
            await cog.submit_reply(
                _make_interaction(support_author, bot=bot, guild_id=SUPPORT_GUILD_ID),
                target_number=42,
                text="Reply in Support only",
            )
            assert sup_msg_42.thread is not None
            assert len(sup_msg_42.thread.sent) == 1
            assert mts_msg_42.thread is None
            assert support_store.get_entry(44).guild_id == SUPPORT_GUILD_ID
            assert mts_store.get_entry(44) is None

            # 2. Raw delete on #42 in Support ONLY marks Support's #42 deleted
            await cog.on_raw_message_delete(
                _raw_delete_event(SUPPORT_GUILD_ID, SUPPORT_TEST_CHANNEL_ID, sup_msg_42.id)
            )
            assert support_store.get_entry(42).is_deleted is True
            assert mts_store.get_entry(42).is_deleted is False

            # 3. Raw delete on #43 in Support ONLY marks Support's #43 deleted and clears Support sticky
            await cog.on_raw_message_delete(
                _raw_delete_event(SUPPORT_GUILD_ID, SUPPORT_TEST_CHANNEL_ID, sup_msg_43.id)
            )
            assert support_store.get_entry(43).is_deleted is True
            assert support_store.get_latest_sticky() == (None, None)
            assert mts_store.get_entry(43).is_deleted is False
            assert mts_store.get_latest_sticky() == (mts_msg_43.id, 43)

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_sticky_rotation_poll_votes_and_expiry_isolated(tmp_path):
    clock = [1_750_000_000.0]
    mts_store, support_store, bot, mts_channel, support_channel, cog, _ = _setup_dual_cog(
        tmp_path,
        now_ref=clock,
    )
    alice = FakeMember(101, name="alice")
    bob = FakeMember(102, name="bob")
    try:
        mts_store.set_next_number(50)
        support_store.set_next_number(50)

        async def run():
            # 1. Sticky rotation independence
            await cog.submit_confession(
                _make_interaction(alice, bot=bot, guild_id=MTS_GUILD_ID),
                text="MTS sticky 1",
            )
            mts_m1 = mts_channel.sent[0]["message"]
            assert mts_m1.view is not None

            # Posting in Support rotates Support's sticky ONLY, never touching MTS's sticky
            await cog.submit_confession(
                _make_interaction(alice, bot=bot, guild_id=SUPPORT_GUILD_ID),
                text="Support sticky 1",
            )
            sup_m1 = support_channel.sent[0]["message"]
            assert sup_m1.view is not None
            assert mts_m1.view is not None
            assert mts_m1.edits == []

            await cog.submit_confession(
                _make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID),
                text="Support sticky 2",
            )
            sup_m2 = support_channel.sent[1]["message"]
            assert sup_m1.view is None
            assert sup_m2.view is not None
            assert mts_m1.view is not None
            assert mts_m1.edits == []

            # 2. Polls with the SAME number (#52) created at staggered times in both servers
            mts_store.set_next_number(52)
            support_store.set_next_number(52)

            await cog.submit_poll(
                _make_interaction(alice, bot=bot, guild_id=SUPPORT_GUILD_ID),
                question="Support poll?",
                options=["Alpha", "Beta"],
            )
            sup_poll_msg = support_channel.sent[2]["message"]
            assert sup_m2.view is None

            # Advance 3600s before creating MTS poll #52 so Support expires first
            clock[0] += 3600.0
            await cog.submit_poll(
                _make_interaction(alice, bot=bot, guild_id=MTS_GUILD_ID),
                question="MTS poll?",
                options=["Cats", "Dogs"],
            )
            mts_poll_msg = mts_channel.sent[1]["message"]
            assert mts_m1.view is None

            # 3. Poll votes are isolated per server even for the same entry number (#52)
            await cog.handle_poll_vote(_make_interaction(alice, bot=bot, guild_id=SUPPORT_GUILD_ID), 52, 0)
            await cog.handle_poll_vote(_make_interaction(bob, bot=bot, guild_id=SUPPORT_GUILD_ID), 52, 0)
            assert support_store.get_poll_vote_counts(52) == [2, 0]
            assert mts_store.get_poll_vote_counts(52) == [0, 0]

            await cog.handle_poll_vote(_make_interaction(alice, bot=bot, guild_id=MTS_GUILD_ID), 52, 1)
            assert mts_store.get_poll_vote_counts(52) == [0, 1]
            assert support_store.get_poll_vote_counts(52) == [2, 0]

            # 4. Support poll #52 expires first -> ONLY Support's poll is ended & edited
            clock[0] += POLL_DURATION_SECONDS - 3600.0 + 1.0
            ended_first = await cog.process_due_polls()
            assert ended_first == [52]
            assert support_store.get_poll(52).ended is True
            assert mts_store.get_poll(52).ended is False
            assert len(sup_poll_msg.edits) == 1
            assert "Alpha" in sup_poll_msg.embeds[0].description
            assert "2 votes" in sup_poll_msg.embeds[0].description
            assert mts_poll_msg.edits == []

            # 5. Later MTS poll #52 expires -> ONLY MTS's poll is ended & edited with MTS vote counts
            clock[0] += 3600.0
            ended_second = await cog.process_due_polls()
            assert ended_second == [52]
            assert mts_store.get_poll(52).ended is True
            assert len(mts_poll_msg.edits) == 1
            assert "Dogs" in mts_poll_msg.embeds[0].description
            assert "1 vote" in mts_poll_msg.embeds[0].description
            assert len(sup_poll_msg.edits) == 1

            # 6. A stray poll row in Support DB pointing at MTS channel NEVER edits MTS channel
            mts_fake_target = mts_channel.sent[0]["message"]
            mts_edits_before = len(mts_fake_target.edits)
            support_store.create_poll(
                999,
                "Stray cross-channel poll?",
                ["X", "Y"],
                clock[0] - 10.0,
                mts_fake_target.id,
                MTS_CONFESSIONS_CHANNEL_ID,
            )
            await cog.process_due_polls()
            assert support_store.get_poll(999).ended is True
            assert len(mts_fake_target.edits) == mts_edits_before

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_confessadmin_isolated_per_server_and_declines_elsewhere(tmp_path):
    mts_store, support_store, bot, mts_channel, support_channel, cog, _ = _setup_dual_cog(tmp_path)
    pooper_author = SimpleNamespace(id=POOPER_APP_ID)
    old_bot_author = SimpleNamespace(id=OLD_CONFESSIONS_BOT_ID)
    try:
        async def run():
            # 1. Status in Support reports Pooperscooper Support, #test-channel, and Support counter (#1)
            ctx_sup_status = _make_ctx(
                bot, cog, owner=True, command=cog.confessadmin_status, guild_id=SUPPORT_GUILD_ID
            )
            await cog.confessadmin_status.callback(cog, ctx_sup_status)
            sup_status = ctx_sup_status.reply.await_args.args[0]
            assert "Pooperscooper Support" in sup_status
            assert str(SUPPORT_TEST_CHANNEL_ID) in sup_status
            assert "#test-channel" in sup_status
            assert "#1" in sup_status
            assert str(MTS_CONFESSIONS_CHANNEL_ID) not in sup_status

            # 2. Status in MTS reports Menaces to Sobriety, MTS #confessions, and MTS counter (#3418)
            ctx_mts_status = _make_ctx(
                bot, cog, owner=True, command=cog.confessadmin_status, guild_id=MTS_GUILD_ID
            )
            await cog.confessadmin_status.callback(cog, ctx_mts_status)
            mts_status = ctx_mts_status.reply.await_args.args[0]
            assert "Menaces to Sobriety" in mts_status
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in mts_status
            assert "#3418" in mts_status
            assert str(SUPPORT_TEST_CHANNEL_ID) not in mts_status

            # 3. set-counter in Support ONLY changes Support store
            ctx_sup_set = _make_ctx(
                bot, cog, owner=True, command=cog.confessadmin_set_counter, guild_id=SUPPORT_GUILD_ID
            )
            await cog.confessadmin_set_counter.callback(cog, ctx_sup_set, "77")
            assert support_store.get_next_number() == 77
            assert mts_store.get_next_number() == 3418

            # 4. set-counter in MTS ONLY changes MTS store
            ctx_mts_set = _make_ctx(
                bot, cog, owner=True, command=cog.confessadmin_set_counter, guild_id=MTS_GUILD_ID
            )
            await cog.confessadmin_set_counter.callback(cog, ctx_mts_set, "4000")
            assert mts_store.get_next_number() == 4000
            assert support_store.get_next_number() == 77

            # 5. sync-counter in Support scans ONLY #test-channel and advances ONLY Support store
            support_channel.history_messages = [
                FakeMessage(1, author=pooper_author, embed=build_confession_embed(95, "support post")),
            ]
            mts_channel.history_messages = [
                FakeMessage(2, author=old_bot_author, embed=build_confession_embed(4250, "mts post")),
            ]
            ctx_sup_sync = _make_ctx(
                bot, cog, owner=True, command=cog.confessadmin_sync_counter, guild_id=SUPPORT_GUILD_ID
            )
            await cog.confessadmin_sync_counter.callback(cog, ctx_sup_sync)
            assert support_store.get_next_number() == 96
            assert mts_store.get_next_number() == 4000
            assert str(SUPPORT_TEST_CHANNEL_ID) in ctx_sup_sync.reply.await_args.args[0]

            # 6. sync-counter in MTS scans ONLY MTS #confessions and advances ONLY MTS store
            ctx_mts_sync = _make_ctx(
                bot, cog, owner=True, command=cog.confessadmin_sync_counter, guild_id=MTS_GUILD_ID
            )
            await cog.confessadmin_sync_counter.callback(cog, ctx_mts_sync)
            assert mts_store.get_next_number() == 4251
            assert support_store.get_next_number() == 96
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in ctx_mts_sync.reply.await_args.args[0]

            # 7. Running !confessadmin in another guild or in DMs replies cleanly and changes nothing
            for bad_gid in (None, 777777777777):
                for cmd, args in (
                    (cog.confessadmin, ()),
                    (cog.confessadmin_status, ()),
                    (cog.confessadmin_set_counter, ("9999",)),
                    (cog.confessadmin_sync_counter, ()),
                ):
                    ctx_bad = _make_ctx(bot, cog, owner=True, command=cmd, guild_id=bad_gid)
                    await cmd.callback(cog, ctx_bad, *args)
                    assert ctx_bad.reply.await_count == 1
                    assert ctx_bad.reply.await_args.args[0] == UNSUPPORTED_ADMIN_GUILD_MESSAGE
                    assert _mentions_none(ctx_bad.reply.await_args.kwargs["allowed_mentions"])

            assert mts_store.get_next_number() == 4251
            assert support_store.get_next_number() == 96

            # 8. Non-owner in Support, other guild, or DM gets no response
            for gid in (SUPPORT_GUILD_ID, 777777777777, None):
                ctx_no = _make_ctx(bot, cog, owner=False, command=cog.confessadmin, guild_id=gid)
                await cog.confessadmin.callback(cog, ctx_no)
                assert ctx_no.reply.await_count == 0

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_constructor_injection_modes_and_db_path_defaults(tmp_path):
    bot = FakeBot()

    # 1. db_path + support_db_path initializes separate DBs with 3418 and 1 defaults and closes on unload
    mts_path = tmp_path / "mts.sqlite3"
    sup_path = tmp_path / "sup.sqlite3"
    cog_paths = Confessions(bot, db_path=mts_path, support_db_path=sup_path)
    assert cog_paths.store is not None and cog_paths.support_store is not None
    assert cog_paths.store.get_next_number() == 3418
    assert cog_paths.support_store.get_next_number() == 1
    assert mts_path.is_file() and sup_path.is_file()
    asyncio.run(cog_paths.cog_unload())

    # 2. Dict injection via stores={...} works for both servers
    s_mts = ConfessionsStore(tmp_path / "dict_mts.sqlite3")
    s_sup = ConfessionsStore(
        tmp_path / "dict_sup.sqlite3",
        default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
        confessions_channel_id=SUPPORT_TEST_CHANNEL_ID,
    )
    try:
        cog_dict = Confessions(bot, stores={MTS_GUILD_ID: s_mts, SUPPORT_GUILD_ID: s_sup})
        assert cog_dict.store is s_mts
        assert cog_dict.support_store is s_sup
    finally:
        s_mts.close()
        s_sup.close()

    # 3. Single-store injection Confessions(bot, store=s) keeps tests working without opening Support DB
    single_store = ConfessionsStore(tmp_path / "single.sqlite3")
    try:
        cog_single = Confessions(bot, store=single_store)
        assert cog_single.store is single_store
        assert cog_single.support_store is None
    finally:
        single_store.close()


# ----------------------------------------------------------------------
# ConfessionModal Label wrapping & FileUpload min_values=0
# ----------------------------------------------------------------------


def test_confession_modal_uses_label_components_and_min_values_zero(tmp_path):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        modal = ConfessionModal(cog)
        payload = modal.to_dict()
        top_components = payload["components"]
        assert len(top_components) == 2
        assert all(comp["type"] == 18 for comp in top_components)

        # Confession TextInput is wrapped in Label(text="Confession", ...) and carries no label itself
        conf_label = top_components[0]
        assert conf_label["label"] == "Confession"
        assert conf_label["component"]["type"] == 4
        assert conf_label["component"]["label"] is None
        assert conf_label["component"]["style"] == discord.TextStyle.paragraph.value
        assert conf_label["component"]["required"] is False

        # FileUpload has explicit min_values=0, max_values=1, required=False and updated video label
        upload_label = top_components[1]
        assert "video" in upload_label["label"].lower()
        assert len(upload_label["label"]) <= 45
        assert "video" in conf_label["component"]["placeholder"].lower()
        assert len(conf_label["component"]["placeholder"]) <= 100
        upload = modal.image_label.component
        assert isinstance(upload, discord.ui.FileUpload)
        assert upload.min_values == 0
        assert upload.max_values == 1
        assert upload.required is False
        assert upload_label["component"]["min_values"] == 0

        # Submitting ConfessionModal reads text from wrapped component's .value and strips image metadata
        async def run():
            # Create JPEG with EXIF metadata
            img = Image.new("RGB", (4, 2), (200, 10, 10))
            exif = Image.Exif()
            exif[274] = 6  # Rotate 90 CW -> 2x4
            exif[315] = "ModalSecretAuthor"
            buf = BytesIO()
            img.save(buf, format="JPEG", exif=exif.tobytes())
            att = FakeAttachment(buf.getvalue(), filename="my_phone_pic.jpg", content_type="image/jpeg")

            modal.confession_label.component._value = "Submitted through Label modal"
            modal.image_label.component._values = [att]
            inter = _make_interaction(alice, bot=bot)
            await modal.on_submit(inter)

            assert len(channel.sent) == 1
            post = channel.sent[0]
            assert post["embed"].description == '"Submitted through Label modal"'
            uploaded = post["file"]
            uploaded.fp.seek(0)
            with Image.open(BytesIO(uploaded.fp.read())) as out_im:
                assert out_im.format == "JPEG"
                assert out_im.size == (2, 4)
                assert dict(out_im.getexif()) == {}

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Image anonymity: EXIF/metadata stripping & animated passthrough
# ----------------------------------------------------------------------


def test_strip_image_metadata_jpeg_png_webp_gif_and_animated_passthrough(tmp_path):
    # 1. Still JPEG: EXIF removed & orientation preserved
    jpg_img = Image.new("RGB", (6, 2), (10, 20, 200))
    exif = Image.Exif()
    exif[274] = 6  # Orientation: Rotate 90 CW -> 6x2 becomes 2x6
    exif[305] = "iPhone 16 Pro"
    exif[315] = "John Doe"
    jpg_buf = BytesIO()
    jpg_img.save(jpg_buf, format="JPEG", exif=exif.tobytes())
    raw_jpg = jpg_buf.getvalue()
    assert b"John Doe" in raw_jpg

    clean_jpg = strip_image_metadata(raw_jpg, ".jpg")
    assert b"John Doe" not in clean_jpg
    assert b"iPhone" not in clean_jpg
    with Image.open(BytesIO(clean_jpg)) as im:
        assert im.format == "JPEG"
        assert im.size == (2, 6)
        assert dict(im.getexif()) == {}

    # 2. Still PNG: tEXt and ICC removed, RGBA transparency preserved
    png_buf = BytesIO()
    pnginfo = PngImagePlugin.PngInfo()
    pnginfo.add_text("Author", "SecretPngAuthor")
    Image.new("RGBA", (4, 4), (10, 20, 30, 128)).save(
        png_buf,
        format="PNG",
        pnginfo=pnginfo,
        icc_profile=b"fake-icc-profile",
    )
    raw_png = png_buf.getvalue()
    clean_png = strip_image_metadata(raw_png, ".png")
    assert b"SecretPngAuthor" not in clean_png
    with Image.open(BytesIO(clean_png)) as im:
        assert im.format == "PNG"
        assert im.mode == "RGBA"
        assert "Author" not in im.info
        assert "icc_profile" not in im.info
        assert im.getpixel((0, 0))[3] == 128

    # 3. Still GIF: comment stripped
    gif_buf = BytesIO()
    Image.new("P", (4, 4)).save(gif_buf, format="GIF", comment=b"secret-gif-comment")
    clean_gif = strip_image_metadata(gif_buf.getvalue(), ".gif")
    assert b"secret-gif-comment" not in clean_gif
    with Image.open(BytesIO(clean_gif)) as im:
        assert im.format == "GIF"
        assert "comment" not in im.info

    # 4. Still WEBP: stays WEBP with metadata stripped
    webp_buf = BytesIO()
    Image.new("RGB", (4, 4), (50, 100, 150)).save(webp_buf, format="WEBP", exif=exif.tobytes())
    clean_webp = strip_image_metadata(webp_buf.getvalue(), ".webp")
    with Image.open(BytesIO(clean_webp)) as im:
        assert im.format == "WEBP"
        assert dict(im.getexif()) == {}

    # 5. Animated GIF: passed through byte-identical
    anim_gif_buf = BytesIO()
    f1 = Image.new("RGB", (4, 4), (255, 0, 0))
    f2 = Image.new("RGB", (4, 4), (0, 255, 0))
    f1.save(anim_gif_buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    raw_anim_gif = anim_gif_buf.getvalue()
    assert strip_image_metadata(raw_anim_gif, ".gif") == raw_anim_gif

    # 6. Animated WebP and APNG: passed through byte-identical
    anim_webp_buf = BytesIO()
    f1.save(anim_webp_buf, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    raw_anim_webp = anim_webp_buf.getvalue()
    assert strip_image_metadata(raw_anim_webp, ".webp") == raw_anim_webp

    apng_buf = BytesIO()
    f1.save(apng_buf, format="PNG", save_all=True, append_images=[f2], duration=100, loop=0)
    raw_apng = apng_buf.getvalue()
    assert strip_image_metadata(raw_apng, ".png") == raw_apng

    # 7. Unreadable/corrupt/empty/unsupported/disguised/oversized bytes MUST be rejected
    with pytest.raises(InvalidImageError):
        strip_image_metadata(b"", ".png")
    with pytest.raises(InvalidImageError):
        strip_image_metadata(b"not-a-valid-image-at-all", ".jpg")
    with pytest.raises(InvalidImageError):
        strip_image_metadata(b"MZ\x90\x00" + b"\x00" * 64, ".png")
    with pytest.raises(InvalidImageError):
        strip_image_metadata(b"PK\x03\x04" + b"\x00" * 64, ".jpg")
    bmp_buf = BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(bmp_buf, format="BMP")
    with pytest.raises(InvalidImageError):
        strip_image_metadata(bmp_buf.getvalue(), ".png")
    # Truncated animated GIF fails frame decoding
    with pytest.raises(InvalidImageError):
        strip_image_metadata(raw_anim_gif[:-12], ".gif")
    # Re-encoded output exceeding limit raises ImageTooLargeError rather than returning original bytes
    with pytest.raises(ImageTooLargeError):
        validate_and_clean_image(raw_png, max_bytes=len(clean_png) - 1)

    # 8. End-to-end via /confess attachment upload: animated GIF byte-identical & renamed, JPEG stripped
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            att_jpg = FakeAttachment(raw_jpg, filename="iphone_secret.jpg", content_type="image/jpeg")
            await cog.confess.callback(cog, _make_interaction(alice, bot=bot), "stripped jpeg", att_jpg)
            f_jpg = channel.sent[0]["file"]
            assert f_jpg.filename == "confession_3418.jpg"
            f_jpg.fp.seek(0)
            out_jpg = f_jpg.fp.read()
            assert b"John Doe" not in out_jpg
            with Image.open(BytesIO(out_jpg)) as im:
                assert im.size == (2, 6)
                assert dict(im.getexif()) == {}

            att_gif = FakeAttachment(raw_anim_gif, filename="my_dance.gif", content_type="image/gif")
            await cog.confess.callback(cog, _make_interaction(alice, bot=bot), "raw gif", att_gif)
            f_gif = channel.sent[1]["file"]
            assert f_gif.filename == "confession_3419.gif"
            f_gif.fp.seek(0)
            assert f_gif.fp.read() == raw_anim_gif

        asyncio.run(run())
    finally:
        store.close()


def test_validate_and_clean_image_mpo_reencodes_primary_frame_and_rejects_corrupt(tmp_path):
    # 1. Valid multi-picture JPEG (MPO) with EXIF orientation, author/camera EXIF, comment, ICC
    primary = Image.new("RGB", (12, 4), (10, 20, 200))
    secondary = Image.new("RGB", (12, 4), (200, 20, 10))
    exif = Image.Exif()
    exif[274] = 6  # Orientation: Rotate 90 CW -> 12x4 becomes 4x12
    exif[305] = "iPhone 16 Pro"
    exif[315] = "SecretMpoAuthor"
    mpo_buf = BytesIO()
    primary.save(
        mpo_buf,
        format="MPO",
        save_all=True,
        append_images=[secondary],
        exif=exif.tobytes(),
        comment=b"secret-mpo-comment",
        icc_profile=b"fake-mpo-icc",
    )
    raw_mpo = mpo_buf.getvalue()
    assert raw_mpo.startswith(b"\xff\xd8\xff")
    assert b"SecretMpoAuthor" in raw_mpo
    assert b"secret-mpo-comment" in raw_mpo
    assert b"fake-mpo-icc" in raw_mpo
    assert b"MPF\x00" in raw_mpo
    with Image.open(BytesIO(raw_mpo)) as raw_im:
        assert raw_im.format == "MPO"
        assert raw_im.n_frames == 2
        assert raw_im.is_animated is True
        primary_frame_size = raw_im.mpinfo[0xB002][0]["Size"]

    cleaned_mpo, ext = validate_and_clean_image(raw_mpo)
    assert ext == ".jpg"
    for leaked in (
        b"SecretMpoAuthor",
        b"iPhone",
        b"secret-mpo-comment",
        b"fake-mpo-icc",
        b"MPF\x00",
    ):
        assert leaked not in cleaned_mpo

    with Image.open(BytesIO(cleaned_mpo)) as out_im:
        assert out_im.format == "JPEG"
        assert int(getattr(out_im, "n_frames", 1) or 1) == 1
        assert bool(getattr(out_im, "is_animated", False)) is False
        assert out_im.size == (4, 12)
        assert dict(out_im.getexif()) == {}
        assert "comment" not in out_im.info
        assert "icc_profile" not in out_im.info
        assert "mp" not in out_im.info
        r, g, b = out_im.getpixel((2, 6))
        assert b > r and b > g

    # 2. Phone-style MPO with smaller grayscale secondary frame (e.g. gain/depth map)
    gain_map_buf = BytesIO()
    Image.new("RGB", (32, 16), (20, 180, 40)).save(
        gain_map_buf,
        format="MPO",
        save_all=True,
        append_images=[Image.new("L", (16, 8), 128)],
        exif=exif.tobytes(),
    )
    cleaned_gain, gain_ext = validate_and_clean_image(gain_map_buf.getvalue())
    assert gain_ext == ".jpg"
    assert b"SecretMpoAuthor" not in cleaned_gain
    with Image.open(BytesIO(cleaned_gain)) as out_gain:
        assert out_gain.format == "JPEG"
        assert int(getattr(out_gain, "n_frames", 1) or 1) == 1
        assert out_gain.size == (16, 32)
        assert dict(out_gain.getexif()) == {}

    # 3. Corrupt MPOs MUST be rejected
    truncated_mpo = raw_mpo[: primary_frame_size - 10]
    with Image.open(BytesIO(truncated_mpo)) as corrupt_im:
        assert corrupt_im.format == "MPO"
    with pytest.raises(InvalidImageError):
        validate_and_clean_image(truncated_mpo)

    corrupt_scan_mpo = (
        raw_mpo[: primary_frame_size - 40]
        + b"\xff\x00" * 10
        + raw_mpo[primary_frame_size - 20 :]
    )
    with pytest.raises(InvalidImageError):
        validate_and_clean_image(corrupt_scan_mpo)

    with pytest.raises(InvalidImageError):
        validate_and_clean_image(raw_mpo[:64])

    # 4. End-to-end /confess upload accepts valid MPO as .jpg and rejects corrupt MPO privately
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            att_ok = FakeAttachment(raw_mpo, filename="IMG_1234.jpg", content_type="image/jpeg")
            await cog.confess.callback(cog, _make_interaction(alice, bot=bot), "phone photo", att_ok)
            assert len(channel.sent) == 1
            uploaded = channel.sent[0]["file"]
            assert uploaded.filename == "confession_3418.jpg"
            uploaded.fp.seek(0)
            uploaded_bytes = uploaded.fp.read()
            assert b"SecretMpoAuthor" not in uploaded_bytes
            assert b"MPF\x00" not in uploaded_bytes
            with Image.open(BytesIO(uploaded_bytes)) as im:
                assert im.format == "JPEG"
                assert int(getattr(im, "n_frames", 1) or 1) == 1
                assert im.size == (4, 12)

            bad_inter = _make_interaction(alice, bot=bot)
            att_bad = FakeAttachment(truncated_mpo, filename="IMG_corrupt.jpg", content_type="image/jpeg")
            await cog.confess.callback(cog, bad_inter, "bad mpo", att_bad)
            replies = _all_replies(bad_inter)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert len(channel.sent) == 1
            assert store.get_next_number() == 3419

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Confirmation privacy & log hygiene
# ----------------------------------------------------------------------


def test_confirmations_are_ephemeral_posts_via_channel_send_and_logs_clean(tmp_path, caplog):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    secret_user = FakeMember(42424242, name="super_secret_submitter", display_name="SuperSecret")
    secret_text = "ultra-confidential-confession-payload"
    try:
        async def run():
            with caplog.at_level(logging.DEBUG, logger="cogs.confessions"):
                # Confession via /confess
                inter_c = _make_interaction(secret_user, bot=bot)
                await cog.confess.callback(cog, inter_c, secret_text, None)
                assert len(channel.sent) == 1
                assert all(r.get("ephemeral") is True for r in _all_replies(inter_c))
                assert all("embed" not in r for r in _all_replies(inter_c))

                # Poll via submit_poll
                inter_p = _make_interaction(secret_user, bot=bot)
                await cog.submit_poll(inter_p, question="Secret poll?", options=["Yes", "No"])
                assert len(channel.sent) == 2
                assert all(r.get("ephemeral") is True for r in _all_replies(inter_p))
                assert all("embed" not in r for r in _all_replies(inter_p))

                # Reply via submit_reply -> posted to thread.send, confirmation ephemeral
                inter_r = _make_interaction(secret_user, bot=bot)
                await cog.submit_reply(inter_r, target_number=3418, text="secret reply text")
                thread = channel.sent[0]["message"].thread
                assert thread is not None and len(thread.sent) == 1
                assert all(r.get("ephemeral") is True for r in _all_replies(inter_r))
                assert all("embed" not in r for r in _all_replies(inter_r))

                # Verify none of the DB rows store the submitter's user ID
                cols = [r["name"] for r in store._conn.execute("PRAGMA table_info(entries)").fetchall()]
                assert "author_id" not in cols
                raw_db = b"".join(p.read_bytes() for p in tmp_path.glob("confessions.sqlite3*"))
                assert str(secret_user.id).encode("utf-8") not in raw_db
                assert secret_user.id.to_bytes(8, "big") not in raw_db

                # Force a channel.send failure and verify logs do not leak author or confession text
                orig_send = channel.send

                async def boom(*args, **kwargs):
                    raise RuntimeError("boom")

                channel.send = boom
                try:
                    inter_err = _make_interaction(secret_user, bot=bot)
                    await cog.confess.callback(cog, inter_err, secret_text, None)
                    assert all(r.get("ephemeral") is True for r in _all_replies(inter_err))
                finally:
                    channel.send = orig_send

            joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
            assert str(secret_user.id) not in joined_logs
            assert secret_user.name not in joined_logs
            assert secret_user.display_name not in joined_logs
            assert secret_text not in joined_logs

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Local test-channel verification trigger (Support #test-channel only)
# ----------------------------------------------------------------------


def _setup_dual_cog_with_trigger(
    tmp_path,
    *,
    now_ref: list[float] | None = None,
    enable_test_watcher: bool | None = None,
):
    mts_store = ConfessionsStore(
        tmp_path / "confessions.sqlite3",
        default_next_number=DEFAULT_NEXT_NUMBER,
        confessions_channel_id=MTS_CONFESSIONS_CHANNEL_ID,
    )
    support_store = ConfessionsStore(
        tmp_path / "confessions_test.sqlite3",
        default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
        confessions_channel_id=SUPPORT_TEST_CHANNEL_ID,
    )

    mts_guild = FakeGuild(MTS_GUILD_ID)
    support_guild = FakeGuild(SUPPORT_GUILD_ID)
    bot = FakeBot(guilds={MTS_GUILD_ID: mts_guild, SUPPORT_GUILD_ID: support_guild})

    mts_channel = FakeTextChannel(
        MTS_CONFESSIONS_CHANNEL_ID,
        "confessions",
        guild_id=MTS_GUILD_ID,
        guild=mts_guild,
        bot_channels=bot.channels,
    )
    support_channel = FakeTextChannel(
        SUPPORT_TEST_CHANNEL_ID,
        "test-channel",
        guild_id=SUPPORT_GUILD_ID,
        guild=support_guild,
        bot_channels=bot.channels,
    )
    bot.channels[mts_channel.id] = mts_channel
    bot.channels[support_channel.id] = support_channel
    mts_guild.channels[mts_channel.id] = mts_channel
    support_guild.channels[support_channel.id] = support_channel

    req_path = tmp_path / "confessions_test_request.json"
    res_path = tmp_path / "confessions_test_result.json"
    clock = now_ref if now_ref is not None else [1_750_000_000.0]
    cog = Confessions(
        bot,
        store=mts_store,
        support_store=support_store,
        now_fn=lambda: clock[0],
        test_request_path=req_path,
        test_result_path=res_path,
        enable_test_watcher=enable_test_watcher,
    )
    bot.cogs["Confessions"] = cog
    return (
        mts_store,
        support_store,
        bot,
        mts_channel,
        support_channel,
        cog,
        clock,
        req_path,
        res_path,
    )


def test_local_trigger_posts_real_samples_once_rotates_sticky_and_isolates_mts(tmp_path, caplog):
    assert TEST_REQUEST_PATH == DATA_DIR / "confessions_test_request.json"
    assert TEST_RESULT_PATH == DATA_DIR / "confessions_test_result.json"
    assert TEST_REQUEST_MAX_AGE_SECONDS == 600.0

    (
        mts_store,
        support_store,
        bot,
        mts_channel,
        support_channel,
        cog,
        clock,
        req_path,
        res_path,
    ) = _setup_dual_cog_with_trigger(tmp_path)

    # Guard MTS store against ANY read or write calls during local test trigger execution
    for forbidden_method in (
        "allocate_number",
        "save_entry",
        "create_poll",
        "set_latest_sticky",
        "get_latest_sticky",
        "get_entry",
        "get_next_number",
    ):
        def _boom(*args, _name=forbidden_method, **kwargs):
            raise AssertionError(f"MTS store method {_name} must never be called by test trigger")

        setattr(mts_store, forbidden_method, _boom)

    try:
        async def run():
            # Without a request file, nothing happens and no result file is created
            assert await cog.process_test_request() is None
            assert support_channel.sent == []
            assert mts_channel.sent == []
            assert not res_path.exists()

            # Write valid request file
            req_path.write_text(
                json.dumps({"action": "sample", "created_at": clock[0] - 5.0}),
                encoding="utf-8",
            )

            with caplog.at_level(logging.DEBUG, logger="cogs.confessions"):
                result = await cog.process_test_request()

            # Request file claimed & deleted before running; second check is a no-op (runs exactly once)
            assert not req_path.exists()
            assert list(tmp_path.glob("*.claimed.*")) == []
            assert await cog.process_test_request() is None

            # Result payload & file verification
            assert result is not None
            assert result["ok"] is True
            assert result["error"] is None
            assert result["guild_id"] == SUPPORT_GUILD_ID
            assert result["channel_id"] == SUPPORT_TEST_CHANNEL_ID
            assert result["confession_numbers"] == {
                "text_confession": 1,
                "image_confession": 2,
                "reply": 3,
                "poll": 4,
            }
            assert res_path.is_file()
            written = json.loads(res_path.read_text(encoding="utf-8"))
            assert written == result

            # Exactly 3 top-level messages in #test-channel (text, image-only, poll) and 0 in MTS
            assert len(support_channel.sent) == 3
            assert mts_channel.sent == []

            # 1. Text confession (#1) — sticky stripped after image confession posted
            text_post = support_channel.sent[0]
            text_msg = text_post["message"]
            assert text_post["content"] is None
            assert _mentions_none(text_post["allowed_mentions"])
            assert text_post["embed"].title == "Anonymous Confession (#1)"
            assert text_post["embed"].description is not None
            assert "[PREVIEW]" not in text_post["embed"].description
            assert text_msg.view is None
            assert result["message_ids"]["text_confession"] == text_msg.id
            # Initial view attached when sent had real confess: custom_ids
            initial_text_ids = [item.custom_id for item in text_post["view"].children]
            assert initial_text_ids == ["confess:submit", "confess:poll_open", "confess:reply:1"]

            # 2. Image-only confession (#2) — NO placeholder text, PNG metadata stripped, sticky stripped
            img_post = support_channel.sent[1]
            img_msg = img_post["message"]
            assert img_post["content"] is None
            assert _mentions_none(img_post["allowed_mentions"])
            assert img_post["embed"].title == "Anonymous Confession (#2)"
            assert img_post["embed"].description is None
            assert img_post["embed"].image.url == "attachment://confession_2.png"
            uploaded_file = img_post["file"]
            assert isinstance(uploaded_file, discord.File)
            assert uploaded_file.filename == "confession_2.png"
            uploaded_file.fp.seek(0)
            png_bytes = uploaded_file.fp.read()
            assert b"sample-metadata-to-strip" not in png_bytes
            with Image.open(BytesIO(png_bytes)) as im:
                assert im.format == "PNG"
                assert "Comment" not in im.info
            assert img_msg.view is None
            assert result["message_ids"]["image_confession"] == img_msg.id
            initial_img_ids = [item.custom_id for item in img_post["view"].children]
            assert initial_img_ids == ["confess:submit", "confess:poll_open", "confess:reply:2"]

            # 3. Anonymous reply (#3) in public thread "Confession Replies (#1)" with 3-day archive
            assert len(text_msg.create_thread_calls) == 1
            assert text_msg.create_thread_calls[0] == {
                "name": "Confession Replies (#1)",
                "auto_archive_duration": THREAD_AUTO_ARCHIVE_MINUTES,
            }
            thread = text_msg.thread
            assert thread is not None
            assert result["thread_id"] == thread.id
            assert len(thread.sent) == 1
            reply_post = thread.sent[0]
            assert reply_post["content"] is None
            assert _mentions_none(reply_post["allowed_mentions"])
            assert reply_post["embed"].title == "Anonymous Reply (#3)"
            assert result["message_ids"]["reply"] == reply_post["message"].id
            reply_ids = [item.custom_id for item in reply_post["view"].children]
            assert reply_ids == ["confess:reply:1"]

            # 4. Anonymous poll (#4) — newest post in #test-channel keeps real vote + sticky buttons
            poll_post = support_channel.sent[2]
            poll_msg = poll_post["message"]
            assert poll_post["content"] is None
            assert _mentions_none(poll_post["allowed_mentions"])
            assert poll_post["embed"].title == "Anonymous Confession (#4)"
            assert result["message_ids"]["poll"] == poll_msg.id
            assert poll_msg.view is not None
            poll_ids = [item.custom_id for item in poll_msg.view.children]
            assert poll_ids == [
                "confess:poll:4:0",
                "confess:poll:4:1",
                "confess:poll:4:2",
                "confess:submit",
                "confess:poll_open",
                "confess:reply:4",
            ]
            assert all(cid.startswith("confess:") for cid in poll_ids)

            # Only the newest #test-channel post (poll #4) retains sticky buttons
            active_views = [m["message"].view for m in support_channel.sent if m["message"].view is not None]
            assert len(active_views) == 1
            assert support_store.get_latest_sticky() == (poll_msg.id, 4)

            # Support DB consumed counter (1..4 -> next 5) and stored NO author_id
            assert support_store.get_next_number() == 5
            for num in (1, 2, 3, 4):
                entry = support_store.get_entry(num)
                assert entry is not None
                assert entry.guild_id == SUPPORT_GUILD_ID
                assert not hasattr(entry, "author_id")
            assert support_store.get_entry(1).thread_id == thread.id
            assert support_store.get_entry(2).has_image is True
            assert support_store.get_entry(3).parent_number == 1
            assert support_store.get_poll(4) is not None

            # Real user can interact with the generated poll via real vote handler
            voter = FakeMember(555, name="tester")
            inter_vote = _make_interaction(voter, bot=bot, guild_id=SUPPORT_GUILD_ID)
            await cog.handle_poll_vote(inter_vote, 4, 0)
            assert support_store.get_poll_vote_counts(4) == [1, 0, 0]
            assert _all_replies(inter_vote)[0]["ephemeral"] is True

            # No submitter / bot user ID leaked in logs or result JSON
            joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
            assert str(bot.user.id) not in joined_logs
            assert str(bot.user.id) not in res_path.read_text(encoding="utf-8")

        asyncio.run(run())

        # Verify MTS SQLite database directly on disk is completely untouched
        verify_mts = ConfessionsStore(tmp_path / "confessions.sqlite3")
        try:
            assert verify_mts.get_next_number() == DEFAULT_NEXT_NUMBER
            assert verify_mts.get_latest_sticky() == (None, None)
            assert verify_mts.get_highest_entry_number() is None
            assert verify_mts.list_active_polls() == []
        finally:
            verify_mts.close()
    finally:
        mts_store.close()
        support_store.close()


def test_local_trigger_video_sample_posts_once_cleans_metadata_rotates_sticky_and_isolates_mts(
    tmp_path, monkeypatch, caplog
):
    _require_ffmpeg_tools()
    (
        mts_store,
        support_store,
        bot,
        mts_channel,
        support_channel,
        cog,
        clock,
        req_path,
        res_path,
    ) = _setup_dual_cog_with_trigger(tmp_path)

    for forbidden_method in (
        "allocate_number",
        "save_entry",
        "create_poll",
        "set_latest_sticky",
        "get_latest_sticky",
        "get_entry",
        "get_next_number",
    ):
        def _boom(*args, _name=forbidden_method, **kwargs):
            raise AssertionError(f"MTS store method {_name} must never be called by video_sample")

        setattr(mts_store, forbidden_method, _boom)

    generated_raw: list[bytes] = []
    real_generator = confessions_mod._generate_sample_video_with_metadata
    recorded_gen_calls: list[tuple[list[str], dict]] = []
    created_tmpdirs: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp
    real_run = subprocess.run

    def _spy_generator() -> bytes:
        def _track_mkdtemp(*args, **kwargs):
            d = real_mkdtemp(*args, **kwargs)
            created_tmpdirs.append(Path(d))
            return d

        def _track_run(cmd, **kwargs):
            recorded_gen_calls.append((list(cmd), dict(kwargs)))
            return real_run(cmd, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(confessions_mod.tempfile, "mkdtemp", _track_mkdtemp)
            m.setattr(confessions_mod.subprocess, "run", _track_run)
            data = real_generator()
        generated_raw.append(data)
        return data

    monkeypatch.setattr(confessions_mod, "_generate_sample_video_with_metadata", _spy_generator)

    try:
        async def run():
            # Seed a prior Support confession so we verify sticky button rotation
            prior_entry, prior_err = await cog._post_confession_core(
                confessions_mod.SUPPORT_CONFIG,
                support_store,
                text="Prior sticky message before video_sample.",
                attachment=None,
                channel=support_channel,
            )
            assert prior_err is None and prior_entry is not None
            assert len(support_channel.sent) == 1
            prior_msg = support_channel.sent[0]["message"]
            assert prior_msg.view is not None
            assert support_store.get_latest_sticky() == (prior_msg.id, 1)

            req_path.write_text(
                json.dumps({"action": "video_sample", "created_at": clock[0] - 5.0}),
                encoding="utf-8",
            )

            with caplog.at_level(logging.DEBUG, logger="cogs.confessions"):
                result = await cog.process_test_request()

            # Single-use request claiming + deletion
            assert not req_path.exists()
            assert list(tmp_path.glob("*.claimed.*")) == []
            assert await cog.process_test_request() is None

            # Verify generator used safe subprocess args, timeout, hidden console, and cleaned temp dir
            assert len(generated_raw) == 1
            assert len(created_tmpdirs) == 1
            assert not created_tmpdirs[0].exists()
            assert len(recorded_gen_calls) == 1
            gen_cmd, gen_kwargs = recorded_gen_calls[0]
            assert isinstance(gen_cmd, list)
            assert gen_kwargs["shell"] is False
            assert gen_kwargs["stdin"] is subprocess.DEVNULL
            assert gen_kwargs["timeout"] > 0
            if os.name == "nt":
                assert gen_kwargs.get("creationflags") == getattr(
                    subprocess, "CREATE_NO_WINDOW", 0
                )
                assert gen_kwargs.get("startupinfo") is not None

            # Verify identifying metadata really existed in the generated MP4
            raw_mp4 = generated_raw[0]
            for secret_str in (
                "Sample Private Video Title",
                "Sample Private Author",
                "+37.7749-122.4194/",
            ):
                assert secret_str.encode("utf-8") in raw_mp4
            raw_probe = _probe_bytes(raw_mp4, "mov")
            raw_tags = raw_probe["format"].get("tags") or {}
            assert raw_tags.get("title") == "Sample Private Video Title"
            assert raw_tags.get("artist") == "Sample Private Author"
            assert raw_tags.get("location") == "+37.7749-122.4194/"
            raw_vstream = next(s for s in raw_probe["streams"] if s["codec_type"] == "video")
            assert raw_vstream["codec_name"] == "h264"
            assert raw_vstream["pix_fmt"] == "yuv420p"
            assert raw_vstream["width"] % 2 == 0 and raw_vstream["height"] % 2 == 0
            assert 1.5 <= float(raw_probe["format"]["duration"]) <= 2.5

            # Verify result payload and file structure
            assert result is not None
            assert result["ok"] is True
            assert result["error"] is None
            assert result["guild_id"] == SUPPORT_GUILD_ID
            assert result["channel_id"] == SUPPORT_TEST_CHANNEL_ID
            assert result["thread_id"] is None
            assert list(result["message_ids"].keys()) == ["video_confession"]
            assert list(result["message_links"].keys()) == ["video_confession"]
            assert result["confession_numbers"] == {"video_confession": 2}
            assert res_path.is_file()
            assert json.loads(res_path.read_text(encoding="utf-8")) == result

            # Exactly one new post in Support #test-channel, zero in MTS
            assert len(support_channel.sent) == 2
            assert mts_channel.sent == []

            video_post = support_channel.sent[1]
            video_msg = video_post["message"]
            assert result["message_ids"]["video_confession"] == video_msg.id
            assert result["message_links"]["video_confession"] == (
                f"https://discord.com/channels/{SUPPORT_GUILD_ID}/{SUPPORT_TEST_CHANNEL_ID}/{video_msg.id}"
            )
            assert video_post["content"] is None
            assert _mentions_none(video_post["allowed_mentions"])
            assert video_post["embed"].title == "Anonymous Confession (#2)"
            assert video_post["embed"].description is not None
            assert video_post["embed"].image.url is None

            # Sticky buttons rotated off prior message #1 onto video message #2
            assert prior_msg.view is None
            assert video_msg.view is not None
            assert [item.custom_id for item in video_msg.view.children] == [
                "confess:submit",
                "confess:poll_open",
                "confess:reply:2",
            ]
            assert support_store.get_latest_sticky() == (video_msg.id, 2)
            assert support_store.get_next_number() == 3
            assert support_store.get_entry(2).has_image is True

            # Uploaded MP4 has metadata stripped and anonymized filename
            uploaded = video_post["file"]
            assert isinstance(uploaded, discord.File)
            assert uploaded.filename == "confession_2.mp4"
            assert "sample_private_upload" not in uploaded.filename
            uploaded.fp.seek(0)
            cleaned_bytes = uploaded.fp.read()
            for secret_str in (
                "Sample Private Video Title",
                "Sample Private Author",
                "+37.7749-122.4194/",
            ):
                assert secret_str.encode("utf-8") not in cleaned_bytes
            cleaned_probe = _probe_bytes(cleaned_bytes, "mov")
            cleaned_tags = cleaned_probe["format"].get("tags") or {}
            assert "title" not in cleaned_tags
            assert "artist" not in cleaned_tags
            assert "location" not in cleaned_tags

            joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
            res_text = res_path.read_text(encoding="utf-8")
            for leak in (
                "sample_private_upload",
                "Sample Private Video Title",
                "Sample Private Author",
                "+37.7749-122.4194/",
                str(bot.user.id),
            ):
                assert leak not in joined_logs
                assert leak not in res_text

        asyncio.run(run())

        verify_mts = ConfessionsStore(tmp_path / "confessions.sqlite3")
        try:
            assert verify_mts.get_next_number() == DEFAULT_NEXT_NUMBER
            assert verify_mts.get_latest_sticky() == (None, None)
            assert verify_mts.get_highest_entry_number() is None
            assert verify_mts.list_active_polls() == []
        finally:
            verify_mts.close()
    finally:
        mts_store.close()
        support_store.close()


def test_local_trigger_video_sample_failure_and_stale_post_nothing(tmp_path, monkeypatch):
    (
        mts_store,
        support_store,
        _bot,
        mts_channel,
        support_channel,
        cog,
        clock,
        req_path,
        res_path,
    ) = _setup_dual_cog_with_trigger(tmp_path)
    try:
        async def run():
            # 1. Stale video_sample request is removed and posts nothing
            req_path.write_text(
                json.dumps(
                    {
                        "action": "video_sample",
                        "created_at": clock[0] - (TEST_REQUEST_MAX_AGE_SECONDS + 10.0),
                    }
                ),
                encoding="utf-8",
            )
            stale_res = await cog.process_test_request()
            assert not req_path.exists()
            assert stale_res is not None
            assert stale_res["ok"] is False
            assert "stale" in stale_res["error"].lower()
            assert support_channel.sent == []
            assert mts_channel.sent == []

            # 2. Missing ffmpeg reports failure in result and posts nothing
            monkeypatch.setattr(confessions_mod, "find_ffmpeg_binary", lambda _name: None)
            req_path.write_text(
                json.dumps({"action": "video_sample", "created_at": clock[0]}),
                encoding="utf-8",
            )
            missing_res = await cog.process_test_request()
            assert not req_path.exists()
            assert missing_res is not None
            assert missing_res["ok"] is False
            assert missing_res["message_ids"] == {}
            assert missing_res["message_links"] == {}
            assert missing_res["confession_numbers"] == {}
            assert "ffmpeg" in missing_res["error"].lower()
            assert json.loads(res_path.read_text(encoding="utf-8")) == missing_res
            assert support_channel.sent == []
            assert mts_channel.sent == []
            assert support_store.get_next_number() == SUPPORT_DEFAULT_NEXT_NUMBER
            assert mts_store.get_next_number() == DEFAULT_NEXT_NUMBER

            # 3. Wrong destination is refused for video_sample as well
            monkeypatch.undo()
            cog._resolve_confessions_channel = AsyncMock(return_value=mts_channel)
            req_path.write_text(
                json.dumps({"action": "video_sample", "created_at": clock[0]}),
                encoding="utf-8",
            )
            bad_dest = await cog.process_test_request()
            assert not req_path.exists()
            assert bad_dest is not None
            assert bad_dest["ok"] is False
            assert mts_channel.sent == []
            assert support_channel.sent == []

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_local_trigger_ignores_stale_and_invalid_requests(tmp_path):
    (
        mts_store,
        support_store,
        _bot,
        mts_channel,
        support_channel,
        cog,
        clock,
        req_path,
        res_path,
    ) = _setup_dual_cog_with_trigger(tmp_path)
    try:
        async def run():
            # 1. Stale request (> 10 minutes old) is removed, ignored, and writes stale result
            req_path.write_text(
                json.dumps(
                    {
                        "action": "sample",
                        "created_at": clock[0] - (TEST_REQUEST_MAX_AGE_SECONDS + 15.0),
                    }
                ),
                encoding="utf-8",
            )
            stale_res = await cog.process_test_request()
            assert not req_path.exists()
            assert stale_res is not None
            assert stale_res["ok"] is False
            assert "stale" in stale_res["error"].lower()
            assert support_channel.sent == []
            assert mts_channel.sent == []
            assert support_store.get_next_number() == SUPPORT_DEFAULT_NEXT_NUMBER
            assert mts_store.get_next_number() == DEFAULT_NEXT_NUMBER
            assert json.loads(res_path.read_text(encoding="utf-8")) == stale_res

            # Second poll after stale removal does nothing
            assert await cog.process_test_request() is None

            # 2. Wrong action ("preview") is rejected cleanly
            req_path.write_text(
                json.dumps({"action": "preview", "created_at": clock[0]}),
                encoding="utf-8",
            )
            bad_action = await cog.process_test_request()
            assert not req_path.exists()
            assert bad_action["ok"] is False
            assert "sample" in bad_action["error"].lower()
            assert support_channel.sent == []

            # 3. Malformed JSON is rejected cleanly
            req_path.write_text("{not valid json", encoding="utf-8")
            bad_json = await cog.process_test_request()
            assert not req_path.exists()
            assert bad_json["ok"] is False
            assert "json" in bad_json["error"].lower()
            assert support_channel.sent == []

            # 4. Non-numeric / boolean created_at is rejected cleanly
            req_path.write_text(
                json.dumps({"action": "sample", "created_at": True}),
                encoding="utf-8",
            )
            bad_ts = await cog.process_test_request()
            assert not req_path.exists()
            assert bad_ts["ok"] is False
            assert "created_at" in bad_ts["error"].lower()
            assert support_channel.sent == []

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_local_trigger_refuses_wrong_destination_and_misconfigured_store(tmp_path):
    (
        mts_store,
        support_store,
        _bot,
        mts_channel,
        support_channel,
        cog,
        clock,
        req_path,
        res_path,
    ) = _setup_dual_cog_with_trigger(tmp_path)
    try:
        async def run():
            bad_destinations = [
                # Live MTS #confessions channel
                mts_channel,
                # Wrong channel ID in Support guild
                FakeTextChannel(999999999999, "wrong-channel", guild_id=SUPPORT_GUILD_ID),
                # Right channel ID but MTS guild
                FakeTextChannel(SUPPORT_TEST_CHANNEL_ID, "test-channel", guild_id=MTS_GUILD_ID),
                # Right channel ID but unrelated guild
                FakeTextChannel(SUPPORT_TEST_CHANNEL_ID, "test-channel", guild_id=123456789),
                # Right channel ID but no guild
                FakeTextChannel(SUPPORT_TEST_CHANNEL_ID, "test-channel", guild_id=None),
                # Voice channel instead of text channel
                FakeTextChannel(
                    SUPPORT_TEST_CHANNEL_ID,
                    "voice-channel",
                    guild_id=SUPPORT_GUILD_ID,
                    channel_type=discord.ChannelType.voice,
                ),
                # Missing channel
                None,
            ]

            for bad_ch in bad_destinations:
                cog._resolve_confessions_channel = AsyncMock(return_value=bad_ch)
                req_path.write_text(
                    json.dumps({"action": "sample", "created_at": clock[0]}),
                    encoding="utf-8",
                )
                res = await cog.process_test_request()
                assert not req_path.exists()
                assert res is not None
                assert res["ok"] is False
                assert res["error"]
                assert json.loads(res_path.read_text(encoding="utf-8"))["ok"] is False

            assert mts_channel.sent == []
            assert support_channel.sent == []
            assert support_store.get_next_number() == SUPPORT_DEFAULT_NEXT_NUMBER
            assert mts_store.get_next_number() == DEFAULT_NEXT_NUMBER

            # Also refuse when Support store is missing or aliases the MTS store
            cog._resolve_confessions_channel = AsyncMock(return_value=support_channel)
            cog._stores.pop(SUPPORT_GUILD_ID)
            res_missing_store = await cog.run_test_samples()
            assert res_missing_store["ok"] is False
            assert "store" in res_missing_store["error"].lower()

            cog._stores[SUPPORT_GUILD_ID] = mts_store
            res_aliased = await cog.run_test_samples()
            assert res_aliased["ok"] is False
            assert "mts" in res_aliased["error"].lower()

            assert mts_channel.sent == []
            assert support_channel.sent == []
            assert mts_store.get_next_number() == DEFAULT_NEXT_NUMBER

        asyncio.run(run())
    finally:
        mts_store.close()
        support_store.close()


def test_local_trigger_watcher_only_for_real_bot_and_stops_on_unload(tmp_path):
    # 1. Non-commands.Bot (FakeBot) does NOT start watcher by default
    (
        mts_store,
        support_store,
        _fake_bot,
        _mts_ch,
        support_ch,
        cog_fake,
        _clock,
        _req_path,
        res_path,
    ) = _setup_dual_cog_with_trigger(tmp_path / "fake")
    try:
        async def run_fake():
            await cog_fake.cog_load()
            assert cog_fake.check_test_request.is_running() is False
            assert support_ch.sent == []
            assert not res_path.exists()
            await cog_fake.cog_unload()

        asyncio.run(run_fake())
    finally:
        mts_store.close()
        support_store.close()

    # 2. Real commands.Bot starts watcher on cog_load, does NOT auto-post without request file,
    #    and stops/cancels watcher cleanly on cog_unload
    real_dir = tmp_path / "real"
    real_mts = ConfessionsStore(real_dir / "confessions.sqlite3")
    real_sup = ConfessionsStore(
        real_dir / "confessions_test.sqlite3",
        default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
        confessions_channel_id=SUPPORT_TEST_CHANNEL_ID,
    )
    req_path = real_dir / "confessions_test_request.json"
    res_path = real_dir / "confessions_test_result.json"

    try:
        async def run_real():
            real_bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
            real_bot.wait_until_ready = AsyncMock(return_value=None)
            cog_real = Confessions(
                real_bot,
                store=real_mts,
                support_store=real_sup,
                test_request_path=req_path,
                test_result_path=res_path,
            )
            assert cog_real._enable_test_watcher is True

            await cog_real.cog_load()
            assert cog_real.check_test_request.is_running() is True
            await asyncio.sleep(0)
            # Never auto-posts on startup when no request file exists
            assert not res_path.exists()
            assert real_sup.get_next_number() == SUPPORT_DEFAULT_NEXT_NUMBER
            assert real_mts.get_next_number() == DEFAULT_NEXT_NUMBER

            # cog_unload stops the watcher loop
            await cog_real.cog_unload()
            await asyncio.sleep(0)
            assert cog_real.check_test_request.is_running() is False
            assert cog_real.check_expired_polls.is_running() is False

        asyncio.run(run_real())
    finally:
        real_mts.close()
        real_sup.close()


def test_local_trigger_watcher_defaults_on_for_autosharded_bot_and_subclass(tmp_path):
    class _ShardedBotSubclass(commands.AutoShardedBot):
        pass

    # Plain fake/mock-like objects remain disabled by default
    fake_store = ConfessionsStore(tmp_path / "plain_mts.sqlite3")
    fake_sup = ConfessionsStore(
        tmp_path / "plain_sup.sqlite3",
        default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
        confessions_channel_id=SUPPORT_TEST_CHANNEL_ID,
    )
    try:
        mock_like = SimpleNamespace(
            user=SimpleNamespace(id=POOPER_APP_ID),
            wait_until_ready=AsyncMock(return_value=None),
            is_owner=AsyncMock(return_value=False),
        )
        cog_mock = Confessions(mock_like, store=fake_store, support_store=fake_sup)
        assert cog_mock._enable_test_watcher is False
        cog_mock_override = Confessions(
            mock_like,
            store=fake_store,
            support_store=fake_sup,
            enable_test_watcher=True,
        )
        assert cog_mock_override._enable_test_watcher is True
    finally:
        fake_store.close()
        fake_sup.close()

    # Real AutoShardedBot and a subclass (mirroring PooperScooper) both enable watcher by default
    for label, bot_cls in (
        ("autosharded", commands.AutoShardedBot),
        ("autosharded_subclass", _ShardedBotSubclass),
    ):
        case_dir = tmp_path / label
        mts_store = ConfessionsStore(case_dir / "confessions.sqlite3")
        sup_store = ConfessionsStore(
            case_dir / "confessions_test.sqlite3",
            default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
            confessions_channel_id=SUPPORT_TEST_CHANNEL_ID,
        )
        req_path = case_dir / "confessions_test_request.json"
        res_path = case_dir / "confessions_test_result.json"
        try:
            async def run_sharded():
                sharded_bot = bot_cls(command_prefix="!", intents=discord.Intents.none())
                assert not isinstance(sharded_bot, commands.Bot)
                assert isinstance(sharded_bot, commands.AutoShardedBot)
                sharded_bot.wait_until_ready = AsyncMock(return_value=None)

                cog = Confessions(
                    sharded_bot,
                    store=mts_store,
                    support_store=sup_store,
                    test_request_path=req_path,
                    test_result_path=res_path,
                )
                assert cog._enable_test_watcher is True

                await cog.cog_load()
                assert cog.check_test_request.is_running() is True
                await asyncio.sleep(0)
                assert not res_path.exists()
                assert sup_store.get_next_number() == SUPPORT_DEFAULT_NEXT_NUMBER
                assert mts_store.get_next_number() == DEFAULT_NEXT_NUMBER

                await cog.cog_unload()
                await asyncio.sleep(0)
                assert cog.check_test_request.is_running() is False
                assert cog.check_expired_polls.is_running() is False

                # Explicit False override still disables watcher
                cog_disabled = Confessions(
                    sharded_bot,
                    store=mts_store,
                    support_store=sup_store,
                    test_request_path=req_path,
                    test_result_path=res_path,
                    enable_test_watcher=False,
                )
                assert cog_disabled._enable_test_watcher is False
                await cog_disabled.cog_load()
                assert cog_disabled.check_test_request.is_running() is False
                await cog_disabled.cog_unload()
                await asyncio.sleep(0)

            asyncio.run(run_sharded())
        finally:
            mts_store.close()
            sup_store.close()



# ----------------------------------------------------------------------
# Strict image validation & video support (mp4 / mov / webm)
# ----------------------------------------------------------------------


def _require_ffmpeg_tools() -> tuple[str, str]:
    ffmpeg_bin = find_ffmpeg_binary("ffmpeg")
    ffprobe_bin = find_ffmpeg_binary("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("ffmpeg/ffprobe not installed in this environment")
    return ffmpeg_bin, ffprobe_bin


def _run_ffmpeg_test_cmd(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "timeout": 20.0,
        "check": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return subprocess.run(args, **kwargs)


def _probe_bytes(data: bytes, demuxer: str) -> dict:
    _, ffprobe_bin = _require_ffmpeg_tools()
    with tempfile.TemporaryDirectory(prefix="test_probe_") as td:
        fp = Path(td) / "probe.bin"
        fp.write_bytes(data)
        cmd = [
            ffprobe_bin,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            demuxer,
        ]
        if demuxer == "mov":
            cmd.extend(["-enable_drefs", "0"])
        cmd.extend(["-show_format", "-show_streams", "-show_chapters", "-of", "json", str(fp)])
        res = _run_ffmpeg_test_cmd(cmd)
        return json.loads(res.stdout.decode("utf-8"))


def _generate_mp4_bytes(
    *,
    with_audio: bool = True,
    with_extras: bool = False,
    rotation: int | None = None,
    faststart: bool = False,
) -> bytes:
    ffmpeg_bin, _ = _require_ffmpeg_tools()
    with tempfile.TemporaryDirectory(prefix="test_mp4_") as td:
        p = Path(td)
        base_out = p / "base.mp4"
        if with_extras:
            srt = p / "sub.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:00,400\nSecretSubtitleLine\n", encoding="utf-8")
            ffmeta = p / "meta.txt"
            ffmeta.write_text(
                ";FFMETADATA1\n"
                "title=SecretGlobalTitle\n"
                "artist=SecretSubmitterName\n"
                "location=+37.7749-122.4194/\n\n"
                "[CHAPTER]\n"
                "TIMEBASE=1/1000\n"
                "START=0\n"
                "END=400\n"
                "title=SecretChapterName\n",
                encoding="utf-8",
            )
            cover = p / "cover.jpg"
            _run_ffmpeg_test_cmd(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=yellow:s=32x32:d=0.1",
                    "-frames:v",
                    "1",
                    str(cover),
                ]
            )
            cmd = [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x48:d=0.4",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=0.4",
                "-f",
                "lavfi",
                "-i",
                "sine=f=880:d=0.4",
                "-i",
                str(srt),
                "-i",
                str(cover),
                "-f",
                "ffmetadata",
                "-i",
                str(ffmeta),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-map",
                "2:a:0",
                "-map",
                "3:s:0",
                "-map",
                "4:v:0",
                "-map_metadata",
                "5",
                "-map_chapters",
                "5",
                "-metadata:s:v:0",
                "handler_name=SecretVideoHandler",
                "-c:v:0",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a:0",
                "aac",
                "-c:a:1",
                "aac",
                "-c:s:0",
                "mov_text",
                "-c:v:1",
                "copy",
                "-disposition:v:1",
                "attached_pic",
            ]
        else:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=64x48:d=0.4",
            ]
            if with_audio:
                cmd.extend(["-f", "lavfi", "-i", "sine=f=440:d=0.4"])
            cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p"])
            if with_audio:
                cmd.extend(["-c:a", "aac"])
            cmd.extend(["-metadata", "title=SecretTitle"])
        if faststart:
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(base_out))
        _run_ffmpeg_test_cmd(cmd)

        if rotation is not None:
            rot_out = p / "rot.mp4"
            _run_ffmpeg_test_cmd(
                [
                    ffmpeg_bin,
                    "-y",
                    "-display_rotation",
                    str(rotation),
                    "-i",
                    str(base_out),
                    "-c",
                    "copy",
                    "-metadata",
                    "title=SecretRotatedTitle",
                    str(rot_out),
                ]
            )
            return rot_out.read_bytes()
        return base_out.read_bytes()


def _generate_mov_bytes(*, audio_codec: str = "aac", rotation: int | None = None) -> bytes:
    ffmpeg_bin, _ = _require_ffmpeg_tools()
    with tempfile.TemporaryDirectory(prefix="test_mov_") as td:
        p = Path(td)
        base_out = p / "base.mov"
        _run_ffmpeg_test_cmd(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=green:s=64x48:d=0.4",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=0.4",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                audio_codec,
                "-metadata",
                "title=SecretMovTitle",
                "-f",
                "mov",
                str(base_out),
            ]
        )
        if rotation is not None:
            rot_out = p / "rot.mov"
            _run_ffmpeg_test_cmd(
                [
                    ffmpeg_bin,
                    "-y",
                    "-display_rotation",
                    str(rotation),
                    "-i",
                    str(base_out),
                    "-c",
                    "copy",
                    "-metadata",
                    "title=SecretMovRotated",
                    "-f",
                    "mov",
                    str(rot_out),
                ]
            )
            return rot_out.read_bytes()
        return base_out.read_bytes()


def _generate_webm_bytes() -> bytes:
    ffmpeg_bin, _ = _require_ffmpeg_tools()
    with tempfile.TemporaryDirectory(prefix="test_webm_") as td:
        out = Path(td) / "clip.webm"
        _run_ffmpeg_test_cmd(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=64x48:d=0.4",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=0.4",
                "-c:v",
                "libvpx",
                "-c:a",
                "libopus",
                "-metadata",
                "title=SecretWebmTitle",
                str(out),
            ]
        )
        return out.read_bytes()


def _generate_audio_only_mp4_bytes(*, with_cover_art: bool = False) -> bytes:
    ffmpeg_bin, _ = _require_ffmpeg_tools()
    with tempfile.TemporaryDirectory(prefix="test_audio_") as td:
        p = Path(td)
        out = p / "audio.mp4"
        if with_cover_art:
            cover = p / "cover.jpg"
            _run_ffmpeg_test_cmd(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=purple:s=32x32:d=0.1",
                    "-frames:v",
                    "1",
                    str(cover),
                ]
            )
            _run_ffmpeg_test_cmd(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=f=440:d=0.4",
                    "-i",
                    str(cover),
                    "-map",
                    "0:a:0",
                    "-map",
                    "1:v:0",
                    "-c:a",
                    "aac",
                    "-c:v",
                    "copy",
                    "-disposition:v:0",
                    "attached_pic",
                    "-f",
                    "mp4",
                    str(out),
                ]
            )
        else:
            _run_ffmpeg_test_cmd(
                [
                    ffmpeg_bin,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=f=440:d=0.4",
                    "-c:a",
                    "aac",
                    "-f",
                    "mp4",
                    str(out),
                ]
            )
        return out.read_bytes()


def test_invalid_and_disguised_images_rejected_privately_without_counter(tmp_path, monkeypatch, caplog):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="secret_alice", display_name="SecretAlice")

    bmp_buf = BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(bmp_buf, format="BMP")
    bmp_bytes = bmp_buf.getvalue()

    real_png = _make_valid_png_bytes((12, 12), (255, 0, 128, 255))
    real_anim_gif = _make_valid_animated_gif_bytes()
    real_anim_webp_buf = BytesIO()
    Image.new("RGB", (6, 6), (255, 0, 0)).save(
        real_anim_webp_buf,
        format="WEBP",
        save_all=True,
        append_images=[Image.new("RGB", (6, 6), (0, 0, 255))],
        duration=100,
        loop=0,
    )
    real_anim_webp = real_anim_webp_buf.getvalue()

    bad_cases = [
        ("disguised_pe_secret.png", "image/png", b"MZ\x90\x00" + b"\x00" * 128),
        ("disguised_elf_secret.jpg", "image/jpeg", b"\x7fELF" + b"\x00" * 128),
        ("disguised_zip_secret.gif", "image/gif", b"PK\x03\x04" + b"\x00" * 128),
        ("disguised_bmp_secret.png", "image/png", bmp_bytes),
        ("truncated_png_secret.png", "image/png", real_png[:24]),
        ("truncated_gif_secret.gif", "image/gif", real_anim_gif[:-12]),
        ("empty_secret.png", "image/png", b""),
    ]

    try:
        async def run():
            start_next = store.get_next_number()
            with caplog.at_level(logging.DEBUG, logger="cogs.confessions"):
                for fname, ctype, payload in bad_cases:
                    inter = _make_interaction(alice, bot=bot)
                    att = FakeAttachment(payload, filename=fname, content_type=ctype)
                    await cog.confess.callback(cog, inter, "bad image test", att)
                    replies = _all_replies(inter)
                    assert len(replies) == 1
                    assert replies[0]["ephemeral"] is True
                    assert channel.sent == []
                    assert store.get_next_number() == start_next

                # Re-encoded output exceeding MAX_IMAGE_BYTES is rejected privately (never posts original!)
                noisy = Image.effect_noise((64, 64), 100).convert("RGB")
                low_q_buf = BytesIO()
                noisy.save(low_q_buf, format="JPEG", quality=10)
                low_q_jpg = low_q_buf.getvalue()
                reencoded_jpg, _ = validate_and_clean_image(low_q_jpg)
                assert len(reencoded_jpg) > len(low_q_jpg)

                monkeypatch.setattr(confessions_mod, "MAX_IMAGE_BYTES", len(low_q_jpg))
                inter_big = _make_interaction(alice, bot=bot)
                att_big = FakeAttachment(low_q_jpg, filename="reencode_bloat_secret.jpg", content_type="image/jpeg")
                await cog.confess.callback(cog, inter_big, "too big after reencode", att_big)
                replies_big = _all_replies(inter_big)
                assert len(replies_big) == 1
                assert replies_big[0]["ephemeral"] is True
                assert "too large" in replies_big[0]["content"].lower()
                assert channel.sent == []
                assert store.get_next_number() == start_next
                monkeypatch.undo()

            # Logs never leak user identity or original filenames
            joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
            assert str(alice.id) not in joined_logs
            assert alice.name not in joined_logs
            assert "secret.png" not in joined_logs
            assert "reencode_bloat_secret" not in joined_logs

        asyncio.run(run())
    finally:
        store.close()

    # Valid animated WebP & GIF still pass cleanly and stay byte-identical
    assert strip_image_metadata(real_anim_gif, ".gif") == real_anim_gif
    assert strip_image_metadata(real_anim_webp, ".webp") == real_anim_webp


def test_video_clean_mp4_mov_webm_metadata_streams_and_rotation():
    # 1. MP4 with metadata, chapters, subtitle, extra audio, and cover art
    complex_mp4 = _generate_mp4_bytes(with_audio=True, with_extras=True)
    cleaned_mp4 = clean_video_bytes(complex_mp4)
    assert cleaned_mp4.ext == ".mp4"
    assert cleaned_mp4.format_name == "mp4"
    # +faststart places moov before mdat
    assert cleaned_mp4.data.index(b"moov") < cleaned_mp4.data.index(b"mdat")
    for secret in (
        b"SecretGlobalTitle",
        b"SecretSubmitterName",
        b"+37.7749",
        b"SecretChapterName",
        b"SecretSubtitleLine",
        b"SecretVideoHandler",
    ):
        assert secret not in cleaned_mp4.data
    probe_mp4 = _probe_bytes(cleaned_mp4.data, "mov")
    assert probe_mp4.get("chapters") == []
    assert [(s["codec_type"], s["codec_name"]) for s in probe_mp4["streams"]] == [
        ("video", "h264"),
        ("audio", "aac"),
    ]
    fmt_tags = probe_mp4["format"].get("tags") or {}
    assert "title" not in fmt_tags
    assert "artist" not in fmt_tags
    assert "location" not in fmt_tags

    # 2. Rotation preservation on MP4 (Display Matrix rotation == 90)
    rot_mp4 = _generate_mp4_bytes(with_audio=False, rotation=90)
    cleaned_rot_mp4 = clean_video_bytes(rot_mp4)
    assert cleaned_rot_mp4.ext == ".mp4"
    assert b"SecretRotatedTitle" not in cleaned_rot_mp4.data
    probe_rot_mp4 = _probe_bytes(cleaned_rot_mp4.data, "mov")
    assert len(probe_rot_mp4["streams"]) == 1
    side_data = probe_rot_mp4["streams"][0].get("side_data_list") or []
    assert any(
        sd.get("side_data_type") == "Display Matrix" and sd.get("rotation") == 90
        for sd in side_data
    )

    # 3. MOV with MP4-compatible codecs (H.264 + AAC) + rotation -> remuxes to MP4 preserving rotation
    rot_mov = _generate_mov_bytes(audio_codec="aac", rotation=90)
    cleaned_rot_mov = clean_video_bytes(rot_mov)
    assert cleaned_rot_mov.ext == ".mp4"
    assert cleaned_rot_mov.format_name == "mp4"
    assert b"SecretMovRotated" not in cleaned_rot_mov.data
    probe_rot_mov = _probe_bytes(cleaned_rot_mov.data, "mov")
    side_data_mov = probe_rot_mov["streams"][0].get("side_data_list") or []
    assert any(
        sd.get("side_data_type") == "Display Matrix" and sd.get("rotation") == 90
        for sd in side_data_mov
    )

    # 4. MOV with MOV-only PCM audio -> stays MOV and strips metadata
    pcm_mov = _generate_mov_bytes(audio_codec="pcm_s16le")
    cleaned_pcm_mov = clean_video_bytes(pcm_mov)
    assert cleaned_pcm_mov.ext == ".mov"
    assert cleaned_pcm_mov.format_name == "mov"
    assert b"SecretMovTitle" not in cleaned_pcm_mov.data
    probe_pcm_mov = _probe_bytes(cleaned_pcm_mov.data, "mov")
    assert [(s["codec_type"], s["codec_name"]) for s in probe_pcm_mov["streams"]] == [
        ("video", "h264"),
        ("audio", "pcm_s16le"),
    ]

    # 5. WebM stays WebM and strips metadata
    raw_webm = _generate_webm_bytes()
    cleaned_webm = clean_video_bytes(raw_webm)
    assert cleaned_webm.ext == ".webm"
    assert cleaned_webm.format_name == "webm"
    assert b"SecretWebmTitle" not in cleaned_webm.data
    probe_webm = _probe_bytes(cleaned_webm.data, "matroska")
    assert [(s["codec_type"], s["codec_name"]) for s in probe_webm["streams"]] == [
        ("video", "vp8"),
        ("audio", "opus"),
    ]


def test_video_rejects_disguised_audio_only_and_malformed_files(tmp_path):
    faststart_mp4 = _generate_mp4_bytes(with_audio=False, faststart=True)
    raw_webm = _generate_webm_bytes()
    audio_only_mp4 = _generate_audio_only_mp4_bytes(with_cover_art=False)
    cover_art_only_mp4 = _generate_audio_only_mp4_bytes(with_cover_art=True)

    rejected_payloads = [
        ("pe_exec.mp4", "video/mp4", b"MZ\x90\x00" + b"\x00" * 256),
        ("elf_exec.mov", "video/quicktime", b"\x7fELF" + b"\x00" * 256),
        ("zip_archive.webm", "video/webm", b"PK\x03\x04" + b"\x00" * 256),
        (
            "hls_playlist.mp4",
            "video/mp4",
            b"#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:1.0,\nhttp://127.0.0.1/secret.ts\n",
        ),
        (
            "concat_playlist.mp4",
            "video/mp4",
            b"ffconcat version 1.0\nfile '/etc/passwd'\n",
        ),
        ("audio_only.mp4", "video/mp4", audio_only_mp4),
        ("cover_art_only.mp4", "video/mp4", cover_art_only_mp4),
        ("truncated.mp4", "video/mp4", faststart_mp4[: len(faststart_mp4) // 2]),
        ("truncated.webm", "video/webm", raw_webm[: len(raw_webm) // 2]),
        ("garbage.mp4", "video/mp4", b"\x00\x00\x00\x18ftypisom" + b"\xff" * 64),
    ]

    for _name, _ctype, payload in rejected_payloads:
        with pytest.raises(VideoProcessingError):
            clean_video_bytes(payload)

    # Also verify end-to-end rejection via /confess without posting or consuming counter
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            start_next = store.get_next_number()
            for fname, ctype, payload in rejected_payloads:
                inter = _make_interaction(alice, bot=bot)
                att = FakeAttachment(payload, filename=fname, content_type=ctype)
                await cog.confess.callback(cog, inter, "bad video attempt", att)
                replies = _all_replies(inter)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert channel.sent == []
                assert store.get_next_number() == start_next

        asyncio.run(run())
    finally:
        store.close()


def test_video_size_limits_reported_actual_guild_and_cleaned_output(tmp_path, monkeypatch):
    valid_mp4 = _generate_mp4_bytes(with_audio=True)
    cleaned_sample = clean_video_bytes(valid_mp4)

    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    guild = bot.get_guild(MTS_GUILD_ID)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            start_next = store.get_next_number()

            # 1. Reported size > 25 MB rejected before reading attachment or consuming counter
            guild.filesize_limit = 50 * 1024 * 1024  # Tier 2 guild: still capped at 25 MB!
            huge_reported = FakeAttachment(
                valid_mp4,
                filename="huge.mp4",
                content_type="video/mp4",
                size=26 * 1024 * 1024,
            )
            inter1 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter1, "too huge", huge_reported)
            assert huge_reported.read_calls == 0
            assert "25 mb" in _all_replies(inter1)[0]["content"].lower()
            assert channel.sent == []
            assert store.get_next_number() == start_next

            # 2. Guild filesize_limit (< 25 MB) rejects reported oversized video before read
            guild.filesize_limit = 10 * 1024 * 1024
            over_guild_reported = FakeAttachment(
                valid_mp4,
                filename="over_guild.mp4",
                content_type="video/mp4",
                size=12 * 1024 * 1024,
            )
            inter2 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter2, "over guild", over_guild_reported)
            assert over_guild_reported.read_calls == 0
            assert "10 mb" in _all_replies(inter2)[0]["content"].lower()
            assert channel.sent == []
            assert store.get_next_number() == start_next

            # 3. Lying reported size (small reported, actual bytes > guild limit) rejected before ffmpeg
            guild.filesize_limit = len(valid_mp4) - 10
            lying_att = FakeAttachment(
                valid_mp4,
                filename="lying.mp4",
                content_type="video/mp4",
                size=100,
            )
            inter3 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter3, "lying size", lying_att)
            assert lying_att.read_calls == 1
            assert "too large" in _all_replies(inter3)[0]["content"].lower()
            assert channel.sent == []
            assert store.get_next_number() == start_next

            # 4. Input fits within guild limit, but cleaned output exceeds guild limit -> rejected!
            guild.filesize_limit = len(valid_mp4) + 50

            async def _bloated_clean(data: bytes, *, max_bytes: int, semaphore=None, **kwargs):
                raise VideoTooLargeError("That video is too large after processing.")

            monkeypatch.setattr(confessions_mod, "clean_video_bytes_async", _bloated_clean)
            bloat_att = FakeAttachment(
                valid_mp4,
                filename="bloat.mp4",
                content_type="video/mp4",
                size=len(valid_mp4),
            )
            inter4 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter4, "bloated output", bloat_att)
            assert "too large" in _all_replies(inter4)[0]["content"].lower()
            assert channel.sent == []
            assert store.get_next_number() == start_next

            # Also verify clean_video_bytes itself rejects when remuxed output exceeds max_bytes
            with pytest.raises(VideoTooLargeError):
                clean_video_bytes(valid_mp4, max_bytes=len(cleaned_sample.data) - 1)

        asyncio.run(run())
    finally:
        store.close()


def test_video_failure_paths_missing_ffmpeg_failure_timeout_cleanup_and_hardening(tmp_path, monkeypatch):
    valid_mp4 = _generate_mp4_bytes(with_audio=True)

    # 1. Fallback to FFMPEG_FALLBACK_DIR when shutil.which returns None
    fake_bin_dir = tmp_path / "fake_ffmpeg_bin"
    fake_bin_dir.mkdir()
    fake_ffmpeg = fake_bin_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    fake_ffmpeg.write_bytes(b"stub")
    monkeypatch.setattr(confessions_video_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(confessions_video_mod, "FFMPEG_FALLBACK_DIR", fake_bin_dir)
    assert find_ffmpeg_binary("ffmpeg") == str(fake_ffmpeg)
    assert find_ffmpeg_binary("ffprobe") is None

    # 2. Missing ffmpeg/ffprobe rejects privately and never posts original bytes
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run_missing():
            start_next = store.get_next_number()
            inter = _make_interaction(alice, bot=bot)
            att = FakeAttachment(valid_mp4, filename="clip.mp4", content_type="video/mp4")
            await cog.confess.callback(cog, inter, "missing ffmpeg test", att)
            replies = _all_replies(inter)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "unavailable" in replies[0]["content"].lower()
            assert channel.sent == []
            assert store.get_next_number() == start_next

        asyncio.run(run_missing())
    finally:
        store.close()

    # Restore real binary discovery for hardening/failure/timeout checks
    monkeypatch.undo()

    # 3. Verify hardened subprocess flags + temp dir cleanup on success, error, and timeout
    recorded_calls: list[tuple[list[str], dict]] = []
    created_tmpdirs: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp
    real_run = subprocess.run

    def _tracking_mkdtemp(*args, **kwargs):
        d = real_mkdtemp(*args, **kwargs)
        created_tmpdirs.append(Path(d))
        return d

    def _spy_run(cmd, **kwargs):
        recorded_calls.append((list(cmd), dict(kwargs)))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(confessions_video_mod.tempfile, "mkdtemp", _tracking_mkdtemp)
    monkeypatch.setattr(confessions_video_mod.subprocess, "run", _spy_run)

    cleaned = clean_video_bytes(valid_mp4)
    assert cleaned.ext == ".mp4"
    assert len(created_tmpdirs) == 1
    assert not created_tmpdirs[0].exists()
    assert len(recorded_calls) == 2

    probe_cmd, probe_kwargs = recorded_calls[0]
    ffmpeg_cmd, ffmpeg_kwargs = recorded_calls[1]
    assert isinstance(probe_cmd, list) and probe_kwargs["shell"] is False
    assert probe_kwargs["stdin"] is subprocess.DEVNULL
    assert "-protocol_whitelist" in probe_cmd and "file" in probe_cmd
    assert "-f" in probe_cmd and "mov" in probe_cmd
    assert "-enable_drefs" in probe_cmd and "0" in probe_cmd

    assert isinstance(ffmpeg_cmd, list) and ffmpeg_kwargs["shell"] is False
    assert ffmpeg_kwargs["stdin"] is subprocess.DEVNULL
    assert "-nostdin" in ffmpeg_cmd
    assert "-protocol_whitelist" in ffmpeg_cmd and "file" in ffmpeg_cmd
    assert "-enable_drefs" in ffmpeg_cmd
    assert "-map_metadata" in ffmpeg_cmd and "-map_metadata:s" in ffmpeg_cmd
    assert "-map_chapters" in ffmpeg_cmd
    assert "+bitexact" in ffmpeg_cmd
    assert "+faststart" in ffmpeg_cmd
    if os.name == "nt":
        assert ffmpeg_kwargs.get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert ffmpeg_kwargs.get("startupinfo") is not None

    # 4. ffmpeg non-zero exit cleans up temp dir and raises VideoProcessingError
    def _failing_ffmpeg(cmd, **kwargs):
        if "ffmpeg" in Path(cmd[0]).name.lower():
            return subprocess.CompletedProcess(cmd, returncode=1, stdout=b"", stderr=b"remux boom")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(confessions_video_mod.subprocess, "run", _failing_ffmpeg)
    created_tmpdirs.clear()
    with pytest.raises(VideoProcessingError):
        clean_video_bytes(valid_mp4)
    assert len(created_tmpdirs) == 1
    assert not created_tmpdirs[0].exists()

    # 5. ffmpeg timeout cleans up temp dir and raises VideoTimeoutError
    def _timeout_ffmpeg(cmd, **kwargs):
        if "ffmpeg" in Path(cmd[0]).name.lower():
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(confessions_video_mod.subprocess, "run", _timeout_ffmpeg)
    created_tmpdirs.clear()
    with pytest.raises(VideoTimeoutError):
        clean_video_bytes(valid_mp4)
    assert len(created_tmpdirs) == 1
    assert not created_tmpdirs[0].exists()


def test_video_concurrency_semaphore_held_across_cancellation(monkeypatch):
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    call_count = 0

    def _blocking_clean(data: bytes, **kwargs) -> CleanedVideo:
        nonlocal call_count
        call_count += 1
        my_id = call_count
        if my_id == 1:
            first_started.set()
            release_first.wait(timeout=5.0)
            return CleanedVideo(data=b"one", ext=".mp4", format_name="mp4")
        second_started.set()
        return CleanedVideo(data=b"two", ext=".mp4", format_name="mp4")

    monkeypatch.setattr(confessions_video_mod, "clean_video_bytes", _blocking_clean)

    async def run():
        sem = asyncio.Semaphore(1)
        task1 = asyncio.create_task(clean_video_bytes_async(b"a", semaphore=sem))
        # Wait until worker thread #1 is actively running
        for _ in range(100):
            if first_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert first_started.is_set()

        # Cancel awaiting task #1 while its worker thread is still blocked
        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1

        # Start task #2; semaphore MUST still be held because worker #1 hasn't finished!
        task2 = asyncio.create_task(clean_video_bytes_async(b"b", semaphore=sem))
        await asyncio.sleep(0.05)
        assert not second_started.is_set()
        assert not task2.done()

        # Release worker #1 -> semaphore releases -> task #2 runs and completes
        release_first.set()
        res2 = await asyncio.wait_for(task2, timeout=5.0)
        assert res2.data == b"two"
        assert second_started.is_set()

    asyncio.run(run())


def test_video_posting_via_slash_confess_and_modal_including_video_only_and_log_hygiene(tmp_path, caplog):
    raw_mp4 = _generate_mp4_bytes(with_audio=True, with_extras=True)
    raw_webm = _generate_webm_bytes()

    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    secret_user = FakeMember(777888999, name="nick_secret_user", display_name="NickSecretDisplay")
    try:
        async def run():
            with caplog.at_level(logging.DEBUG, logger="cogs.confessions"):
                # 1. /confess with text + MP4 (even with generic filename & octet-stream MIME!)
                mp4_att = FakeAttachment(
                    raw_mp4,
                    filename="nick_home_video_private.bin",
                    content_type="application/octet-stream",
                )
                inter1 = _make_interaction(secret_user, bot=bot)
                await cog.confess.callback(cog, inter1, "check out this clip", mp4_att)
                assert inter1.response.modals == []
                assert len(channel.sent) == 1
                post1 = channel.sent[0]
                assert _mentions_none(post1["allowed_mentions"])
                assert post1["embed"].title == "Anonymous Confession (#3418)"
                assert post1["embed"].description == '"check out this clip"'
                # Video MUST NOT call embed.set_image(...)
                assert post1["embed"].image.url is None
                uploaded1 = post1["file"]
                assert isinstance(uploaded1, discord.File)
                assert uploaded1.filename == "confession_3418.mp4"
                assert "nick_home_video_private" not in uploaded1.filename
                uploaded1.fp.seek(0)
                cleaned_mp4_bytes = uploaded1.fp.read()
                assert b"SecretGlobalTitle" not in cleaned_mp4_bytes
                assert store.get_entry(3418).has_image is True
                assert _all_replies(inter1)[0]["ephemeral"] is True
                assert "#3418" in _all_replies(inter1)[0]["content"]

                # 2. Modal video-only confession (empty text + WebM) -> same message, no embed image, has_image=True
                inter_btn = _make_interaction(secret_user, bot=bot)
                await cog.handle_sticky_confess_button(inter_btn)
                assert len(inter_btn.response.modals) == 1
                modal = inter_btn.response.modals[0]
                assert isinstance(modal, ConfessionModal)
                webm_att = FakeAttachment(
                    raw_webm,
                    filename="my_secret_recording.webm",
                    content_type="video/webm",
                )
                modal.confession_label.component._value = ""
                modal.image_label.component._values = [webm_att]
                inter2 = _make_interaction(secret_user, bot=bot)
                await modal.on_submit(inter2)
                assert len(channel.sent) == 2
                post2 = channel.sent[1]
                assert post2["embed"].title == "Anonymous Confession (#3419)"
                assert post2["embed"].description is None
                assert post2["embed"].image.url is None
                uploaded2 = post2["file"]
                assert isinstance(uploaded2, discord.File)
                assert uploaded2.filename == "confession_3419.webm"
                assert "my_secret_recording" not in uploaded2.filename
                uploaded2.fp.seek(0)
                assert b"SecretWebmTitle" not in uploaded2.fp.read()
                assert store.get_entry(3419).has_image is True
                assert _all_replies(inter2)[0]["ephemeral"] is True
                assert "#3419" in _all_replies(inter2)[0]["content"]

                # 3. /confess with video but empty text is STILL rejected and never opens a modal
                next_before = store.get_next_number()
                inter3 = _make_interaction(secret_user, bot=bot)
                await cog.confess.callback(cog, inter3, "   ", mp4_att)
                assert inter3.response.modals == []
                assert len(channel.sent) == 2
                assert store.get_next_number() == next_before
                assert _all_replies(inter3)[0]["ephemeral"] is True

            # Verify neither submitter identity nor original filenames appear in logs
            joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
            assert str(secret_user.id) not in joined_logs
            assert secret_user.name not in joined_logs
            assert secret_user.display_name not in joined_logs
            assert "nick_home_video_private" not in joined_logs
            assert "my_secret_recording" not in joined_logs

        asyncio.run(run())
    finally:
        store.close()
