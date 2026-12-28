"""Unit tests for built-in anonymous confessions, polls, replies, and mod tools."""

from __future__ import annotations

import asyncio
import sqlite3
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView
import pytest

from cogs.confessions import (
    POLL_DURATION_SECONDS,
    THREAD_AUTO_ARCHIVE_MINUTES,
    ConfessionModal,
    Confessions,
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
)
from cogs.utils.confessions_store import (
    DEFAULT_DB_PATH,
    DEFAULT_NEXT_NUMBER,
    MTS_CONFESSIONS_CHANNEL_ID,
    MTS_GUILD_ID,
    ConfessionsStore,
)
from cogs.utils.constants import DATA_DIR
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
        auto_archive_duration: int = 4320,
        archived: bool = False,
    ) -> None:
        self.id = thread_id
        self.name = name
        self.auto_archive_duration = auto_archive_duration
        self.archived = archived
        self.sent: list[dict] = []
        self.messages: dict[int, FakeMessage] = {}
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


class FakeMessage:
    def __init__(
        self,
        message_id: int,
        *,
        channel=None,
        content: str = "",
        embed: discord.Embed | None = None,
        embeds: list[discord.Embed] | None = None,
        view: discord.ui.View | None = None,
        file: discord.File | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> None:
        self.id = message_id
        self.channel = channel
        self.content = content
        if embeds is not None:
            self.embeds = list(embeds)
        elif embed is not None:
            self.embeds = [embed]
        else:
            self.embeds = []
        self.view = view
        self.file = file
        self.allowed_mentions = allowed_mentions
        self.edits: list[dict] = []
        self.deleted = False
        self.thread: FakeThread | None = None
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
        thread = FakeThread(
            thread_id,
            name=name,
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
        bot_channels: dict | None = None,
        history_messages: list[FakeMessage] | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.sent: list[dict] = []
        self.messages: dict[int, FakeMessage] = {}
        self.threads: dict[int, FakeThread] = {}
        self._bot_channels = bot_channels
        self._next_id = 10000
        self.history_messages: list[FakeMessage] = list(history_messages or [])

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

    async def history(self, *, limit: int = 50):
        for msg in self.history_messages[:limit]:
            yield msg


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
    def __init__(self, *, channels: dict[int, object] | None = None) -> None:
        self.channels: dict[int, object] = dict(channels or {})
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

    def get_guild(self, _guild_id: int):
        return None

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


def _setup_cog(tmp_path, *, now_ref: list[float] | None = None):
    db_path = tmp_path / "confessions.sqlite3"
    store = ConfessionsStore(db_path)
    bot = FakeBot()
    channel = FakeTextChannel(MTS_CONFESSIONS_CHANNEL_ID, "confessions", bot_channels=bot.channels)
    bot.channels[channel.id] = channel
    clock = now_ref if now_ref is not None else [1_750_000_000.0]
    cog = Confessions(bot, store=store, now_fn=lambda: clock[0])
    bot.cogs["Confessions"] = cog
    return store, bot, channel, cog, clock


# ----------------------------------------------------------------------
# Registration, store & counter persistence
# ----------------------------------------------------------------------


def test_registration_constants_and_command_shape():
    assert DEFAULT_DB_PATH == DATA_DIR / "confessions.sqlite3"
    assert DEFAULT_NEXT_NUMBER == 3418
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
    }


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
        assert store1.get_confessions_channel_id() == MTS_CONFESSIONS_CHANNEL_ID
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
        assert summary["next_number"] == 3422
        assert summary["active_polls"] == 1
        assert summary["banned_users"] == 1
    finally:
        store2.close()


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

            # cog_load registers dynamic items and Delete context menu
            await cog.cog_load()
            assert set(bot.dynamic_items) == {
                StickyConfessButton,
                StickyPollButton,
                ReplyButton,
                PollVoteButton,
            }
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
            ):
                ctx = _make_ctx(bot, cog, owner=False, command=cmd)
                await cmd.callback(cog, ctx, *args)
                assert ctx.reply.await_count == 0
            assert store.get_next_number() == 3418

            # cog_command_error silently ignores CheckFailure for confessadmin
            err_ctx = _make_ctx(bot, cog, owner=False, command=cog.confessadmin)
            await cog.cog_command_error(err_ctx, commands.NotOwner("not owner"))
            assert err_ctx.reply.await_count == 0

            # Owner: !confessadmin (default status)
            ctx_root = _make_ctx(bot, cog, owner=True, command=cog.confessadmin)
            await cog.confessadmin.callback(cog, ctx_root)
            status_msg = ctx_root.reply.await_args.args[0]
            assert "#3418" in status_msg
            assert str(MTS_CONFESSIONS_CHANNEL_ID) in status_msg
            assert "Active polls" in status_msg
            assert "Banned users" in status_msg
            assert _mentions_none(ctx_root.reply.await_args.kwargs["allowed_mentions"])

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

            # Owner: !confessadmin sync-counter scans recent #confessions history
            channel.history_messages = [
                FakeMessage(1, embed=build_confession_embed(3500, "older")),
                FakeMessage(2, embed=build_reply_embed(3512, "highest reply")),
                FakeMessage(3, embed=build_confession_embed(3505, "middle")),
            ]
            ctx_sync = _make_ctx(bot, cog, owner=True, command=cog.confessadmin_sync_counter)
            await cog.confessadmin_sync_counter.callback(cog, ctx_sync)
            assert store.get_next_number() == 3513
            assert "#3512" in ctx_sync.reply.await_args.args[0]
            assert "#3513" in ctx_sync.reply.await_args.args[0]

        asyncio.run(run())
    finally:
        store.close()
