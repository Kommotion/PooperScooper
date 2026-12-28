"""Unit tests for built-in anonymous confessions, polls, replies, and mod tools."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sqlite3
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView
from PIL import Image, PngImagePlugin
import pytest

from cogs.confessions import (
    CONFESSADMIN_USAGE,
    OLD_CONFESSIONS_BOT_ID,
    POLL_DURATION_SECONDS,
    PREVIEW_BUTTON_MESSAGE,
    PREVIEW_CHANNEL_ID,
    PREVIEW_GUILD_ID,
    PREVIEW_REQUEST_MAX_AGE_SECONDS,
    PREVIEW_REQUEST_PATH,
    PREVIEW_RESULT_PATH,
    SYNC_ARCHIVED_THREADS_LIMIT,
    THREAD_AUTO_ARCHIVE_MINUTES,
    ConfessionModal,
    Confessions,
    PollModal,
    PollVoteButton,
    PreviewButton,
    ReplyButton,
    ReplyModal,
    StickyConfessButton,
    StickyPollButton,
    build_confession_embed,
    build_poll_embed,
    build_poll_view,
    build_preview_view,
    build_reply_embed,
    build_reply_view,
    build_sticky_view,
    random_confession_colour,
    strip_image_metadata,
)
from cogs.utils.confessions_store import (
    DEFAULT_DB_PATH,
    DEFAULT_NEXT_NUMBER,
    MTS_CONFESSIONS_CHANNEL_ID,
    MTS_GUILD_ID,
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


class FakeAttachment:
    def __init__(
        self,
        data: bytes = b"\x89PNG\r\n\x1a\nfakepng",
        *,
        filename: str = "my_personal_photo_nick.png",
        content_type: str | None = "image/png",
        size: int | None = None,
    ) -> None:
        self._data = data
        self.filename = filename
        self.content_type = content_type
        self.size = len(data) if size is None else size
        self.url = f"https://cdn.discordapp.com/attachments/secret/{filename}"

    async def read(self) -> bytes:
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
    ) -> None:
        self.id = guild_id
        self.channels: dict[int, object] = dict(channels or {})
        self.active_thread_list: list[FakeThread] = list(active_thread_list or [])
        self.active_threads_error = active_threads_error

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
    author: FakeMember | None = None,
    subcommand_passed: str | None = None,
) -> SimpleNamespace:
    bot.is_owner = AsyncMock(return_value=owner)
    return SimpleNamespace(
        author=author or FakeMember(1, name="Nick"),
        guild=SimpleNamespace(id=MTS_GUILD_ID),
        channel=FakeTextChannel(999, "admin"),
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
    with_preview_channel: bool = False,
    enable_preview_watcher: bool = False,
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

    if with_preview_channel:
        preview_guild = FakeGuild(PREVIEW_GUILD_ID)
        preview_channel = FakeTextChannel(
            PREVIEW_CHANNEL_ID,
            "preview-test",
            guild_id=PREVIEW_GUILD_ID,
            guild=preview_guild,
            bot_channels=bot.channels,
        )
        bot.guilds_map[PREVIEW_GUILD_ID] = preview_guild
        bot.channels[PREVIEW_CHANNEL_ID] = preview_channel
        preview_guild.channels[PREVIEW_CHANNEL_ID] = preview_channel

    clock = now_ref if now_ref is not None else [1_750_000_000.0]
    cog = Confessions(
        bot,
        store=store,
        now_fn=lambda: clock[0],
        preview_request_path=tmp_path / "confessions_preview_request.json",
        preview_result_path=tmp_path / "confessions_preview_result.json",
        enable_preview_watcher=enable_preview_watcher,
    )
    bot.cogs["Confessions"] = cog
    return store, bot, channel, cog, clock


# ----------------------------------------------------------------------
# Registration, store & counter persistence
# ----------------------------------------------------------------------


def test_registration_constants_and_command_shape():
    assert DEFAULT_DB_PATH == DATA_DIR / "confessions.sqlite3"
    assert DEFAULT_NEXT_NUMBER == 3418
    assert PREVIEW_GUILD_ID == 1045144253627637830
    assert PREVIEW_CHANNEL_ID == 1045149015756521493
    assert PREVIEW_REQUEST_PATH == DATA_DIR / "confessions_preview_request.json"
    assert PREVIEW_RESULT_PATH == DATA_DIR / "confessions_preview_result.json"
    assert "cogs.confessions" in initial_extensions
    assert "cogs.confessions" not in _HALLOWEEN_EXTENSIONS
    assert initial_extensions.index("cogs.confessions") == initial_extensions.index("cogs.predictions") + 1

    app_cmds = {cmd.name: cmd for cmd in Confessions.__cog_app_commands__}
    assert set(app_cmds.keys()) == {
        "confess",
        "poll",
        "reply",
        "confess-delete",
        "confess-ban",
        "confess-unban",
    }
    for mod_name in ("confess-delete", "confess-ban", "confess-unban"):
        assert app_cmds[mod_name].default_permissions == discord.Permissions(manage_messages=True)

    assert Confessions.confessadmin.hidden is True
    assert set(Confessions.confessadmin.all_commands.keys()) == {
        "status",
        "set-counter",
        "sync-counter",
        "preview",
    }
    assert list(inspect.signature(Confessions.confessadmin_preview.callback).parameters.keys()) == [
        "self",
        "ctx",
    ]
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

        store1.save_entry(n1, "confession", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 5001, 111, content="first")
        store1.save_entry(n2, "poll", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 5002, 222, content="q?")
        store1.create_poll(n2, "q?", ["Yes", "No"], 1_800_000_000.0, 5002, MTS_CONFESSIONS_CHANNEL_ID)
        store1.save_entry(
            n3,
            "reply",
            MTS_GUILD_ID,
            9001,
            5003,
            333,
            content="reply text",
            thread_id=9001,
            parent_number=n1,
        )
        store1.set_latest_sticky(5002, n2)
        store1.ban_user(MTS_GUILD_ID, 999, banned_by=1, reason="spam", source_number=n1)

        with pytest.raises(ValueError):
            store1.set_next_number(0)
    finally:
        store1.close()

    # Reopen from disk and confirm everything persisted
    store2 = ConfessionsStore(db_path)
    try:
        assert store2.get_next_number() == 3421
        assert store2.allocate_number() == 3421
        assert store2.get_latest_sticky() == (5002, 3419)
        assert store2.get_entry(3418).kind == "confession"
        assert store2.get_entry(3419).kind == "poll"
        assert store2.get_entry(3420).parent_number == 3418
        assert store2.get_entry_by_message_id(5003).number == 3420
        assert store2.get_poll(3419).options == ("Yes", "No")
        assert store2.is_banned(MTS_GUILD_ID, 999) is True
        summary = store2.get_status_summary(MTS_GUILD_ID)
        assert "enabled" not in summary
        assert summary["confessions_channel_id"] == MTS_CONFESSIONS_CHANNEL_ID
        assert summary["next_number"] == 3422
        assert summary["active_polls"] == 1
        assert summary["banned_users"] == 1
    finally:
        store2.close()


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
    #    preserved counter/entries/polls/votes/bans
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    legacy_db = legacy_dir / "confessions.sqlite3"
    seed = ConfessionsStore(legacy_db)
    other_channel_id = 555555555555555555
    try:
        seed.set_next_number(4100)
        seed.save_entry(4098, "confession", MTS_GUILD_ID, other_channel_id, 77001, 101, content="old test entry")
        seed.save_entry(4099, "poll", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 77002, 101, content="Due live poll?")
        seed.create_poll(4099, "Due live poll?", ["A", "B"], 1_749_999_990.0, 77002, MTS_CONFESSIONS_CHANNEL_ID)
        seed.record_vote(4099, 202, 0, voted_at=1_749_999_000.0)
        seed.ban_user(MTS_GUILD_ID, 888, banned_by=1, reason="legacy ban")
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
        preview_request_path=legacy_dir / "confessions_preview_request.json",
        preview_result_path=legacy_dir / "confessions_preview_result.json",
    )
    bot.cogs["Confessions"] = cog
    try:
        assert store.get_next_number() == 4100
        assert store.get_entry(4098) is not None
        assert store.get_poll(4099) is not None
        assert store.get_poll_vote_counts(4099) == [1, 0]
        assert store.is_banned(MTS_GUILD_ID, 888) is True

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
            await cog.reply.callback(cog, inter3, 4098, "Reply stays on parent thread")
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


def test_text_image_only_and_text_plus_image_confessions(tmp_path):
    store, bot, channel, cog, _clock = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            # 1. Text confession (including uncensored words and @everyone — AllowedMentions.none blocks pings)
            inter1 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter1, "fuck @everyone I drank all the ranch", None)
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

            # 2. Image-only confession (re-uploaded bytes as fresh discord.File, NO placeholder description)
            img_bytes = b"\x89PNG\r\n\x1a\nreupload-test-payload"
            att = FakeAttachment(img_bytes, filename="leaked_real_name.png", content_type="image/png")
            inter2 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter2, None, att)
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
            assert uploaded_file.fp.read() == img_bytes
            assert store.get_entry(3419).has_image is True

            # 3. Text + image confession
            gif_bytes = b"GIF89a-animated"
            gif_att = FakeAttachment(gif_bytes, filename="reaction.gif", content_type="image/gif")
            inter3 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter3, "look at this gif", gif_att)
            assert len(channel.sent) == 3
            post3 = channel.sent[2]
            assert post3["embed"].title == "Anonymous Confession (#3420)"
            assert post3["embed"].description == '"look at this gif"'
            assert post3["embed"].image.url == "attachment://confession_3420.gif"
            assert post3["file"].filename == "confession_3420.gif"

            # 4. Invalid file type rejected cleanly
            bad_att = FakeAttachment(b"exe", filename="virus.exe", content_type="application/octet-stream")
            inter4 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter4, "bad file", bad_att)
            assert len(channel.sent) == 3
            assert "only images and gifs" in _all_replies(inter4)[0]["content"].lower()

            # 5. Oversized image (> 25 MB) rejected cleanly
            huge_att = FakeAttachment(b"x", filename="huge.png", content_type="image/png", size=26 * 1024 * 1024)
            inter5 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter5, None, huge_att)
            assert len(channel.sent) == 3
            assert "25 mb" in _all_replies(inter5)[0]["content"].lower()

            # 6. /confess with no args opens ConfessionModal
            inter6 = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter6, None, None)
            assert len(inter6.response.modals) == 1
            assert isinstance(inter6.response.modals[0], ConfessionModal)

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
            # /poll opens PollModal
            inter_open = _make_interaction(alice, bot=bot)
            await cog.poll.callback(cog, inter_open)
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

            # /reply with reply=None opens ReplyModal prefilled with default_target
            inter_modal = _make_interaction(bob, bot=bot)
            await cog.reply.callback(cog, inter_modal, 3418, None)
            assert len(inter_modal.response.modals) == 1
            modal = inter_modal.response.modals[0]
            assert isinstance(modal, ReplyModal)
            assert modal.target_input.default == "3418"

            # First reply to older confession #3418 -> creates public thread with 3-day archive (4320)
            inter_r1 = _make_interaction(bob, bot=bot)
            await cog.reply.callback(cog, inter_r1, 3418, "First anonymous reply!")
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
            await cog.reply.callback(cog, inter_r2, 3418, "Second reply in same thread")
            assert len(msg_old.create_thread_calls) == 1
            assert len(thread.sent) == 2
            assert thread.sent[1]["embed"].title == "Anonymous Reply (#3421)"

            # Replying using a reply's number (#3420) resolves cleanly to parent #3418's thread
            inter_r3 = _make_interaction(bob, bot=bot)
            await cog.reply.callback(cog, inter_r3, 3420, "Replying via reply number")
            assert len(thread.sent) == 3
            assert thread.sent[2]["embed"].title == "Anonymous Reply (#3422)"
            assert store.get_entry(3422).parent_number == 3418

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

            m_prev = PreviewButton.__discord_ui_compiled_template__.fullmatch("preview:poll:4:0")
            assert m_prev is not None
            b_prev = await PreviewButton.from_custom_id(dummy_inter, dummy_btn, m_prev)
            assert isinstance(b_prev, PreviewButton)
            assert b_prev.tag == "poll:4:0"
            assert b_prev.custom_id == "preview:poll:4:0"

            # cog_load registers dynamic items and Delete context menu, does NOT start preview watcher for FakeBot
            await cog.cog_load()
            assert set(bot.dynamic_items) == {
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
                PreviewButton,
            }
            assert cog.check_preview_request.is_running() is False
            cm = bot.tree.get_command("Delete", type=discord.AppCommandType.message)
            assert cm is not None
            assert cm.default_permissions == discord.Permissions(manage_messages=True)

            # cog_unload cleans them up
            await cog.cog_unload()
            assert bot.dynamic_items == []
            assert bot.tree.get_command("Delete", type=discord.AppCommandType.message) is None

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Moderation: /confess-delete, Apps > Delete, /confess-ban, /confess-unban
# ----------------------------------------------------------------------


def test_mod_delete_context_menu_ban_and_unban(tmp_path):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="secret_alice", display_name="SecretAlice")
    bob = FakeMember(102, name="bob", display_name="Bob")
    mod = FakeMember(999, name="mod", display_name="Mod", manage_messages=True)
    try:
        async def run():
            # Alice posts #3418 and #3419
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="First secret")
            msg1 = channel.sent[0]["message"]
            await cog.submit_confession(_make_interaction(alice, bot=bot), text="Second secret")
            msg2 = channel.sent[1]["message"]

            # Non-mod cannot use /confess-delete or context menu
            inter_no_perm = _make_interaction(bob, bot=bot, manage_messages=False)
            await cog.confess_delete.callback(cog, inter_no_perm, 3418)
            assert msg1.deleted is False
            assert "manage messages" in _all_replies(inter_no_perm)[0]["content"].lower()

            # Mod uses /confess-delete on #3418
            inter_del = _make_interaction(mod, bot=bot)
            await cog.confess_delete.callback(cog, inter_del, 3418)
            assert msg1.deleted is True
            assert store.get_entry(3418).is_deleted is True
            assert "deleted #3418" in _all_replies(inter_del)[0]["content"].lower()

            # Mod uses right-click Apps > Delete context menu on #3419
            inter_cm = _make_interaction(mod, bot=bot)
            await cog.delete_confession_context_menu(inter_cm, msg2)
            assert msg2.deleted is True
            assert store.get_entry(3419).is_deleted is True
            assert "deleted #3419" in _all_replies(inter_cm)[0]["content"].lower()

            # Context menu on an untracked message responds cleanly
            untracked = FakeMessage(999999, channel=channel)
            inter_cm_bad = _make_interaction(mod, bot=bot)
            await cog.delete_confession_context_menu(inter_cm_bad, untracked)
            assert untracked.deleted is False
            assert "not a tracked" in _all_replies(inter_cm_bad)[0]["content"].lower()

            # Mod bans author of #3418 by confession number — MUST NOT leak author identity!
            inter_ban_num = _make_interaction(mod, bot=bot)
            await cog.confess_ban.callback(cog, inter_ban_num, 3418, None, "spamming")
            ban_reply = _all_replies(inter_ban_num)[0]["content"]
            assert _all_replies(inter_ban_num)[0]["ephemeral"] is True
            assert "#3418" in ban_reply
            assert "101" not in ban_reply
            assert "secret_alice" not in ban_reply.lower()
            assert "secretalice" not in ban_reply.lower()
            assert store.is_banned(MTS_GUILD_ID, alice.id) is True

            # Banned user (Alice) is rejected from confess, poll, reply, and buttons
            for fn in (
                lambda inter: cog.confess.callback(cog, inter, "blocked", None),
                lambda inter: cog.poll.callback(cog, inter),
                lambda inter: cog.reply.callback(cog, inter, 3418, "blocked"),
                lambda inter: cog.handle_sticky_confess_button(inter),
                lambda inter: cog.handle_sticky_poll_button(inter),
                lambda inter: cog.handle_reply_button(inter, 3418),
            ):
                inter_b = _make_interaction(alice, bot=bot)
                await fn(inter_b)
                replies = _all_replies(inter_b)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert "banned" in replies[0]["content"].lower()
                assert inter_b.response.modals == []

            # Unban by confession number (without leaking identity)
            inter_unban_num = _make_interaction(mod, bot=bot)
            await cog.confess_unban.callback(cog, inter_unban_num, 3418, None)
            unban_reply = _all_replies(inter_unban_num)[0]["content"]
            assert "101" not in unban_reply
            assert "secret_alice" not in unban_reply.lower()
            assert store.is_banned(MTS_GUILD_ID, alice.id) is False

            # Alice can confess again after unban
            inter_ok = _make_interaction(alice, bot=bot)
            await cog.confess.callback(cog, inter_ok, "I am back", None)
            assert store.get_entry(3420) is not None

            # Ban and unban directly by user
            inter_ban_u = _make_interaction(mod, bot=bot)
            await cog.confess_ban.callback(cog, inter_ban_u, None, bob, "trolling")
            assert store.is_banned(MTS_GUILD_ID, bob.id) is True

            inter_unban_u = _make_interaction(mod, bot=bot)
            await cog.confess_unban.callback(cog, inter_unban_u, None, bob)
            assert store.is_banned(MTS_GUILD_ID, bob.id) is False

        asyncio.run(run())
    finally:
        store.close()


# ----------------------------------------------------------------------
# Non-MTS guild and DM rejection
# ----------------------------------------------------------------------


def test_non_mts_guild_and_dm_rejection(tmp_path):
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, manage_messages=True)
    try:
        async def run():
            for bad_gid in (None, 1234567890):
                for call in (
                    lambda inter: cog.confess.callback(cog, inter, "hi", None),
                    lambda inter: cog.poll.callback(cog, inter),
                    lambda inter: cog.reply.callback(cog, inter, 3418, "hi"),
                    lambda inter: cog.confess_delete.callback(cog, inter, 3418),
                    lambda inter: cog.confess_ban.callback(cog, inter, 3418, None, None),
                    lambda inter: cog.confess_unban.callback(cog, inter, 3418, None),
                    lambda inter: cog.handle_sticky_confess_button(inter),
                    lambda inter: cog.handle_poll_vote(inter, 3418, 0),
                ):
                    inter = _make_interaction(alice, bot=bot, guild_id=bad_gid)
                    await call(inter)
                    replies = _all_replies(inter)
                    assert len(replies) == 1
                    assert replies[0]["ephemeral"] is True
                    assert "menaces to sobriety" in replies[0]["content"].lower()
            assert channel.sent == []

        asyncio.run(run())
    finally:
        store.close()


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
                (cog.confessadmin_preview, ()),
            ):
                ctx = _make_ctx(bot, cog, owner=False, command=cmd)
                await cmd.callback(cog, ctx, *args)
                assert ctx.reply.await_count == 0
            assert store.get_next_number() == 3418

            # cog_command_error silently ignores CheckFailure for confessadmin
            err_ctx = _make_ctx(bot, cog, owner=False, command=cog.confessadmin)
            await cog.cog_command_error(err_ctx, commands.NotOwner("not owner"))
            assert err_ctx.reply.await_count == 0

            # Owner: !confessadmin (default status) — no enabled/test-mode fields
            ctx_root = _make_ctx(bot, cog, owner=True, command=cog.confessadmin)
            await cog.confessadmin.callback(cog, ctx_root)
            status_msg = ctx_root.reply.await_args.args[0]
            assert "#3418" in status_msg
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in status_msg
            assert "Active polls" in status_msg
            assert "Banned users" in status_msg
            assert "DISABLED" not in status_msg
            assert "ENABLED" not in status_msg
            assert "test mode" not in status_msg.lower()
            assert _mentions_none(ctx_root.reply.await_args.kwargs["allowed_mentions"])

            # Owner: unknown subcommand prints updated usage (no enable/disable/channel)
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
            assert "preview" in usage_msg
            assert "set-counter" in usage_msg
            assert "sync-counter" in usage_msg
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
            store.save_entry(3700, "confession", MTS_GUILD_ID, MTS_CONFESSIONS_CHANNEL_ID, 60001, 1, content="live post")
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
# Isolated preview (!confessadmin preview & local request file trigger)
# ----------------------------------------------------------------------


def test_preview_command_owner_only_posts_samples_to_test_channel_and_isolates_store(tmp_path):
    clock = [1_750_000_000.0]
    store, bot, live_channel, cog, _ = _setup_cog(
        tmp_path,
        now_ref=clock,
        with_preview_channel=True,
    )
    preview_channel = bot.channels[PREVIEW_CHANNEL_ID]
    alice = FakeMember(101, name="alice")
    try:
        # Seed live store with an existing counter & sticky to prove preview NEVER touches them
        store.set_next_number(3900)
        store.set_latest_sticky(88888, 3899)

        async def run():
            # Non-owner receives no response and nothing is posted
            ctx_non_owner = _make_ctx(bot, cog, owner=False, command=cog.confessadmin_preview)
            await cog.confessadmin_preview.callback(cog, ctx_non_owner)
            assert ctx_non_owner.reply.await_count == 0
            assert preview_channel.sent == []
            assert live_channel.sent == []

            # Owner runs !confessadmin preview
            ctx_owner = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_preview)
            await cog.confessadmin_preview.callback(cog, ctx_owner)

            # Live #confessions is completely untouched
            assert live_channel.sent == []

            # Live store is completely untouched
            assert store.get_next_number() == 3900
            assert store.get_latest_sticky() == (88888, 3899)
            assert store.get_highest_entry_number() is None
            assert store.list_active_polls() == []

            # Exactly 4 channel posts in Pooperscooper Support test channel:
            # text confession (#1), image-only confession (#2), active poll (#4), ended poll (#5)
            assert len(preview_channel.sent) == 4
            p_text, p_img, p_active, p_ended = preview_channel.sent

            # All posts marked as preview & use AllowedMentions.none()
            for post in preview_channel.sent:
                assert "[PREVIEW]" in post["content"]
                assert _mentions_none(post["allowed_mentions"])

            # 1. Text confession (#1) with sticky stripped after rotation
            assert p_text["embed"].title == "Anonymous Confession (#1)"
            assert p_text["embed"].description is not None
            assert p_text["message"].view is None

            # 2. Reply thread on #1 with auto_archive_duration=4320 and anonymous reply (#3)
            assert p_text["message"].create_thread_calls == [
                {
                    "name": "Confession Replies (#1)",
                    "auto_archive_duration": THREAD_AUTO_ARCHIVE_MINUTES,
                }
            ]
            thread = p_text["message"].thread
            assert thread is not None
            assert len(thread.sent) == 1
            p_reply = thread.sent[0]
            assert "[PREVIEW]" in p_reply["content"]
            assert p_reply["embed"].title == "Anonymous Reply (#3)"
            assert _mentions_none(p_reply["allowed_mentions"])

            # 3. Image-only confession (#2): valid PNG passed through strip_image_metadata, description=None, sticky stripped
            assert p_img["embed"].title == "Anonymous Confession (#2)"
            assert p_img["embed"].description is None
            assert p_img["embed"].image.url == "attachment://preview_confession_2.png"
            uploaded_file = p_img["file"]
            assert isinstance(uploaded_file, discord.File)
            assert uploaded_file.filename == "preview_confession_2.png"
            uploaded_file.fp.seek(0)
            png_bytes = uploaded_file.fp.read()
            assert b"preview-metadata-to-strip" not in png_bytes
            with Image.open(BytesIO(png_bytes)) as im:
                assert im.format == "PNG"
                assert "Comment" not in im.info
            assert p_img["message"].view is None

            # 4. Active poll (#4): sticky stripped, active poll vote buttons preserved
            assert p_active["embed"].title == "Anonymous Confession (#4)"
            assert "**Ends**" in p_active["embed"].description
            active_btns = list(p_active["message"].view.children)
            assert len(active_btns) == 3
            assert all(isinstance(b, PreviewButton) and not b.item.disabled for b in active_btns)

            # 5. Ended poll (#5): vote counts, green winner, keeps newest preview sticky buttons
            assert p_ended["embed"].title == "Anonymous Confession (#5)"
            assert "**Ended**" in p_ended["embed"].description
            assert "5 votes" in p_ended["embed"].description
            ended_btns = list(p_ended["message"].view.children)
            assert len(ended_btns) == 6  # 3 ended poll buttons + 3 sticky preview buttons
            poll_row = [b for b in ended_btns if b.row == 0]
            sticky_row = [b for b in ended_btns if b.row == 1]
            assert len(poll_row) == 3
            assert len(sticky_row) == 3
            assert all(b.item.disabled for b in poll_row)
            assert poll_row[0].item.style == discord.ButtonStyle.success
            assert poll_row[0].item.label == "Cats (5)"

            # Preview buttons NEVER use live custom_ids and NEVER match live DynamicItem templates
            live_templates = (
                StickyConfessButton.__discord_ui_compiled_template__,
                StickyPollButton.__discord_ui_compiled_template__,
                ReplyButton.__discord_ui_compiled_template__,
                PollVoteButton.__discord_ui_compiled_template__,
            )
            all_preview_buttons = [
                *active_btns,
                *ended_btns,
                *list(p_reply["message"].view.children),
            ]
            for btn in all_preview_buttons:
                assert isinstance(btn, PreviewButton)
                cid = btn.custom_id
                assert not cid.startswith("confess:")
                assert "confess:" not in cid
                for tmpl in live_templates:
                    assert tmpl.fullmatch(cid) is None

            # Clicking any preview button only replies privately that it is a preview,
            # and never opens modals or modifies live store or posts to live channel
            for btn in (sticky_row[0], sticky_row[1], sticky_row[2], active_btns[0]):
                inter = _make_interaction(alice, bot=bot)
                await btn.callback(inter)
                replies = _all_replies(inter)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert replies[0]["content"] == PREVIEW_BUTTON_MESSAGE
                assert inter.response.modals == []
            assert live_channel.sent == []
            assert store.get_next_number() == 3900

            # Reply reports message IDs, thread ID, and Discord links
            reply_text = ctx_owner.reply.await_args.args[0]
            assert str(PREVIEW_CHANNEL_ID) in reply_text
            assert str(p_text["message"].id) in reply_text
            assert str(p_img["message"].id) in reply_text
            assert str(p_active["message"].id) in reply_text
            assert str(p_ended["message"].id) in reply_text
            assert str(thread.id) in reply_text
            assert f"https://discord.com/channels/{PREVIEW_GUILD_ID}/{PREVIEW_CHANNEL_ID}/" in reply_text

            # Concurrent previews are serialized with _preview_lock
            orig_send = preview_channel.send
            in_flight = 0
            max_in_flight = 0

            async def tracked_send(*args, **kwargs):
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                await asyncio.sleep(0.01)
                try:
                    return await orig_send(*args, **kwargs)
                finally:
                    in_flight -= 1

            preview_channel.send = tracked_send
            try:
                r1, r2 = await asyncio.gather(cog.run_preview(), cog.run_preview())
                assert r1["ok"] is True and r2["ok"] is True
                assert max_in_flight == 1
            finally:
                preview_channel.send = orig_send

        asyncio.run(run())
    finally:
        store.close()


def test_preview_refuses_wrong_destination_and_live_channel(tmp_path):
    store, bot, live_channel, cog, _ = _setup_cog(tmp_path, with_preview_channel=False)
    try:
        async def run():
            # 1. Preview channel missing
            res_missing = await cog.run_preview()
            assert res_missing["ok"] is False
            assert res_missing["error"]
            assert live_channel.sent == []

            # 2. Preview channel resolves to live #confessions -> REFUSED
            bot.channels[PREVIEW_CHANNEL_ID] = live_channel
            res_live = await cog.run_preview()
            assert res_live["ok"] is False
            assert "live #confessions" in res_live["error"].lower()
            assert live_channel.sent == []

            # 3. Channel has PREVIEW_CHANNEL_ID but belongs to wrong guild (MTS guild) -> REFUSED
            wrong_guild_ch = FakeTextChannel(
                PREVIEW_CHANNEL_ID,
                "wrong-guild",
                guild_id=MTS_GUILD_ID,
            )
            bot.channels[PREVIEW_CHANNEL_ID] = wrong_guild_ch
            res_wrong_guild = await cog.run_preview()
            assert res_wrong_guild["ok"] is False
            assert "guild" in res_wrong_guild["error"].lower()
            assert wrong_guild_ch.sent == []

            # 4. Channel has PREVIEW_CHANNEL_ID and PREVIEW_GUILD_ID but is a voice channel -> REFUSED
            voice_ch = FakeTextChannel(
                PREVIEW_CHANNEL_ID,
                "voice",
                guild_id=PREVIEW_GUILD_ID,
                channel_type=discord.ChannelType.voice,
            )
            bot.channels[PREVIEW_CHANNEL_ID] = voice_ch
            res_voice = await cog.run_preview()
            assert res_voice["ok"] is False
            assert "text channel" in res_voice["error"].lower()
            assert voice_ch.sent == []

            # 5. !confessadmin preview reports refusal cleanly
            ctx = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_preview)
            await cog.confessadmin_preview.callback(cog, ctx)
            assert "preview failed" in ctx.reply.await_args.args[0].lower()

        asyncio.run(run())
    finally:
        store.close()


def test_preview_local_request_file_triggers_once_rejects_stale_and_stops_on_unload(tmp_path):
    clock = [1_750_000_000.0]
    store, bot, live_channel, cog, _ = _setup_cog(
        tmp_path,
        now_ref=clock,
        with_preview_channel=True,
        enable_preview_watcher=True,
    )
    preview_channel = bot.channels[PREVIEW_CHANNEL_ID]
    req_path = tmp_path / "confessions_preview_request.json"
    res_path = tmp_path / "confessions_preview_result.json"

    try:
        async def run():
            # 1. No request file -> no-op, no result file written, nothing posted
            assert await cog.process_preview_request() is None
            assert not res_path.exists()
            assert preview_channel.sent == []

            # 2. Fresh request file -> claimed/removed before running, runs ONCE, writes result JSON
            req_path.write_text(
                json.dumps({"action": "preview", "created_at": clock[0] - 15}),
                encoding="utf-8",
            )
            orig_send = preview_channel.send
            file_existed_during_send: list[bool] = []

            async def spy_send(*args, **kwargs):
                file_existed_during_send.append(req_path.exists())
                return await orig_send(*args, **kwargs)

            preview_channel.send = spy_send
            try:
                result = await cog.process_preview_request()
            finally:
                preview_channel.send = orig_send

            assert result is not None and result["ok"] is True
            assert not req_path.exists()
            assert file_existed_during_send == [False, False, False, False]
            assert len(preview_channel.sent) == 4
            assert live_channel.sent == []

            saved = json.loads(res_path.read_text(encoding="utf-8"))
            assert saved["ok"] is True
            assert saved["error"] is None
            assert saved["thread_id"] is not None
            assert set(saved["message_ids"].keys()) == {
                "text_confession",
                "image_confession",
                "reply",
                "active_poll",
                "ended_poll",
            }

            # Subsequent check does NOT re-trigger
            assert await cog.process_preview_request() is None
            assert len(preview_channel.sent) == 4

            # 3. Stale request (> 10 minutes old) -> removed, NOT posted, result says stale
            req_path.write_text(
                json.dumps(
                    {
                        "action": "preview",
                        "created_at": clock[0] - (PREVIEW_REQUEST_MAX_AGE_SECONDS + 5),
                    }
                ),
                encoding="utf-8",
            )
            stale_res = await cog.process_preview_request()
            assert stale_res is not None and stale_res["ok"] is False
            assert "stale" in stale_res["error"].lower()
            assert not req_path.exists()
            assert len(preview_channel.sent) == 4  # nothing new posted!
            saved_stale = json.loads(res_path.read_text(encoding="utf-8"))
            assert saved_stale["ok"] is False
            assert "stale" in saved_stale["error"].lower()

            # 4. Watcher loop starts on cog_load when enabled and stops on cog_unload,
            #    and never runs preview automatically on startup
            await cog.cog_load()
            assert cog.check_preview_request.is_running() is True
            assert len(preview_channel.sent) == 4
            await cog.cog_unload()
            await asyncio.sleep(0)
            assert cog.check_preview_request.is_running() is False

        asyncio.run(run())
    finally:
        store.close()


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

        # FileUpload has explicit min_values=0, max_values=1, required=False
        upload = modal.image_label.component
        assert isinstance(upload, discord.ui.FileUpload)
        assert upload.min_values == 0
        assert upload.max_values == 1
        assert upload.required is False
        assert top_components[1]["component"]["min_values"] == 0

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

    # 7. Unreadable/corrupt bytes fall back to original bytes
    corrupt = b"not-a-valid-image-at-all"
    assert strip_image_metadata(corrupt, ".jpg") == corrupt

    # 8. End-to-end via /confess attachment upload: animated GIF byte-identical & renamed, JPEG stripped
    store, bot, channel, cog, _ = _setup_cog(tmp_path)
    alice = FakeMember(101, name="alice")
    try:
        async def run():
            att_jpg = FakeAttachment(raw_jpg, filename="iphone_secret.jpg", content_type="image/jpeg")
            await cog.confess.callback(cog, _make_interaction(alice, bot=bot), None, att_jpg)
            f_jpg = channel.sent[0]["file"]
            assert f_jpg.filename == "confession_3418.jpg"
            f_jpg.fp.seek(0)
            out_jpg = f_jpg.fp.read()
            assert b"John Doe" not in out_jpg
            with Image.open(BytesIO(out_jpg)) as im:
                assert im.size == (2, 6)
                assert dict(im.getexif()) == {}

            att_gif = FakeAttachment(raw_anim_gif, filename="my_dance.gif", content_type="image/gif")
            await cog.confess.callback(cog, _make_interaction(alice, bot=bot), None, att_gif)
            f_gif = channel.sent[1]["file"]
            assert f_gif.filename == "confession_3419.gif"
            f_gif.fp.seek(0)
            assert f_gif.fp.read() == raw_anim_gif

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

                # Reply via /reply -> posted to thread.send, confirmation ephemeral
                inter_r = _make_interaction(secret_user, bot=bot)
                await cog.reply.callback(cog, inter_r, 3418, "secret reply text")
                thread = channel.sent[0]["message"].thread
                assert thread is not None and len(thread.sent) == 1
                assert all(r.get("ephemeral") is True for r in _all_replies(inter_r))
                assert all("embed" not in r for r in _all_replies(inter_r))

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
