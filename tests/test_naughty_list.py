"""Unit tests for the Pooper Claus naughty list feature. No network, tmp_path DBs only."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

from cogs.grok import MENACE_ROLE_IDS
from cogs.naughtylist import (
    AVATAR_REVERT_AT,
    CHRISTMAS_AVATAR_BACKUP_PATH,
    CHRISTMAS_AVATAR_PATH,
    DAILY_QUESTIONS,
    MALFOID_REVERT_AVATAR_PATH,
    MTS_GENERAL_CHANNEL_ID,
    MTS_GUILD_ID,
    NAUGHTY_START_AT,
    QUESTION_END_HOUR,
    QUESTION_EVE_END_HOUR,
    QUESTION_EVE_HOUR,
    QUESTION_FIRST_DAY,
    QUESTION_HOUR,
    QUESTION_LAST_DAY,
    REVEAL_DAY,
    REVEAL_HOUR,
    REVEAL_MONTH,
    SPARE_QUESTIONS,
    TEASER_LINES,
    NaughtyList,
    question_number_for_day,
    rank_reveal,
    render_launch,
    render_question,
    render_reveal,
    render_teaser,
    reveal_moment_for,
    should_post_question,
    should_post_teaser,
)
from cogs.updates import TEST_CHANNEL_ID, Updates
from cogs.utils.constants import DATA_DIR, PROJECT_ROOT
from cogs.utils.naughty_store import (
    ACTIVE_WINDOW_DAYS,
    DAILY_CAPS,
    DEFAULT_DB_PATH,
    WEIGHTS,
    MemberScore,
    NaughtyStore,
    count_naughty_emojis,
    is_late_night,
    is_naughty_reaction_emoji,
)
from cogs.utils.naughty_words import count_profanity
from cogs.utils.stats_schedule import LA
from PooperScooper import _HALLOWEEN_EXTENSIONS, initial_extensions

MENACE_ROLE_LIST = list(MENACE_ROLE_IDS)
FIRST_MENACE_ROLE = SimpleNamespace(id=MENACE_ROLE_LIST[0])
NON_MENACE_ROLE = SimpleNamespace(id=999999999)


class FakeEmoji:
    def __init__(self, name: str, emoji_id: int | None = None) -> None:
        self.name = name
        self.id = emoji_id

    def __str__(self) -> str:
        return self.name


class FakeMessage:
    def __init__(self, message_id: int) -> None:
        self.id = message_id


class FakeTextChannel:
    def __init__(self, channel_id: int, name: str = "general") -> None:
        self.id = channel_id
        self.name = name
        self.sent: list[tuple[str | None, dict]] = []
        self._next_id = 5000
        self.fail: Exception | None = None

    async def send(self, content=None, **kwargs):
        if self.fail is not None:
            raise self.fail
        self._next_id += 1
        self.sent.append((content, kwargs))
        return FakeMessage(self._next_id)


class FakeMember:
    def __init__(
        self,
        user_id: int,
        *,
        name: str | None = None,
        roles=None,
        bot: bool = False,
        system: bool = False,
    ) -> None:
        self.id = user_id
        self.name = name or f"user_{user_id}"
        self.display_name = self.name
        self.roles = list(roles if roles is not None else [FIRST_MENACE_ROLE])
        self.bot = bot
        self.system = system
        self.dm_sent: list[tuple[str | None, dict]] = []
        self.dm_fail: Exception | None = None

    async def send(self, content=None, **kwargs):
        if self.dm_fail is not None:
            raise self.dm_fail
        self.dm_sent.append((content, kwargs))
        return FakeMessage(9000 + len(self.dm_sent))


class FakeGuild:
    def __init__(
        self,
        guild_id: int = MTS_GUILD_ID,
        *,
        members=None,
        text_channels=None,
    ) -> None:
        self.id = guild_id
        self.members: dict[int, FakeMember] = {m.id: m for m in (members or [])}
        self.text_channels = list(text_channels or [])
        self._channels = {ch.id: ch for ch in self.text_channels}

    def get_member(self, user_id: int):
        return self.members.get(int(user_id))

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))


class FakeAvatar:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.read = AsyncMock(return_value=payload)


class FakeBotUser:
    def __init__(self, avatar_bytes: bytes | None = b"ORIGINAL_PNG") -> None:
        self.avatar = FakeAvatar(avatar_bytes) if avatar_bytes is not None else None
        self.edit_calls: list[bytes | None] = []
        self.fail: Exception | None = None

    async def edit(self, *, avatar: bytes | None = None) -> None:
        self.edit_calls.append(avatar)
        if self.fail is not None:
            raise self.fail


class FakeBot:
    def __init__(self, *, guild=None, channels=None, cogs=None, user=None) -> None:
        self.guild = guild
        self._guilds = {guild.id: guild} if guild is not None else {}
        self.channels = dict(channels or {})
        self.cogs = dict(cogs or {})
        self.user = user
        self.is_owner = AsyncMock(return_value=False)
        self._before_invoke = None
        self._after_invoke = None

    def get_guild(self, guild_id: int):
        return self._guilds.get(int(guild_id))

    def get_channel(self, channel_id: int):
        return self.channels.get(int(channel_id))

    async def fetch_channel(self, channel_id: int):
        channel = self.channels.get(int(channel_id))
        if channel is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel

    def get_cog(self, name: str):
        return self.cogs.get(name)

    async def can_run(self, ctx, *, call_once=False):
        return True


def _bind_cog_commands(cog) -> None:
    for command in cog.walk_commands():
        command.cog = cog


def _make_message(
    user: FakeMember,
    content: str = "",
    *,
    guild_id: int | None = MTS_GUILD_ID,
    when: datetime | None = None,
    webhook_id: int | None = None,
):
    return SimpleNamespace(
        guild=None if guild_id is None else SimpleNamespace(id=guild_id),
        author=user,
        content=content,
        created_at=when or datetime(2026, 12, 10, 14, 0, tzinfo=LA),
        webhook_id=webhook_id,
    )


def _make_ctx(
    bot: FakeBot,
    cog,
    *,
    owner: bool,
    command,
    author: FakeMember | None = None,
    channel: FakeTextChannel | None = None,
):
    bot.is_owner = AsyncMock(return_value=owner)
    actor = author or FakeMember(42, name="Owner")
    invoked = channel or FakeTextChannel(777, "admin")
    ctx = SimpleNamespace(
        author=actor,
        guild=bot.guild,
        channel=invoked,
        bot=bot,
        cog=cog,
        reply=AsyncMock(),
        send=AsyncMock(),
        prefix="!",
        view=StringView(""),
        command=command,
        invoked_parents=[],
        invoked_with=command.name,
    )
    ctx.message = SimpleNamespace(
        id=1,
        author=actor,
        guild=ctx.guild,
        channel=invoked,
        attachments=[],
    )
    return ctx


def _mentions_none(allowed: discord.AllowedMentions) -> bool:
    return (
        allowed.everyone is False
        and allowed.roles is False
        and allowed.users is False
        and allowed.replied_user is False
    )


def test_registration_and_paths():
    assert DEFAULT_DB_PATH == DATA_DIR / "naughty_list.sqlite3"
    assert NAUGHTY_START_AT == datetime(2026, 12, 5, 10, 0, tzinfo=LA)
    assert CHRISTMAS_AVATAR_PATH == PROJECT_ROOT / "assets" / "avatars" / "santa_shepherd.png"
    assert CHRISTMAS_AVATAR_BACKUP_PATH == DATA_DIR / "christmas_avatar_backup.png"
    assert MALFOID_REVERT_AVATAR_PATH == PROJECT_ROOT / "assets" / "avatars" / "malfoid_shepherd.gif"
    assert AVATAR_REVERT_AT == datetime(2026, 12, 26, 10, 0, tzinfo=LA)
    assert "cogs.naughtylist" in initial_extensions
    assert "cogs.naughtylist" not in _HALLOWEEN_EXTENSIONS
    assert list(NaughtyList.__cog_app_commands__) == []


def test_word_matcher_hits_obfuscation_and_false_positives():
    # Direct hits and common inflections
    assert count_profanity("fuck") == 1
    assert count_profanity("FUCK shit bitch") == 3
    assert count_profanity("fucking fuckin fucked fucker fuckers") == 5
    assert count_profanity("shits shitting shitter bitches bitching asses") == 6
    assert count_profanity("hell damn damned damning crap pissed bastards") == 7
    assert count_profanity("whoring cock dick cunt") == 4
    assert count_profanity("nigger faggot retard spics") == 4
    assert count_profanity("shit! fuck!!! (damn?)") == 3

    # Leetspeak and repeated-letter obfuscation
    assert count_profanity("fuuuck") == 1
    assert count_profanity("fuuuuucking") == 1
    assert count_profanity("sh1t sh!t 5h17") == 3
    assert count_profanity("b1tch a$$ @$$ a55") == 4
    assert count_profanity("c0ck d1ck h3ll d4mn p155 wh0r3") == 6
    assert count_profanity("n1gg3r f4g r374rd") == 3

    # Scunthorpe & false-positive avoidance
    clean_words = (
        "class assume grass cockpit scrap shitake scunthorpe "
        "hello shell assess as niger con spiced cumin pricked "
        "classic assistant assign asset cucumber document predict "
        "https://example.com/fuck <@455> 455 7175"
    )
    assert count_profanity(clean_words) == 0
    assert count_profanity("is smitty gay") == 1
    assert count_profanity("GAYS") == 1
    assert count_profanity("gaze") == 0
    assert count_profanity("gayer") == 0
    assert count_profanity("gaying") == 0
    assert count_profanity("") == 0
    assert count_profanity(None) == 0


def test_daily_caps_per_signal_and_weighted_points(tmp_path):
    store = NaughtyStore(tmp_path / "caps.sqlite3")
    try:
        day1 = date(2026, 12, 10)
        day2 = date(2026, 12, 11)

        assert store.add_signal(MTS_GUILD_ID, 1, day1, "profanity", 8) == DAILY_CAPS["profanity"] == 5
        assert store.add_signal(MTS_GUILD_ID, 1, day1, "profanity", 3) == 0
        assert store.add_signal(MTS_GUILD_ID, 1, day2, "profanity", 2) == 2

        assert store.add_signal(MTS_GUILD_ID, 1, day1, "late_night", 5) == DAILY_CAPS["late_night"] == 3
        assert store.add_signal(MTS_GUILD_ID, 1, day1, "burst", 10) == DAILY_CAPS["burst"] == 3
        assert store.add_signal(MTS_GUILD_ID, 1, day1, "emoji", 9) == DAILY_CAPS["emoji"] == 5

        totals = store.scores(MTS_GUILD_ID)[1]
        assert totals.profanity == 7
        assert totals.late_night == 3
        assert totals.burst == 3
        assert totals.emoji == 5
        expected_pts = (
            7 * WEIGHTS["profanity"]
            + 3 * WEIGHTS["late_night"]
            + 3 * WEIGHTS["burst"]
            + 5 * WEIGHTS["emoji"]
        )
        assert totals.points == expected_pts == 21
    finally:
        store.close()


def test_late_night_window_boundaries_including_dst(tmp_path):
    # Standard time (PST, UTC-8)
    assert is_late_night(datetime(2026, 12, 10, 1, 59, 59, tzinfo=LA)) is False
    assert is_late_night(datetime(2026, 12, 10, 2, 0, 0, tzinfo=LA)) is True
    assert is_late_night(datetime(2026, 12, 10, 4, 59, 59, tzinfo=LA)) is True
    assert is_late_night(datetime(2026, 12, 10, 5, 0, 0, tzinfo=LA)) is False

    # Same boundaries expressed in UTC during PST (UTC-8)
    assert is_late_night(datetime(2026, 12, 10, 9, 59, tzinfo=timezone.utc)) is False
    assert is_late_night(datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)) is True
    assert is_late_night(datetime(2026, 12, 10, 12, 59, tzinfo=timezone.utc)) is True
    assert is_late_night(datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)) is False

    # Daylight Saving Time (PDT, UTC-7)
    assert is_late_night(datetime(2026, 7, 15, 8, 59, tzinfo=timezone.utc)) is False
    assert is_late_night(datetime(2026, 7, 15, 9, 0, tzinfo=timezone.utc)) is True
    assert is_late_night(datetime(2026, 7, 15, 11, 59, tzinfo=timezone.utc)) is True
    assert is_late_night(datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)) is False

    # Through the cog's on_message using UTC created_at
    store = NaughtyStore(tmp_path / "late.sqlite3")
    try:
        store.enable(MTS_GUILD_ID, datetime(2026, 7, 1, 12, 0, tzinfo=LA))
        member = FakeMember(10)
        cog = NaughtyList(FakeBot(), store=store)

        async def run():
            await cog.on_message(_make_message(member, "hi", when=datetime(2026, 7, 15, 8, 59, tzinfo=timezone.utc)))
            await cog.on_message(_make_message(member, "hi", when=datetime(2026, 7, 15, 9, 0, tzinfo=timezone.utc)))
            await cog.on_message(_make_message(member, "hi", when=datetime(2026, 7, 15, 11, 59, tzinfo=timezone.utc)))
            await cog.on_message(_make_message(member, "hi", when=datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)))

        asyncio.run(run())
        assert store.scores(MTS_GUILD_ID)[10].late_night == 2
    finally:
        store.close()


def test_burst_detection_and_window_reset(tmp_path):
    store = NaughtyStore(tmp_path / "burst.sqlite3")
    try:
        base = datetime(2026, 12, 10, 14, 0, 0, tzinfo=LA)
        store.enable(MTS_GUILD_ID, base - timedelta(days=1))
        member = FakeMember(11)
        cog = NaughtyList(FakeBot(), store=store)

        async def run():
            # 5 messages across exactly 15 seconds -> 1 burst, window resets
            for offset in (0, 3, 6, 9, 15):
                await cog.on_message(_make_message(member, "yo", when=base + timedelta(seconds=offset)))
            assert store.scores(MTS_GUILD_ID)[11].burst == 1

            # 4 more rapid messages -> still 1 burst because window reset
            for offset in (16, 17, 18, 19):
                await cog.on_message(_make_message(member, "yo", when=base + timedelta(seconds=offset)))
            assert store.scores(MTS_GUILD_ID)[11].burst == 1

            # 5th message after reset -> 2nd burst
            await cog.on_message(_make_message(member, "yo", when=base + timedelta(seconds=20)))
            assert store.scores(MTS_GUILD_ID)[11].burst == 2

            # 5 messages spread over 20 seconds (> 15s) -> no additional burst
            for offset in (100, 105, 110, 115, 120):
                await cog.on_message(_make_message(member, "yo", when=base + timedelta(seconds=offset)))
            assert store.scores(MTS_GUILD_ID)[11].burst == 2
            assert store.scores(MTS_GUILD_ID)[11].points == 4

        asyncio.run(run())
    finally:
        store.close()


def test_emoji_counting_in_text_and_reactions(tmp_path):
    assert count_naughty_emojis("💀") == 1
    assert count_naughty_emojis("💀💀") == 2
    assert count_naughty_emojis("🖕 🖕🏽 🖕🏿") == 3
    assert count_naughty_emojis("hello 👍🎄") == 0
    assert is_naughty_reaction_emoji(FakeEmoji("💀")) is True
    assert is_naughty_reaction_emoji(FakeEmoji("🖕")) is True
    assert is_naughty_reaction_emoji(FakeEmoji("🖕🏾")) is True
    assert is_naughty_reaction_emoji(FakeEmoji("👍")) is False
    assert is_naughty_reaction_emoji(FakeEmoji("💀", emoji_id=12345)) is False

    store = NaughtyStore(tmp_path / "emoji.sqlite3")
    try:
        now = datetime(2026, 12, 10, 15, 0, tzinfo=LA)
        store.enable(MTS_GUILD_ID, now - timedelta(days=1))
        member = FakeMember(12)
        guild = FakeGuild(members=[member])
        cog = NaughtyList(FakeBot(guild=guild), store=store, now_fn=lambda: now)

        async def run():
            await cog.on_message(_make_message(member, "💀🖕🏽", when=now))
            # Reaction with payload.member
            await cog.on_raw_reaction_add(
                SimpleNamespace(guild_id=MTS_GUILD_ID, user_id=12, member=member, emoji=FakeEmoji("💀"))
            )
            # Reaction falling back to guild.get_member with skin-tone middle finger
            await cog.on_raw_reaction_add(
                SimpleNamespace(guild_id=MTS_GUILD_ID, user_id=12, member=None, emoji=FakeEmoji("🖕🏻"))
            )
            # Non-naughty and custom emoji reactions are ignored
            await cog.on_raw_reaction_add(
                SimpleNamespace(guild_id=MTS_GUILD_ID, user_id=12, member=member, emoji=FakeEmoji("👍"))
            )
            await cog.on_raw_reaction_add(
                SimpleNamespace(guild_id=MTS_GUILD_ID, user_id=12, member=member, emoji=FakeEmoji("💀", emoji_id=55))
            )

        asyncio.run(run())
        assert store.scores(MTS_GUILD_ID)[12].emoji == 4
    finally:
        store.close()


def test_eligibility_and_inactive_reveal_filtering(tmp_path):
    store = NaughtyStore(tmp_path / "elig.sqlite3")
    try:
        now = datetime(2026, 12, 10, 15, 0, tzinfo=LA)
        bot_user = FakeMember(1, bot=True)
        sys_user = FakeMember(2, system=True)
        no_role_user = FakeMember(3, roles=[NON_MENACE_ROLE])
        menace_users = [FakeMember(100 + i, roles=[SimpleNamespace(id=rid)]) for i, rid in enumerate(MENACE_ROLE_LIST)]
        stale_user = FakeMember(200)
        left_user = FakeMember(201)

        guild = FakeGuild(members=[bot_user, sys_user, no_role_user, *menace_users, stale_user])
        cog = NaughtyList(FakeBot(guild=guild), store=store, now_fn=lambda: now)

        async def run():
            # Not enabled -> zero rows written anywhere
            await cog.on_message(_make_message(menace_users[0], "fuck 💀", when=now))
            await cog.on_raw_reaction_add(
                SimpleNamespace(guild_id=MTS_GUILD_ID, user_id=menace_users[0].id, member=menace_users[0], emoji=FakeEmoji("💀"))
            )
            assert store.scores(MTS_GUILD_ID) == {}

            # Enable and verify filters
            store.enable(MTS_GUILD_ID, now - timedelta(days=5))

            await cog.on_message(_make_message(bot_user, "fuck", when=now))
            await cog.on_message(_make_message(sys_user, "fuck", when=now))
            await cog.on_message(_make_message(no_role_user, "fuck", when=now))
            await cog.on_message(_make_message(menace_users[0], "fuck", when=now, webhook_id=999))
            await cog.on_message(_make_message(menace_users[0], "fuck", when=now, guild_id=12345))
            await cog.on_message(_make_message(menace_users[0], "fuck", when=now, guild_id=None))

            # All 4 Menace role ids qualify
            for user in menace_users:
                await cog.on_message(_make_message(user, "fuck", when=now))

            # Stale member active 15 days before Dec 24 (Dec 9)
            await cog.on_message(_make_message(stale_user, "fuck shit bitch", when=datetime(2026, 12, 9, 12, 0, tzinfo=LA)))
            # Member who later left the guild
            await cog.on_message(_make_message(left_user, "fuck shit bitch", when=now))

            # Messages on/after reveal moment are ignored
            await cog.on_message(_make_message(menace_users[0], "fuck", when=datetime(2026, 12, 24, 17, 0, tzinfo=LA)))

        asyncio.run(run())

        all_scores = store.scores(MTS_GUILD_ID)
        assert set(all_scores.keys()) == {u.id for u in menace_users} | {stale_user.id, left_user.id}
        assert all_scores[menace_users[0].id].profanity == 1

        ranked, nicest, _names = cog._standings_for_day(date(2026, 12, 24))
        ranked_ids = {entry.user_id for entry in ranked}
        assert stale_user.id not in ranked_ids
        assert left_user.id not in ranked_ids
        assert ranked_ids <= {u.id for u in menace_users}
        assert nicest is not None and nicest.user_id in {u.id for u in menace_users}
    finally:
        store.close()


def test_no_text_storage_in_sqlite_schema_or_contents(tmp_path):
    db_path = tmp_path / "privacy.sqlite3"
    store = NaughtyStore(db_path)
    try:
        now = datetime(2026, 12, 10, 3, 15, tzinfo=LA)
        store.enable(MTS_GUILD_ID, now - timedelta(days=1))
        member = FakeMember(55)
        cog = NaughtyList(FakeBot(), store=store, now_fn=lambda: now)

        markers = (
            "UNIQUE_SECRET_PHRASE_ALPHA",
            "DISTINCTIVE_PAYLOAD_BETA",
            "PRIVATE_CHAT_GAMMA",
            "fuck",
            "shit",
            "bitch",
        )

        async def run():
            await cog.on_message(_make_message(member, "UNIQUE_SECRET_PHRASE_ALPHA fuck 💀", when=now))
            await cog.on_message(_make_message(member, "DISTINCTIVE_PAYLOAD_BETA shit bitch 🖕", when=now))
            await cog.on_message(_make_message(member, "PRIVATE_CHAT_GAMMA hello world", when=now))

        asyncio.run(run())
    finally:
        store.close()

    forbidden_col_fragments = ("content", "text", "body", "word", "prompt", "raw", "snippet")
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        assert tables
        for table in tables:
            cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            for col in cols:
                lowered = col.lower()
                for bad in forbidden_col_fragments:
                    assert bad not in lowered, f"Forbidden column name {col!r} in {table}"
                assert lowered != "message", f"Forbidden column name {col!r} in {table}"
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                for cell in row:
                    if cell is None:
                        continue
                    cell_str = str(cell)
                    for marker in markers:
                        assert marker.lower() not in cell_str.lower()
    finally:
        conn.close()

    raw_bytes = db_path.read_bytes()
    for marker in markers:
        assert marker.encode("utf-8") not in raw_bytes


def test_no_opt_out_table_or_commands(tmp_path):
    db_path = tmp_path / "no_opt_out.sqlite3"
    store = NaughtyStore(db_path)
    try:
        conn = sqlite3.connect(db_path)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
        finally:
            conn.close()
        assert "naughty_excluded" not in tables
        for attr in ("exclude", "include", "is_excluded"):
            assert not hasattr(store, attr)

        cog = NaughtyList(FakeBot(), store=store)
        assert cog.naughty.get_command("exclude") is None
        assert cog.naughty.get_command("include") is None
        cmd_names = {cmd.name for cmd in cog.walk_commands()}
        assert "exclude" not in cmd_names
        assert "include" not in cmd_names
    finally:
        store.close()


def test_reveal_idempotence_and_failed_send_retry(tmp_path):
    db_path = tmp_path / "reveal.sqlite3"
    store1 = NaughtyStore(db_path)
    store2 = None
    try:
        launch_time = datetime(2026, 12, 5, 12, 0, tzinfo=LA)
        store1.enable(MTS_GUILD_ID, launch_time)
        members = [FakeMember(1), FakeMember(2), FakeMember(3), FakeMember(4)]
        for idx, m in enumerate(members):
            store1.touch_active(MTS_GUILD_ID, m.id, date(2026, 12, 23))
            if idx < 3:
                store1.add_signal(MTS_GUILD_ID, m.id, date(2026, 12, 23), "profanity", 5 - idx)

        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(members=members, text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog1 = NaughtyList(bot, store=store1)

        reveal_at = reveal_moment_for(launch_time)
        assert reveal_at == datetime(2026, REVEAL_MONTH, REVEAL_DAY, REVEAL_HOUR, 0, tzinfo=LA)

        async def run():
            # Before reveal time -> nothing posted
            assert await cog1.run_scheduler_tick(reveal_at - timedelta(minutes=1)) is None
            assert general.sent == []

            # Failed send releases claim so a later tick retries
            general.fail = RuntimeError("discord outage")
            assert await cog1.run_scheduler_tick(reveal_at) is None
            assert store1.revealed_at(MTS_GUILD_ID) is None
            assert general.sent == []

            # Retry succeeds and posts once
            general.fail = None
            assert await cog1.run_scheduler_tick(reveal_at + timedelta(minutes=1)) == "reveal"
            assert len(general.sent) == 1
            content, kwargs = general.sent[0]
            assert "<@1>" in content
            assert kwargs["allowed_mentions"].users is True
            assert kwargs["allowed_mentions"].roles is False
            assert kwargs["allowed_mentions"].everyone is False

            # Second tick on same cog does not repost
            assert await cog1.run_scheduler_tick(reveal_at + timedelta(minutes=2)) is None
            assert len(general.sent) == 1

            # release_reveal is a no-op once reveal_message_id is set
            assert store1.release_reveal(MTS_GUILD_ID) is False
            assert store1.revealed_at(MTS_GUILD_ID) is not None

            # Fresh cog instance on the same DB does not repost
            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(bot, store=store2)
            assert await cog2.run_scheduler_tick(reveal_at + timedelta(minutes=5)) is None
            assert len(general.sent) == 1

        asyncio.run(run())
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_reveal_does_not_post_on_or_after_dec_26(tmp_path):
    store = NaughtyStore(tmp_path / "cutoff.sqlite3")
    try:
        store.enable(MTS_GUILD_ID, datetime(2026, 12, 5, 12, 0, tzinfo=LA))
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        cog = NaughtyList(FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}), store=store)

        async def run():
            assert await cog.run_scheduler_tick(datetime(2026, 12, 26, 0, 0, tzinfo=LA)) is None
            assert general.sent == []

        asyncio.run(run())
    finally:
        store.close()


def test_teaser_idempotence_and_weekday_hour_gating(tmp_path):
    db_path = tmp_path / "teaser.sqlite3"
    store1 = NaughtyStore(db_path)
    store2 = None
    try:
        # Monday Dec 7, 2026
        launch = datetime(2026, 12, 7, 12, 0, tzinfo=LA)
        store1.enable(MTS_GUILD_ID, launch)
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog1 = NaughtyList(bot, store=store1)

        # Pure helper checks
        assert should_post_teaser(datetime(2026, 12, 7, 19, 0, tzinfo=LA), launch) is False   # launch day (Mon)
        assert should_post_teaser(datetime(2026, 12, 8, 19, 0, tzinfo=LA), datetime(2026, 12, 8, 12, 0, tzinfo=LA)) is False  # launch day (Tue)
        assert should_post_teaser(datetime(2026, 12, 8, 18, 59, tzinfo=LA), launch) is False  # Tue too early
        assert should_post_teaser(datetime(2026, 12, 8, 23, 0, tzinfo=LA), launch) is False   # Tue too late
        assert should_post_teaser(datetime(2026, 12, 8, 19, 0, tzinfo=LA), launch) is True    # Tue 19:00
        assert should_post_teaser(datetime(2026, 12, 9, 19, 0, tzinfo=LA), launch) is False   # Wed does not post
        assert should_post_teaser(datetime(2026, 12, 11, 19, 0, tzinfo=LA), launch) is False  # Fri does not post
        assert should_post_teaser(datetime(2026, 12, 12, 22, 59, tzinfo=LA), launch) is True  # Sat 22:59
        assert should_post_teaser(datetime(2026, 12, 14, 19, 0, tzinfo=LA), launch) is False  # Mon does not post
        assert should_post_teaser(datetime(2026, 12, 15, 19, 30, tzinfo=LA), launch) is True  # Tue 19:30
        assert should_post_teaser(datetime(2026, 12, 24, 19, 0, tzinfo=LA), launch) is False  # reveal day

        async def run():
            # Early/late hours outside 19:00-22:59 -> none post
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 7, 18, 59, tzinfo=LA)) is None
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 7, 23, 0, tzinfo=LA)) is None
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 8, 18, 59, tzinfo=LA)) is None
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 8, 23, 0, tzinfo=LA)) is None
            assert general.sent == []

            # Mon Dec 7 19:00 -> posts question 1 once
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 7, 19, 0, tzinfo=LA)) == "question"
            assert len(general.sent) == 1

            # Tue Dec 8 19:00 -> posts question 2 once
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 8, 19, 0, tzinfo=LA)) == "question"
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 8, 19, 5, tzinfo=LA)) is None
            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(bot, store=store2)
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 8, 20, 0, tzinfo=LA)) is None
            assert len(general.sent) == 2

            # Sat Dec 12 22:59 -> posts question 6
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 12, 22, 59, tzinfo=LA)) == "question"
            # Tue Dec 15 19:30 -> posts question 9
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 15, 19, 30, tzinfo=LA)) == "question"
            assert len(general.sent) == 4

        asyncio.run(run())

        lines = [item[0] for item in general.sent]
        assert lines == [
            render_question(1),
            render_question(2),
            render_question(6),
            render_question(9),
        ]
        assert len(TEASER_LINES) == 11
        assert len(set(TEASER_LINES)) == 11
        assert "🎅 Pooper Claus knows exactly what you did last Tuesday." in TEASER_LINES
        assert "📜 The list is getting longer. Pooper Claus is getting crankier." in TEASER_LINES
        assert all(len(t) <= 110 for t in TEASER_LINES)
        assert render_teaser(date(2026, 12, 8), launch) == TEASER_LINES[0]
        # With launch Dec 5 2026, all 5 season teaser days get unique lines starting at TEASER_LINES[0]
        dec5_launch = date(2026, 12, 5)
        season_teasers = [
            render_teaser(date(2026, 12, d), dec5_launch)
            for d in (8, 12, 15, 19, 22)
        ]
        assert season_teasers[0] == TEASER_LINES[0]
        assert len(set(season_teasers)) == len(season_teasers)
        # Consecutive Tue/Sat dates after launch and before Dec 24 never repeat
        tue_sat_days = [
            date(2026, 12, d)
            for d in range(launch.day + 1, 24)
            if date(2026, 12, d).weekday() in {1, 5}
        ]
        for d1, d2 in zip(tue_sat_days, tue_sat_days[1:]):
            assert render_teaser(d1, launch) != render_teaser(d2, launch)
        rendered_season = [render_teaser(d, launch) for d in tue_sat_days]
        assert len(set(rendered_season)) == len(rendered_season)
        for content, kwargs in general.sent:
            assert _mentions_none(kwargs["allowed_mentions"])
            assert "embed" not in kwargs
            assert "<@" not in content
            assert content not in TEASER_LINES
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_ranking_nicest_tie_breaks_and_rendering():
    reveal_day = date(2026, 12, 24)
    day_str = "2026-12-23"

    # Points tie-break: fewer active days wins, then lower user_id
    scores = {
        4004: MemberScore(user_id=4004, profanity=17, points=17, active_days=5, last_active_day=day_str),
        2002: MemberScore(user_id=2002, late_night=17, points=17, active_days=3, last_active_day=day_str),
        3003: MemberScore(user_id=3003, burst=8, profanity=1, points=17, active_days=3, last_active_day=day_str),
        # Nicest candidates (not in top 3): lowest points, then MORE active days, then lower user_id
        5005: MemberScore(user_id=5005, points=0, active_days=4, last_active_day=day_str),
        6006: MemberScore(user_id=6006, points=0, active_days=9, last_active_day=day_str),
        5505: MemberScore(user_id=5505, points=0, active_days=9, last_active_day=day_str),
        # Stale member (> ACTIVE_WINDOW_DAYS) excluded
        9999: MemberScore(
            user_id=9999,
            profanity=50,
            points=50,
            active_days=1,
            last_active_day=(reveal_day - timedelta(days=ACTIVE_WINDOW_DAYS + 1)).isoformat(),
        ),
    }

    ranked, nicest = rank_reveal(scores, reveal_day=reveal_day)
    assert [entry.user_id for entry in ranked] == [2002, 3003, 4004]
    assert nicest is not None and nicest.user_id == 5505

    # Fewer than 4 eligible members -> no nicest awarded
    small = {k: scores[k] for k in (4004, 2002, 5005)}
    ranked_small, nicest_small = rank_reveal(small, reveal_day=reveal_day)
    assert [entry.user_id for entry in ranked_small] == [2002, 4004]
    assert nicest_small is None

    # Rendering checks
    launch_content, launch_embed = render_launch()
    assert launch_content == "🎅🎄 **Pooper Claus is coming to town.**"
    assert launch_embed.title == "🎅 Pooper Claus Is Watching"
    assert launch_embed.footer.text == "He sees you when you're sleeping. He knows when you're awake."
    assert "Christmas Eve" in launch_embed.description
    assert "the server" in launch_embed.description
    assert "#general" not in launch_embed.description
    assert "the best who stands out" in launch_embed.description
    assert "Kommotion" in launch_embed.description
    assert "Nick" not in launch_embed.description
    assert "privacy note" not in launch_embed.description.lower()
    assert "only counts are kept" not in launch_embed.description.lower()
    assert "potty mouths" not in launch_embed.description.lower()
    assert "Elf Math" not in launch_embed.description

    reveal_content, reveal_embed = render_reveal(ranked, nicest, {})
    assert "<@2002>" in reveal_content and "<@5505>" in reveal_content
    assert "Pooper Claus's Favorite Menace" in reveal_embed.fields[0].name
    assert "🎁 Wins a Discord profile decoration, hand-delivered by Kommotion." in reveal_embed.fields[0].value
    assert "3 AM gremlin" in reveal_embed.fields[0].value
    assert "lump of coal" in reveal_embed.fields[-1].value.lower()
    # Exact counts/points must not appear in public reveal
    for field in reveal_embed.fields:
        assert "17" not in field.value

    # Graceful rendering with 0 naughty members
    empty_content, empty_embed = render_reveal([], None, {})
    assert empty_content
    assert empty_embed.description

    # render_reveal with mention=False uses bold display names (fallback to id) and no <@ anywhere
    no_mention_content, no_mention_embed = render_reveal(
        ranked,
        nicest,
        {2002: "NightOwl", 3003: "SpamGoblin", 5505: "HaloAngel"},
        mention=False,
    )
    assert "<@" not in no_mention_content
    assert "<@" not in (no_mention_embed.title or "")
    assert "<@" not in (no_mention_embed.description or "")
    assert "<@" not in (no_mention_embed.footer.text or "")
    for field in no_mention_embed.fields:
        assert "<@" not in field.name
        assert "<@" not in field.value
    assert "**NightOwl**" in no_mention_embed.fields[0].value
    assert "**SpamGoblin**" in no_mention_embed.fields[1].value
    assert "**4004**" in no_mention_embed.fields[2].value
    assert "**HaloAngel**" in no_mention_embed.fields[-1].value


def test_launch_idempotence_failure_rollback_and_general_fallback(tmp_path):
    store = NaughtyStore(tmp_path / "launch.sqlite3")
    try:
        now = datetime(2026, 12, 5, 14, 0, tzinfo=LA)
        fallback_general = FakeTextChannel(88888, "general")
        guild = FakeGuild(text_channels=[FakeTextChannel(111, "memes"), fallback_general])
        # Deliberately omit MTS_GENERAL_CHANNEL_ID from bot.channels to exercise #general fallback
        bot = FakeBot(guild=guild, channels={})
        cog = NaughtyList(bot, store=store, now_fn=lambda: now)
        _bind_cog_commands(cog)

        async def run():
            # Send failure resets launch state so a retry works
            fallback_general.fail = RuntimeError("no perms")
            ctx_fail = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(ctx_fail)
            failed_state = store.state(MTS_GUILD_ID)
            assert store.enabled_at(MTS_GUILD_ID) is None
            assert failed_state is None or failed_state.launch_message_id is None
            assert "Couldn't post" in ctx_fail.reply.await_args.args[0]

            # Successful launch posts once and records launch_message_id
            fallback_general.fail = None
            ctx_ok = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(ctx_ok)
            assert store.enabled_at(MTS_GUILD_ID) is not None
            assert len(fallback_general.sent) == 1
            assert _mentions_none(fallback_general.sent[0][1]["allowed_mentions"])
            assert store.state(MTS_GUILD_ID).launch_message_id == 5001
            assert "5001" in ctx_ok.reply.await_args.args[0]

            # Second launch is idempotent: posts nothing
            ctx_dup = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(ctx_dup)
            assert len(fallback_general.sent) == 1
            assert "already launched" in ctx_dup.reply.await_args.args[0].lower()

        asyncio.run(run())
    finally:
        store.close()


def test_announce_naughtylist_and_naughty_commands_owner_only(tmp_path, caplog):
    store = NaughtyStore(tmp_path / "owner.sqlite3")
    try:
        now = datetime(2026, 12, 10, 14, 0, tzinfo=LA)
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        test_ch = FakeTextChannel(TEST_CHANNEL_ID, "bot-test")
        target_member = FakeMember(77, name="Troublemaker")
        guild = FakeGuild(members=[target_member], text_channels=[general])
        bot = FakeBot(
            guild=guild,
            channels={MTS_GENERAL_CHANNEL_ID: general, TEST_CHANNEL_ID: test_ch},
        )
        naughty_cog = NaughtyList(bot, store=store, now_fn=lambda: now)
        updates_cog = Updates(bot, settings_path=tmp_path / "updates_settings.json")
        bot.cogs["NaughtyList"] = naughty_cog
        bot.cogs["Updates"] = updates_cog
        _bind_cog_commands(naughty_cog)
        _bind_cog_commands(updates_cog)

        announce_naughty = updates_cog.announce.get_command("naughtylist")
        assert announce_naughty is not None
        assert announce_naughty.hidden is True
        assert announce_naughty.qualified_name == "announce naughtylist"

        naughty_cmds = [
            naughty_cog.naughty,
            naughty_cog.naughty.get_command("status"),
            naughty_cog.naughty.get_command("preview"),
            naughty_cog.naughty.get_command("pause"),
            naughty_cog.naughty.get_command("resume"),
            naughty_cog.naughty.get_command("avatar"),
        ]
        assert all(cmd is not None and cmd.hidden is True for cmd in naughty_cmds)

        async def run():
            # Non-owner is blocked on !announce naughtylist and stays quiet
            stranger = _make_ctx(bot, updates_cog, owner=False, command=announce_naughty)
            with pytest.raises(commands.NotOwner):
                await announce_naughty.can_run(stranger)
            await announce_naughty.callback(updates_cog, stranger)
            with caplog.at_level(logging.ERROR, logger="cogs.updates"):
                await updates_cog.cog_command_error(stranger, commands.NotOwner("nope"))
            stranger.reply.assert_not_awaited()
            assert general.sent == []
            assert "Updates command failed" not in caplog.text

            # Non-owner is blocked on all !naughty commands
            for cmd in naughty_cmds:
                ctx = _make_ctx(bot, naughty_cog, owner=False, command=cmd)
                with pytest.raises(commands.NotOwner):
                    await cmd.can_run(ctx)
                with caplog.at_level(logging.ERROR, logger="cogs.naughtylist"):
                    await naughty_cog.cog_command_error(ctx, commands.NotOwner("nope"))
                ctx.reply.assert_not_awaited()
                ctx.send.assert_not_awaited()
            assert "NaughtyList command failed" not in caplog.text

            # Owner launches via !announce naughtylist
            owner_launch = _make_ctx(bot, updates_cog, owner=True, command=announce_naughty)
            await announce_naughty.callback(updates_cog, owner_launch)
            assert len(general.sent) == 1
            assert store.enabled_at(MTS_GUILD_ID) is not None

            # Reveal preview with no live scores falls back to built-in sample data without mentions
            preview_cmd = naughty_cog.naughty.get_command("preview")
            sample_ctx = _make_ctx(bot, naughty_cog, owner=True, command=preview_cmd)
            await preview_cmd.callback(naughty_cog, sample_ctx, kind="reveal")
            sample_content, sample_kwargs = test_ch.sent[-1]
            assert "<@" not in sample_content
            assert "**Sample Menace One**" in sample_kwargs["embed"].fields[0].value
            for field in sample_kwargs["embed"].fields:
                assert "<@" not in field.value

            # Record some score then test !naughty status (DM only, never guild channel)
            await naughty_cog.on_message(_make_message(target_member, "fuck 💀", when=now))
            owner_user = FakeMember(999, name="Nick")
            status_cmd = naughty_cog.naughty.get_command("status")
            status_ctx = _make_ctx(bot, naughty_cog, owner=True, command=status_cmd, author=owner_user)
            await status_cmd.callback(naughty_cog, status_ctx)
            assert len(owner_user.dm_sent) == 1
            assert "Troublemaker" in owner_user.dm_sent[0][0]
            assert "enabled_at" in owner_user.dm_sent[0][0]
            status_ctx.reply.assert_not_awaited()
            status_ctx.send.assert_not_awaited()
            assert status_ctx.channel.sent == []

            # !naughty preview launch|teaser|reveal posts to TEST_CHANNEL_ID with allowed_mentions none
            for mode in ("launch", "teaser", "reveal"):
                pctx = _make_ctx(bot, naughty_cog, owner=True, command=preview_cmd)
                await preview_cmd.callback(naughty_cog, pctx, kind=mode)
            assert len(test_ch.sent) == 4
            for _content, kwargs in test_ch.sent:
                assert _mentions_none(kwargs["allowed_mentions"])
            # Real-standings reveal preview uses mention=False (no <@ pings)
            real_preview_content, real_preview_kwargs = test_ch.sent[-1]
            assert "<@" not in real_preview_content
            assert "**Troublemaker**" in real_preview_kwargs["embed"].fields[0].value
            for field in real_preview_kwargs["embed"].fields:
                assert "<@" not in field.value

            # !naughty pause keeps counts; !naughty resume restores scoring
            pause_cmd = naughty_cog.naughty.get_command("pause")
            resume_cmd = naughty_cog.naughty.get_command("resume")

            pause_ctx = _make_ctx(bot, naughty_cog, owner=True, command=pause_cmd)
            await pause_cmd.callback(naughty_cog, pause_ctx)
            paused_state = store.state(MTS_GUILD_ID)
            assert paused_state is not None
            assert paused_state.enabled_at is not None
            assert paused_state.paused is True
            assert store.scores(MTS_GUILD_ID)[target_member.id].profanity == 1

            resume_ctx = _make_ctx(bot, naughty_cog, owner=True, command=resume_cmd)
            await resume_cmd.callback(naughty_cog, resume_ctx)
            resumed_state = store.state(MTS_GUILD_ID)
            assert resumed_state is not None
            assert resumed_state.enabled_at is not None
            assert resumed_state.paused is False
            assert len(general.sent) == 1

            # !naughty avatar replies with current avatar state without changing state
            avatar_cmd = naughty_cog.naughty.get_command("avatar")
            state_before = store.state(MTS_GUILD_ID)
            avatar_ctx = _make_ctx(bot, naughty_cog, owner=True, command=avatar_cmd)
            await avatar_cmd.callback(naughty_cog, avatar_ctx)
            avatar_ctx.reply.assert_awaited_once()
            avatar_reply = avatar_ctx.reply.await_args.args[0]
            assert "avatar_apply_attempted" in avatar_reply
            assert "avatar_applied" in avatar_reply
            assert "had_global_avatar" in avatar_reply
            assert "avatar_backup" in avatar_reply
            assert "avatar_revert_attempted" in avatar_reply
            assert store.state(MTS_GUILD_ID) == state_before

        asyncio.run(run())
    finally:
        store.close()


def test_pause_resume_and_launch_after_pause(tmp_path):
    store = NaughtyStore(tmp_path / "pause_resume.sqlite3")
    try:
        # Monday Dec 7, 2026
        launch_time = datetime(2026, 12, 7, 12, 0, tzinfo=LA)
        member = FakeMember(301, name="ChaosGremlin")
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(members=[member], text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog = NaughtyList(bot, store=store, now_fn=lambda: launch_time)
        _bind_cog_commands(cog)

        pause_cmd = cog.naughty.get_command("pause")
        resume_cmd = cog.naughty.get_command("resume")

        async def run():
            launch_ctx = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(launch_ctx)
            assert len(general.sent) == 1
            first_enabled_at = store.enabled_at(MTS_GUILD_ID)
            assert first_enabled_at is not None

            # Scoring works while active
            await cog.on_message(_make_message(member, "fuck", when=datetime(2026, 12, 8, 14, 0, tzinfo=LA)))
            assert store.scores(MTS_GUILD_ID)[member.id].profanity == 1

            # Pause keeps counts & enabled_at, blocks scoring, questions, and reveal
            pause_ctx = _make_ctx(bot, cog, owner=True, command=pause_cmd)
            await pause_cmd.callback(cog, pause_ctx)
            state = store.state(MTS_GUILD_ID)
            assert state is not None
            assert state.paused is True
            assert state.enabled_at == first_enabled_at
            assert store.scores(MTS_GUILD_ID)[member.id].profanity == 1

            await cog.on_message(_make_message(member, "shit bitch 💀", when=datetime(2026, 12, 8, 15, 0, tzinfo=LA)))
            await cog.on_raw_reaction_add(
                SimpleNamespace(guild_id=MTS_GUILD_ID, user_id=member.id, member=member, emoji=FakeEmoji("💀"))
            )
            assert store.scores(MTS_GUILD_ID)[member.id].profanity == 1
            assert store.scores(MTS_GUILD_ID)[member.id].emoji == 0

            # Scheduler does not post question or reveal while paused
            assert await cog.run_scheduler_tick(datetime(2026, 12, 8, 19, 0, tzinfo=LA)) is None
            assert await cog.run_scheduler_tick(datetime(2026, 12, 24, 17, 0, tzinfo=LA)) is None
            assert len(general.sent) == 1

            # Launch after pause posts nothing and mentions !naughty resume
            relaunch_ctx = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(relaunch_ctx)
            assert len(general.sent) == 1
            relaunch_msg = relaunch_ctx.reply.await_args.args[0]
            assert "already launched" in relaunch_msg.lower()
            assert "!naughty resume" in relaunch_msg

            # Resume restores scoring and scheduler without posting in #general
            resume_ctx = _make_ctx(bot, cog, owner=True, command=resume_cmd)
            await resume_cmd.callback(cog, resume_ctx)
            assert len(general.sent) == 1
            resumed = store.state(MTS_GUILD_ID)
            assert resumed is not None
            assert resumed.paused is False
            assert resumed.enabled_at == first_enabled_at

            await cog.on_message(_make_message(member, "damn", when=datetime(2026, 12, 8, 16, 0, tzinfo=LA)))
            assert store.scores(MTS_GUILD_ID)[member.id].profanity == 2

            # Tue Dec 8 question now posts because the earlier paused tick did not claim it
            assert await cog.run_scheduler_tick(datetime(2026, 12, 8, 19, 5, tzinfo=LA)) == "question"
            assert len(general.sent) == 2
            assert general.sent[1][0] == render_question(2)

        asyncio.run(run())
    finally:
        store.close()


def test_status_dm_failure_replies_without_scores(tmp_path):
    store = NaughtyStore(tmp_path / "status_dm_fail.sqlite3")
    try:
        now = datetime(2026, 12, 10, 14, 0, tzinfo=LA)
        store.enable(MTS_GUILD_ID, now - timedelta(days=2))
        member = FakeMember(401, name="SecretMenace")
        owner = FakeMember(999, name="Nick")
        owner.dm_fail = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            "Cannot send messages to this user",
        )
        guild = FakeGuild(members=[member, owner])
        bot = FakeBot(guild=guild)
        cog = NaughtyList(bot, store=store, now_fn=lambda: now)
        _bind_cog_commands(cog)

        status_cmd = cog.naughty.get_command("status")

        async def run():
            await cog.on_message(_make_message(member, "fuck shit 💀", when=now))
            assert store.scores(MTS_GUILD_ID)[member.id].points > 0

            ctx = _make_ctx(bot, cog, owner=True, command=status_cmd, author=owner)
            await status_cmd.callback(cog, ctx)
            assert owner.dm_sent == []
            assert ctx.channel.sent == []
            ctx.reply.assert_awaited_once_with("Couldn't DM you the status.", mention_author=False)
            reply_text = ctx.reply.await_args.args[0]
            assert "SecretMenace" not in reply_text
            assert "pts" not in reply_text
            assert "prof=" not in reply_text
            assert "enabled_at" not in reply_text

        asyncio.run(run())
    finally:
        store.close()


def test_teaser_missing_channel_does_not_claim_day(tmp_path):
    store = NaughtyStore(tmp_path / "teaser_missing_ch.sqlite3")
    try:
        # Monday Dec 7, 2026
        launch = datetime(2026, 12, 7, 12, 0, tzinfo=LA)
        store.enable(MTS_GUILD_ID, launch)
        guild = FakeGuild(text_channels=[])
        bot = FakeBot(guild=guild, channels={})
        cog = NaughtyList(bot, store=store)

        async def run():
            # Tue Dec 8 19:00 with missing #general -> skipped, day not claimed
            assert await cog.run_scheduler_tick(datetime(2026, 12, 8, 19, 0, tzinfo=LA)) is None

            # Channel becomes available later in the same question window -> posts once
            general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
            guild.text_channels.append(general)
            guild._channels[general.id] = general
            bot.channels[general.id] = general

            assert await cog.run_scheduler_tick(datetime(2026, 12, 8, 19, 5, tzinfo=LA)) == "question"
            assert len(general.sent) == 1
            assert general.sent[0][0] == render_question(2)

            # Subsequent tick on the same day does not repost
            assert await cog.run_scheduler_tick(datetime(2026, 12, 8, 19, 10, tzinfo=LA)) is None
            assert len(general.sent) == 1

        asyncio.run(run())
    finally:
        store.close()


def test_scheduled_auto_launch_idempotence_and_first_teaser(tmp_path):
    db_path = tmp_path / "auto_launch.sqlite3"
    store1 = NaughtyStore(db_path)
    store2 = None
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog1 = NaughtyList(
            bot,
            store=store1,
            now_fn=lambda: NAUGHTY_START_AT,
            avatar_path=tmp_path / "missing_santa.png",
            avatar_backup_path=tmp_path / "backup.png",
        )
        _bind_cog_commands(cog1)

        async def run():
            # Before 10 AM PT on Dec 5 -> nothing happens
            assert await cog1.run_scheduler_tick(NAUGHTY_START_AT - timedelta(minutes=1)) is None
            assert general.sent == []
            assert store1.enabled_at(MTS_GUILD_ID) is None

            # At 10 AM PT on Dec 5 -> launches once
            assert await cog1.run_scheduler_tick(NAUGHTY_START_AT) == "launch"
            assert len(general.sent) == 1
            assert _mentions_none(general.sent[0][1]["allowed_mentions"])
            state = store1.state(MTS_GUILD_ID)
            assert state is not None
            assert state.enabled_at == NAUGHTY_START_AT
            assert state.launch_message_id == 5001

            # Second tick on same cog posts nothing
            assert await cog1.run_scheduler_tick(NAUGHTY_START_AT + timedelta(minutes=5)) is None
            assert len(general.sent) == 1

            # Fresh cog on same DB posts nothing
            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(
                bot,
                store=store2,
                now_fn=lambda: NAUGHTY_START_AT + timedelta(hours=2),
                avatar_path=tmp_path / "missing_santa.png",
                avatar_backup_path=tmp_path / "backup.png",
            )
            assert await cog2.run_scheduler_tick(NAUGHTY_START_AT + timedelta(hours=2)) is None
            assert len(general.sent) == 1

            # Manual launch after auto launch posts nothing
            ctx_manual = _make_ctx(bot, cog1, owner=True, command=cog1.naughty)
            await cog1.launch(ctx_manual)
            assert len(general.sent) == 1
            assert "already launched" in ctx_manual.reply.await_args.args[0].lower()

            # Daily questions start Dec 7: Sat Dec 5 and Sun Dec 6 are skipped, first question is Mon Dec 7
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 5, 19, 0, tzinfo=LA)) is None
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 6, 19, 0, tzinfo=LA)) is None
            assert len(general.sent) == 1
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 7, 19, 0, tzinfo=LA)) == "question"
            assert len(general.sent) == 2
            assert general.sent[1][0] == render_question(1)
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 8, 19, 0, tzinfo=LA)) == "question"
            assert len(general.sent) == 3
            assert general.sent[2][0] == render_question(2)

        asyncio.run(run())
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_scheduled_auto_launch_skips_after_start_day_and_manual_fallback(tmp_path):
    store = NaughtyStore(tmp_path / "skip_dec6.sqlite3")
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        dec6_morning = datetime(2026, 12, 6, 10, 0, tzinfo=LA)
        cog = NaughtyList(
            bot,
            store=store,
            now_fn=lambda: dec6_morning,
            avatar_path=tmp_path / "missing_santa.png",
            avatar_backup_path=tmp_path / "backup.png",
        )
        _bind_cog_commands(cog)

        async def run():
            # Dec 6 with no launch does not auto-launch
            assert await cog.run_scheduler_tick(datetime(2026, 12, 6, 0, 0, tzinfo=LA)) is None
            assert await cog.run_scheduler_tick(dec6_morning) is None
            assert general.sent == []
            assert store.enabled_at(MTS_GUILD_ID) is None

            # Manual fallback still works on Dec 6, once
            ctx = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(ctx)
            assert len(general.sent) == 1
            assert store.enabled_at(MTS_GUILD_ID) == dec6_morning

            ctx_dup = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(ctx_dup)
            assert len(general.sent) == 1
            assert "already launched" in ctx_dup.reply.await_args.args[0].lower()

        asyncio.run(run())
    finally:
        store.close()


def test_scheduled_auto_launch_failure_retries_next_tick(tmp_path):
    store = NaughtyStore(tmp_path / "auto_retry.sqlite3")
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog = NaughtyList(
            bot,
            store=store,
            avatar_path=tmp_path / "missing_santa.png",
            avatar_backup_path=tmp_path / "backup.png",
        )

        async def run():
            # Failed auto post resets launch state
            general.fail = RuntimeError("discord unavailable")
            assert await cog.run_scheduler_tick(NAUGHTY_START_AT) is None
            assert general.sent == []
            assert store.enabled_at(MTS_GUILD_ID) is None
            failed_state = store.state(MTS_GUILD_ID)
            assert failed_state is None or failed_state.launch_message_id is None

            # Next tick on the same day retries and succeeds once
            general.fail = None
            assert await cog.run_scheduler_tick(NAUGHTY_START_AT + timedelta(minutes=1)) == "launch"
            assert len(general.sent) == 1
            assert store.enabled_at(MTS_GUILD_ID) == NAUGHTY_START_AT + timedelta(minutes=1)
            assert store.state(MTS_GUILD_ID).launch_message_id == 5001

            # Later tick does not repost
            assert await cog.run_scheduler_tick(NAUGHTY_START_AT + timedelta(minutes=2)) is None
            assert len(general.sent) == 1

        asyncio.run(run())
    finally:
        store.close()


def test_avatar_apply_once_revert_at_dec_26_and_restart_idempotence(tmp_path):
    db_path = tmp_path / "avatar_lifecycle.sqlite3"
    santa_path = tmp_path / "santa_shepherd.png"
    backup_path = tmp_path / "christmas_avatar_backup.png"
    malfoid_path = tmp_path / "malfoid_shepherd.gif"
    santa_path.write_bytes(b"SANTA_PNG_BYTES")
    malfoid_path.write_bytes(b"MALFOID_NO_HATS_GIF")

    store1 = NaughtyStore(db_path)
    store2 = None
    store3 = None
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot_user = FakeBotUser(b"ORIGINAL_AVATAR_BYTES")
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}, user=bot_user)
        cog1 = NaughtyList(
            bot,
            store=store1,
            avatar_path=santa_path,
            avatar_backup_path=backup_path,
            revert_avatar_path=malfoid_path,
        )
        _bind_cog_commands(cog1)

        async def run():
            # Auto-launch applies Santa avatar once and snapshots original avatar
            assert await cog1.run_scheduler_tick(NAUGHTY_START_AT) == "launch"
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES"]
            assert backup_path.read_bytes() == b"ORIGINAL_AVATAR_BYTES"
            state = store1.state(MTS_GUILD_ID)
            assert state is not None
            assert state.avatar_apply_attempted is True
            assert state.avatar_applied is True
            assert state.had_global_avatar is True
            assert state.avatar_backup == str(backup_path)
            assert state.avatar_revert_attempted is False

            # Later tick on same cog and fresh cog on same DB do not re-apply
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 10, 12, 0, tzinfo=LA)) is None
            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(
                bot,
                store=store2,
                avatar_path=santa_path,
                avatar_backup_path=backup_path,
                revert_avatar_path=malfoid_path,
            )
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 15, 12, 0, tzinfo=LA)) is None
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES"]

            # Reveal on Dec 24 sets revealed_at without reverting avatar early
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 24, 17, 0, tzinfo=LA)) == "reveal"
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES"]

            # Just before Dec 26 10 AM -> still not reverted
            assert await cog2.run_scheduler_tick(AVATAR_REVERT_AT - timedelta(minutes=1)) is None
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES"]

            # At Dec 26 10 AM (even after reveal) -> switches once to Malfoid (no Christmas hats)
            assert await cog2.run_scheduler_tick(AVATAR_REVERT_AT) == "avatar_revert"
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES", b"MALFOID_NO_HATS_GIF"]
            reverted_state = store2.state(MTS_GUILD_ID)
            assert reverted_state is not None
            assert reverted_state.avatar_revert_attempted is True
            assert reverted_state.avatar_backup == str(backup_path)
            assert backup_path.exists()
            assert backup_path.read_bytes() == b"ORIGINAL_AVATAR_BYTES"

            # Subsequent tick and fresh cog after restart do not revert again
            assert await cog2.run_scheduler_tick(AVATAR_REVERT_AT + timedelta(minutes=5)) is None
            nonlocal store3
            store3 = NaughtyStore(db_path)
            cog3 = NaughtyList(
                bot,
                store=store3,
                avatar_path=santa_path,
                avatar_backup_path=backup_path,
                revert_avatar_path=malfoid_path,
            )
            _bind_cog_commands(cog3)
            assert await cog3.run_scheduler_tick(AVATAR_REVERT_AT + timedelta(days=1)) is None
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES", b"MALFOID_NO_HATS_GIF"]

            # !naughty avatar reports persisted state without making any changes
            avatar_cmd = cog3.naughty.get_command("avatar")
            avatar_ctx = _make_ctx(bot, cog3, owner=True, command=avatar_cmd)
            await avatar_cmd.callback(cog3, avatar_ctx)
            reply = avatar_ctx.reply.await_args.args[0]
            assert "avatar_apply_attempted: `True`" in reply
            assert "avatar_applied: `True`" in reply
            assert "had_global_avatar: `True`" in reply
            assert "avatar_revert_attempted: `True`" in reply
            assert str(backup_path) in reply
            assert bot_user.edit_calls == [b"SANTA_PNG_BYTES", b"MALFOID_NO_HATS_GIF"]

        asyncio.run(run())
    finally:
        store1.close()
        if store2 is not None:
            store2.close()
        if store3 is not None:
            store3.close()


def test_avatar_missing_file_skips_then_applies_later(tmp_path, caplog):
    store = NaughtyStore(tmp_path / "avatar_missing.sqlite3")
    santa_path = tmp_path / "santa_shepherd.png"
    backup_path = tmp_path / "christmas_avatar_backup.png"
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot_user = FakeBotUser(b"ORIGINAL_PNG")
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}, user=bot_user)
        cog = NaughtyList(
            bot,
            store=store,
            avatar_path=santa_path,
            avatar_backup_path=backup_path,
        )

        async def run():
            with caplog.at_level(logging.WARNING, logger="cogs.naughtylist"):
                # Launch while santa file is missing -> logs warning once, does not mark attempted
                assert await cog.run_scheduler_tick(NAUGHTY_START_AT) == "launch"
                assert bot_user.edit_calls == []
                state = store.state(MTS_GUILD_ID)
                assert state is not None
                assert state.avatar_apply_attempted is False
                assert state.avatar_applied is False
                missing_warnings = [r for r in caplog.records if "avatar missing" in r.getMessage().lower()]
                assert len(missing_warnings) == 1

                # Another tick while still missing -> skips without repeating warning
                assert await cog.run_scheduler_tick(NAUGHTY_START_AT + timedelta(minutes=5)) is None
                assert bot_user.edit_calls == []
                missing_warnings = [r for r in caplog.records if "avatar missing" in r.getMessage().lower()]
                assert len(missing_warnings) == 1

            # Drop the santa file in later -> next tick before revert catches up and applies once
            santa_path.write_bytes(b"SANTA_ADDED_LATER")
            assert await cog.run_scheduler_tick(datetime(2026, 12, 6, 12, 0, tzinfo=LA)) == "avatar_apply"
            assert bot_user.edit_calls == [b"SANTA_ADDED_LATER"]
            assert backup_path.read_bytes() == b"ORIGINAL_PNG"
            applied = store.state(MTS_GUILD_ID)
            assert applied is not None
            assert applied.avatar_apply_attempted is True
            assert applied.avatar_applied is True

            # Subsequent tick does not apply again
            assert await cog.run_scheduler_tick(datetime(2026, 12, 6, 12, 5, tzinfo=LA)) is None
            assert bot_user.edit_calls == [b"SANTA_ADDED_LATER"]

        asyncio.run(run())
    finally:
        store.close()


def test_avatar_revert_to_malfoid_when_no_global_avatar_and_catchup(tmp_path):
    store = NaughtyStore(tmp_path / "avatar_none.sqlite3")
    santa_path = tmp_path / "santa_shepherd.png"
    backup_path = tmp_path / "christmas_avatar_backup.png"
    malfoid_path = tmp_path / "malfoid_shepherd.gif"
    santa_path.write_bytes(b"SANTA_PNG")
    malfoid_path.write_bytes(b"MALFOID_NO_HATS_GIF")
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot_user = FakeBotUser(avatar_bytes=None)
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}, user=bot_user)
        launch_time = datetime(2026, 12, 5, 14, 0, tzinfo=LA)
        cog = NaughtyList(
            bot,
            store=store,
            now_fn=lambda: launch_time,
            avatar_path=santa_path,
            avatar_backup_path=backup_path,
            revert_avatar_path=malfoid_path,
        )
        _bind_cog_commands(cog)

        async def run():
            # Manual launch applies Santa avatar and records had_global_avatar=False
            ctx = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.launch(ctx)
            assert bot_user.edit_calls == [b"SANTA_PNG"]
            assert not backup_path.exists()
            state = store.state(MTS_GUILD_ID)
            assert state is not None
            assert state.avatar_apply_attempted is True
            assert state.avatar_applied is True
            assert state.had_global_avatar is False
            assert state.avatar_backup is None

            # Catch-up revert on first tick after Dec 26 10 AM switches to Malfoid GIF
            assert await cog.run_scheduler_tick(datetime(2026, 12, 27, 15, 0, tzinfo=LA)) == "avatar_revert"
            assert bot_user.edit_calls == [b"SANTA_PNG", b"MALFOID_NO_HATS_GIF"]
            reverted_state = store.state(MTS_GUILD_ID)
            assert reverted_state is not None
            assert reverted_state.avatar_revert_attempted is True
            assert reverted_state.avatar_backup is None
            assert not backup_path.exists()

            # Second tick does not call edit again
            assert await cog.run_scheduler_tick(datetime(2026, 12, 27, 15, 5, tzinfo=LA)) is None
            assert bot_user.edit_calls == [b"SANTA_PNG", b"MALFOID_NO_HATS_GIF"]

        asyncio.run(run())
    finally:
        store.close()


def test_avatar_revert_missing_file_skips_then_applies_later(tmp_path, caplog):
    store = NaughtyStore(tmp_path / "avatar_revert_missing.sqlite3")
    santa_path = tmp_path / "santa_shepherd.png"
    backup_path = tmp_path / "christmas_avatar_backup.png"
    malfoid_path = tmp_path / "malfoid_shepherd.gif"
    santa_path.write_bytes(b"SANTA_PNG")
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot_user = FakeBotUser(b"ORIGINAL_AVATAR_BYTES")
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}, user=bot_user)
        cog = NaughtyList(
            bot,
            store=store,
            avatar_path=santa_path,
            avatar_backup_path=backup_path,
            revert_avatar_path=malfoid_path,
        )

        async def run():
            assert await cog.run_scheduler_tick(NAUGHTY_START_AT) == "launch"
            assert bot_user.edit_calls == [b"SANTA_PNG"]
            assert backup_path.read_bytes() == b"ORIGINAL_AVATAR_BYTES"

            with caplog.at_level(logging.WARNING, logger="cogs.naughtylist"):
                # First tick at Dec 26 while Malfoid file is missing -> warning logged once, not claimed
                assert await cog.run_scheduler_tick(AVATAR_REVERT_AT) is None
                assert bot_user.edit_calls == [b"SANTA_PNG"]
                state = store.state(MTS_GUILD_ID)
                assert state is not None
                assert state.avatar_revert_attempted is False
                assert state.avatar_backup == str(backup_path)
                missing_warnings = [
                    r for r in caplog.records if "malfoid revert avatar missing" in r.getMessage().lower()
                ]
                assert len(missing_warnings) == 1

                # Second tick while still missing -> skips without repeating warning
                assert await cog.run_scheduler_tick(AVATAR_REVERT_AT + timedelta(minutes=5)) is None
                assert bot_user.edit_calls == [b"SANTA_PNG"]
                state = store.state(MTS_GUILD_ID)
                assert state is not None
                assert state.avatar_revert_attempted is False
                missing_warnings = [
                    r for r in caplog.records if "malfoid revert avatar missing" in r.getMessage().lower()
                ]
                assert len(missing_warnings) == 1

            # Create the Malfoid file -> next tick switches once and preserves backup
            malfoid_path.write_bytes(b"MALFOID_NO_HATS_GIF")
            assert await cog.run_scheduler_tick(AVATAR_REVERT_AT + timedelta(minutes=10)) == "avatar_revert"
            assert bot_user.edit_calls == [b"SANTA_PNG", b"MALFOID_NO_HATS_GIF"]
            reverted_state = store.state(MTS_GUILD_ID)
            assert reverted_state is not None
            assert reverted_state.avatar_revert_attempted is True
            assert reverted_state.avatar_backup == str(backup_path)
            assert backup_path.exists()
            assert backup_path.read_bytes() == b"ORIGINAL_AVATAR_BYTES"

            # Later ticks do not edit again
            assert await cog.run_scheduler_tick(AVATAR_REVERT_AT + timedelta(minutes=15)) is None
            assert bot_user.edit_calls == [b"SANTA_PNG", b"MALFOID_NO_HATS_GIF"]

        asyncio.run(run())
    finally:
        store.close()


def test_avatar_apply_edit_failure_does_not_retry(tmp_path):
    db_path = tmp_path / "avatar_fail.sqlite3"
    santa_path = tmp_path / "santa_shepherd.png"
    backup_path = tmp_path / "christmas_avatar_backup.png"
    santa_path.write_bytes(b"SANTA_PNG")

    store1 = NaughtyStore(db_path)
    store2 = None
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot_user = FakeBotUser(b"ORIGINAL_PNG")
        bot_user.fail = RuntimeError("rate limited")
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}, user=bot_user)
        cog1 = NaughtyList(
            bot,
            store=store1,
            avatar_path=santa_path,
            avatar_backup_path=backup_path,
        )

        async def run():
            # Launch succeeds; avatar edit fails after marking attempted
            assert await cog1.run_scheduler_tick(NAUGHTY_START_AT) == "launch"
            assert bot_user.edit_calls == [b"SANTA_PNG"]
            state = store1.state(MTS_GUILD_ID)
            assert state is not None
            assert state.avatar_apply_attempted is True
            assert state.avatar_applied is False

            # Even after edit stops failing, later ticks and restarts do not retry
            bot_user.fail = None
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 6, 12, 0, tzinfo=LA)) is None
            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(
                bot,
                store=store2,
                avatar_path=santa_path,
                avatar_backup_path=backup_path,
            )
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 7, 12, 0, tzinfo=LA)) is None
            assert bot_user.edit_calls == [b"SANTA_PNG"]

            # At Dec 26 10 AM, since avatar was never applied, revert does not run
            assert await cog2.run_scheduler_tick(AVATAR_REVERT_AT) is None
            assert bot_user.edit_calls == [b"SANTA_PNG"]
            assert store2.state(MTS_GUILD_ID).avatar_revert_attempted is False

        asyncio.run(run())
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_daily_question_mapping_and_catalog():
    assert QUESTION_FIRST_DAY == date(2026, 12, 7)
    assert QUESTION_LAST_DAY == date(2026, 12, 24)
    assert QUESTION_HOUR == 19
    assert QUESTION_END_HOUR == 23
    assert QUESTION_EVE_HOUR == 10
    assert QUESTION_EVE_END_HOUR == 14

    assert isinstance(DAILY_QUESTIONS, tuple)
    assert len(DAILY_QUESTIONS) == 18
    assert len(set(DAILY_QUESTIONS)) == 18

    assert isinstance(SPARE_QUESTIONS, tuple)
    assert len(SPARE_QUESTIONS) == 3
    assert len(set(SPARE_QUESTIONS)) == 3
    assert set(SPARE_QUESTIONS).isdisjoint(DAILY_QUESTIONS)

    assert question_number_for_day(date(2026, 12, 6)) is None
    assert question_number_for_day(date(2026, 12, 7)) == 1
    assert question_number_for_day(date(2026, 12, 8)) == 2
    assert question_number_for_day(date(2026, 12, 24)) == 18
    assert question_number_for_day(date(2026, 12, 25)) is None

    for offset in range(18):
        assert question_number_for_day(date(2026, 12, 7 + offset)) == offset + 1

    # Datetime (LA and UTC) and ISO string normalisation
    assert question_number_for_day("2026-12-07") == 1
    assert question_number_for_day("2026-12-24") == 18
    assert question_number_for_day("2026-12-06") is None
    assert question_number_for_day(datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)) == 1
    assert question_number_for_day(datetime(2026, 12, 7, 7, 59, tzinfo=timezone.utc)) is None


def test_should_post_question_window():
    # Dec 7..Dec 23 boundaries (19:00-22:59 LA)
    assert should_post_question(datetime(2026, 12, 7, 18, 59, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 7, 19, 0, tzinfo=LA)) is True
    assert should_post_question(datetime(2026, 12, 7, 22, 59, tzinfo=LA)) is True
    assert should_post_question(datetime(2026, 12, 7, 23, 0, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 23, 18, 59, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 23, 19, 0, tzinfo=LA)) is True
    assert should_post_question(datetime(2026, 12, 23, 22, 59, tzinfo=LA)) is True
    assert should_post_question(datetime(2026, 12, 23, 23, 0, tzinfo=LA)) is False

    # Last day (Dec 24) morning boundaries (10:00-13:59 LA, before 17:00 reveal)
    assert should_post_question(datetime(2026, 12, 24, 9, 59, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 24, 10, 0, tzinfo=LA)) is True
    assert should_post_question(datetime(2026, 12, 24, 13, 59, tzinfo=LA)) is True
    assert should_post_question(datetime(2026, 12, 24, 14, 0, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 24, 19, 0, tzinfo=LA)) is False

    # Outside Dec 7..Dec 24
    assert should_post_question(datetime(2026, 12, 6, 10, 0, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 6, 19, 0, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 6, 22, 59, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 25, 10, 0, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 25, 19, 0, tzinfo=LA)) is False
    assert should_post_question(datetime(2026, 12, 25, 22, 59, tzinfo=LA)) is False

    # UTC equivalents during PST (UTC-8)
    assert should_post_question(datetime(2026, 12, 8, 2, 59, tzinfo=timezone.utc)) is False
    assert should_post_question(datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)) is True
    assert should_post_question(datetime(2026, 12, 24, 17, 59, tzinfo=timezone.utc)) is False
    assert should_post_question(datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)) is True
    assert should_post_question(datetime(2026, 12, 24, 21, 59, tzinfo=timezone.utc)) is True
    assert should_post_question(datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)) is False
    assert should_post_question(datetime(2026, 12, 25, 6, 59, tzinfo=timezone.utc)) is False
    assert should_post_question(datetime(2026, 12, 25, 7, 0, tzinfo=timezone.utc)) is False


def test_render_question_exact_text_shape_and_bounds():
    expected_q1 = (
        "\U0001F385 **Pooper Claus is taking tips for his naughty or nice list.**\n"
        "Who in MTS is actually the monkey, and why?\n"
        "*Snitching counts as nice. Probably.*"
    )
    expected_q18 = (
        "\U0001F385 **Pooper Claus is taking tips for his naughty or nice list.**\n"
        "Christmas Eve, last tip: who's been on their best behavior just to stay off this list, "
        "and who have you been waiting all month to snitch on? Name names.\n"
        "*Snitching counts as nice. Probably.*"
    )
    assert render_question(1) == expected_q1
    assert render_question(18) == expected_q18

    for number in range(1, 19):
        rendered = render_question(number)
        assert not rendered.endswith("\n")
        parts = rendered.split("\n")
        assert len(parts) == 3
        assert parts[0] == "\U0001F385 **Pooper Claus is taking tips for his naughty or nice list.**"
        assert parts[1] == DAILY_QUESTIONS[number - 1]
        assert parts[2] == "*Snitching counts as nice. Probably.*"

    for bad in (0, -1, 19, 100, True, False):
        with pytest.raises(ValueError):
            render_question(bad)


def test_daily_question_scheduler_idempotence_mentions_and_no_teasers(tmp_path):
    db_path = tmp_path / "daily_questions.sqlite3"
    store1 = NaughtyStore(db_path)
    store2 = None
    try:
        store1.enable(MTS_GUILD_ID, NAUGHTY_START_AT)
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog1 = NaughtyList(
            bot,
            store=store1,
            avatar_path=tmp_path / "missing_santa.png",
            avatar_backup_path=tmp_path / "backup.png",
        )

        actions: list[str | None] = []

        async def run():
            # Outside window -> nothing posts
            for outside in (
                datetime(2026, 12, 6, 19, 0, tzinfo=LA),
                datetime(2026, 12, 8, 18, 59, tzinfo=LA),
                datetime(2026, 12, 8, 23, 0, tzinfo=LA),
                datetime(2026, 12, 9, 12, 0, tzinfo=LA),
                # Dec 25 is covered by should_post_question tests and the late reveal catch-up
                datetime(2026, 12, 26, 19, 0, tzinfo=LA),
            ):
                act = await cog1.run_scheduler_tick(outside)
                actions.append(act)
                assert act is None
            assert general.sent == []

            # Tue Dec 8 posts question 2 once; repeat tick and fresh cog after restart do not repost
            act_tue = await cog1.run_scheduler_tick(datetime(2026, 12, 8, 19, 0, tzinfo=LA))
            actions.append(act_tue)
            assert act_tue == "question"
            assert len(general.sent) == 1
            assert general.sent[0][0] == render_question(2)

            act_tue_dup = await cog1.run_scheduler_tick(datetime(2026, 12, 8, 20, 0, tzinfo=LA))
            actions.append(act_tue_dup)
            assert act_tue_dup is None

            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(
                bot,
                store=store2,
                avatar_path=tmp_path / "missing_santa.png",
                avatar_backup_path=tmp_path / "backup.png",
            )
            act_tue_restart = await cog2.run_scheduler_tick(datetime(2026, 12, 8, 21, 30, tzinfo=LA))
            actions.append(act_tue_restart)
            assert act_tue_restart is None
            assert len(general.sent) == 1

            # Wed Dec 9 posts question 3 once
            act_wed = await cog2.run_scheduler_tick(datetime(2026, 12, 9, 19, 15, tzinfo=LA))
            actions.append(act_wed)
            assert act_wed == "question"
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 9, 22, 0, tzinfo=LA)) is None
            assert len(general.sent) == 2
            assert general.sent[1][0] == render_question(3)

            # Sat Dec 12 posts question 6 once
            act_sat = await cog2.run_scheduler_tick(datetime(2026, 12, 12, 22, 59, tzinfo=LA))
            actions.append(act_sat)
            assert act_sat == "question"
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 12, 22, 59, tzinfo=LA)) is None
            assert len(general.sent) == 3
            assert general.sent[2][0] == render_question(6)

        asyncio.run(run())

        assert "teaser" not in actions
        for content, kwargs in general.sent:
            assert _mentions_none(kwargs["allowed_mentions"])
            assert "embed" not in kwargs
            assert "embeds" not in kwargs
            assert "view" not in kwargs
            assert content not in TEASER_LINES
            for teaser_line in TEASER_LINES:
                assert teaser_line not in content
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_dec_24_morning_question_then_reveal_and_no_evening_repost(tmp_path):
    db_path = tmp_path / "dec24_question_and_reveal.sqlite3"
    store1 = NaughtyStore(db_path)
    store2 = None
    try:
        store1.enable(MTS_GUILD_ID, datetime(2026, 12, 5, 12, 0, tzinfo=LA))
        members = [FakeMember(1), FakeMember(2), FakeMember(3), FakeMember(4)]
        for idx, member in enumerate(members):
            store1.touch_active(MTS_GUILD_ID, member.id, date(2026, 12, 23))
            if idx < 3:
                store1.add_signal(MTS_GUILD_ID, member.id, date(2026, 12, 23), "profanity", 4 - idx)

        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(members=members, text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog1 = NaughtyList(
            bot,
            store=store1,
            avatar_path=tmp_path / "missing_santa.png",
            avatar_backup_path=tmp_path / "backup.png",
        )

        async def run():
            # 09:59 on Dec 24 -> morning question window has not started
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 24, 9, 59, tzinfo=LA)) is None
            assert len(general.sent) == 0

            # 10:00 on Dec 24 -> posts question 18 once (AllowedMentions none, no embed)
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 24, 10, 0, tzinfo=LA)) == "question"
            assert len(general.sent) == 1
            q_content, q_kwargs = general.sent[0]
            assert q_content == render_question(18)
            assert _mentions_none(q_kwargs["allowed_mentions"])
            assert "embed" not in q_kwargs

            # Later tick in the morning window does not repost
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 24, 13, 59, tzinfo=LA)) is None
            assert len(general.sent) == 1

            # 17:00 on Dec 24 posts the reveal once
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 24, 17, 0, tzinfo=LA)) == "reveal"
            assert len(general.sent) == 2
            assert store1.revealed_at(MTS_GUILD_ID) is not None

            # 19:00 on Dec 24 (and after restart) posts neither a question nor a second reveal
            assert await cog1.run_scheduler_tick(datetime(2026, 12, 24, 19, 0, tzinfo=LA)) is None
            nonlocal store2
            store2 = NaughtyStore(db_path)
            cog2 = NaughtyList(
                bot,
                store=store2,
                avatar_path=tmp_path / "missing_santa.png",
                avatar_backup_path=tmp_path / "backup.png",
            )
            assert await cog2.run_scheduler_tick(datetime(2026, 12, 24, 20, 0, tzinfo=LA)) is None
            assert len(general.sent) == 2

        asyncio.run(run())
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_preview_question_default_explicit_and_invalid(tmp_path):
    store = NaughtyStore(tmp_path / "preview_question.sqlite3")
    try:
        current_now = [datetime(2026, 12, 10, 14, 0, tzinfo=LA)]
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        test_ch = FakeTextChannel(TEST_CHANNEL_ID, "bot-test")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(
            guild=guild,
            channels={MTS_GENERAL_CHANNEL_ID: general, TEST_CHANNEL_ID: test_ch},
        )
        cog = NaughtyList(bot, store=store, now_fn=lambda: current_now[0])
        _bind_cog_commands(cog)

        preview_cmd = cog.naughty.get_command("preview")
        assert preview_cmd is not None

        async def run():
            # !naughty usage includes question [n]
            help_ctx = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.naughty.callback(cog, help_ctx)
            help_ctx.reply.assert_awaited_once_with(
                "Subcommands: `status`, `preview launch|teaser|reveal|question [n]`, `pause`, `resume`, `avatar`, `add <member> <points> <reason>`.",
                mention_author=False,
            )

            # Invalid preview mode mentions question [n] and posts nothing
            bad_mode_ctx = _make_ctx(bot, cog, owner=True, command=preview_cmd)
            await preview_cmd.callback(cog, bad_mode_ctx, kind="unknown")
            assert test_ch.sent == []
            assert "question [n]" in bad_mode_ctx.reply.await_args.args[0]

            # Default on Dec 10 -> question 4
            ctx_today = _make_ctx(bot, cog, owner=True, command=preview_cmd)
            await preview_cmd.callback(cog, ctx_today, kind="question")
            assert len(test_ch.sent) == 1
            content, kwargs = test_ch.sent[-1]
            assert content == render_question(4)
            assert _mentions_none(kwargs["allowed_mentions"])
            assert "embed" not in kwargs
            assert ctx_today.reply.await_args.args[0] == "Posted naughty question preview (5001)."

            # Default outside Dec 7..24 (Dec 5) -> falls back to question 1
            current_now[0] = datetime(2026, 12, 5, 14, 0, tzinfo=LA)
            ctx_fallback = _make_ctx(bot, cog, owner=True, command=preview_cmd)
            await preview_cmd.callback(cog, ctx_fallback, kind="question")
            assert len(test_ch.sent) == 2
            content, kwargs = test_ch.sent[-1]
            assert content == render_question(1)
            assert _mentions_none(kwargs["allowed_mentions"])
            assert "embed" not in kwargs
            assert ctx_fallback.reply.await_args.args[0] == "Posted naughty question preview (5002)."

            # Explicit valid numbers
            for explicit, expected_id in (("1", 5003), ("18", 5004)):
                ctx_exp = _make_ctx(bot, cog, owner=True, command=preview_cmd)
                await preview_cmd.callback(cog, ctx_exp, kind="question", n=explicit)
                content, kwargs = test_ch.sent[-1]
                assert content == render_question(int(explicit))
                assert _mentions_none(kwargs["allowed_mentions"])
                assert "embed" not in kwargs
                assert ctx_exp.reply.await_args.args[0] == f"Posted naughty question preview ({expected_id})."
            assert len(test_ch.sent) == 4

            # Invalid n values post nothing and reply with usage
            for bad_n in ("0", "19", "abc", "-2"):
                ctx_bad = _make_ctx(bot, cog, owner=True, command=preview_cmd)
                await preview_cmd.callback(cog, ctx_bad, kind="question", n=bad_n)
                ctx_bad.reply.assert_awaited_once()
                reply_text = ctx_bad.reply.await_args.args[0]
                assert "preview question" in reply_text.lower()
            assert len(test_ch.sent) == 4
            assert general.sent == []

        asyncio.run(run())
    finally:
        store.close()
