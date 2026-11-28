"""Per-member activity tracking in StatsStore and WeeklyStats cog. Offline."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import discord
from discord.ext import commands
import pytest

from cogs.utils.stats_commands import is_owner_only_name
from cogs.utils.stats_schedule import LA
from cogs.utils.stats_store import (
    MEMBER_MESSAGE_COOLDOWN_S,
    TOP_N,
    MemberCount,
    StatsStore,
)
from cogs.weekly_stats import GuildStatsConfig, WeeklyStats

WEEK = date(2026, 11, 16)
WHEN = datetime(2026, 11, 18, 15, 5, tzinfo=LA)
ENABLED = 4242
DISABLED = 1111


class _Emoji:
    def __init__(self, name: str, emoji_id: int | None = None) -> None:
        self.name = name
        self.id = emoji_id

    def __str__(self) -> str:
        return self.name


def _mentions_are_off(allowed) -> bool:
    return (
        allowed.everyone is False
        and allowed.users is False
        and allowed.roles is False
        and allowed.replied_user is False
    )


def _member_rows(store: StatsStore, guild_id: int) -> dict[tuple[int, str], tuple[int, int]]:
    rows = store._conn.execute(
        "SELECT user_id, metric, weekly, all_time FROM member_activity WHERE guild_id = ?",
        (guild_id,),
    ).fetchall()
    return {(int(r["user_id"]), str(r["metric"])): (int(r["weekly"]), int(r["all_time"])) for r in rows}


@pytest.fixture
def store(tmp_path):
    opened = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        yield opened
    finally:
        opened.close()


def test_message_cooldown_counts_3_of_5_while_channel_totals_stay_5(store):
    assert MEMBER_MESSAGE_COOLDOWN_S == 30
    base = WHEN
    offsets = (0, 10, 31, 45, 61)
    for sec in offsets:
        assert store.record_message(1, 10, 500, base + timedelta(seconds=sec)) is True
    # Out-of-order older timestamp must not count and must not reset last_counted.
    assert store.record_message(1, 10, 500, base + timedelta(seconds=5)) is True
    # Another user in the same guild and same user in another guild have independent cooldowns.
    assert store.record_message(1, 10, 501, base + timedelta(seconds=10)) is True
    assert store.record_message(2, 10, 500, base + timedelta(seconds=10)) is True

    stats = store.build_stats(1, base + timedelta(minutes=2))
    assert stats.messages_weekly == 7  # 5 + 1 out-of-order + 1 from user 501
    assert stats.top_channels[0].weekly == 7
    rows = _member_rows(store, 1)
    assert rows[(500, "messages")] == (3, 3)
    assert rows[(501, "messages")] == (1, 1)
    assert _member_rows(store, 2)[(500, "messages")] == (1, 1)


def test_reactions_given_counted_per_user_respecting_weekly_open(store):
    store.record_reaction(1, 10, "wave", name="wave", is_custom=False, when=WHEN)
    store.record_reaction(1, 10, "111", name="spark", is_custom=True, when=WHEN)
    store.record_reaction(1, None, "wave", name="wave", is_custom=False, when=WHEN)
    store.flush()
    assert _member_rows(store, 1) == {(10, "reactions"): (2, 2)}

    # Close the week, then record a late Sunday reaction in the closed week.
    store.close_week(1, WEEK, datetime(2026, 11, 22, 21, 0, tzinfo=LA))
    late_sunday = datetime(2026, 11, 22, 21, 30, tzinfo=LA)
    store.record_reaction(1, 10, "wave", name="wave", is_custom=False, when=late_sunday)
    store.flush()
    assert _member_rows(store, 1)[(10, "reactions")] == (0, 3)

    # Next week opens on Monday: reaction increments both weekly and all_time.
    monday = datetime(2026, 11, 23, 9, 0, tzinfo=LA)
    store.record_reaction(1, 10, "wave", name="wave", is_custom=False, when=monday)
    store.flush()
    assert _member_rows(store, 1)[(10, "reactions")] == (1, 4)


def test_voice_minutes_per_user_uses_open_closed_split_and_does_not_mark_active(store):
    store.close_week(1, WEEK, datetime(2026, 11, 22, 21, 0, tzinfo=LA))
    # Session spans Sun 23:30 (closed week) -> Mon 00:45 (open new week): 30 closed + 45 open.
    start = datetime(2026, 11, 22, 23, 30, tzinfo=LA)
    end = datetime(2026, 11, 23, 0, 45, tzinfo=LA)
    stored = store.record_voice(1, 70, 42, start, end)
    assert stored == 75
    # user_id=None still records channel minutes without crashing or creating a member row.
    assert store.record_voice(1, 70, None, start, end) == 75
    store.flush()

    assert _member_rows(store, 1) == {(42, "voice_minutes"): (45, 75)}
    active_count = store._conn.execute(
        "SELECT COUNT(*) AS n FROM active_members WHERE guild_id = 1"
    ).fetchone()["n"]
    assert active_count == 0


def test_close_week_zeroes_weekly_member_activity_and_keeps_all_time(store):
    store.record_message(1, 10, 100, WHEN)
    store.record_reaction(1, 100, "wave", name="wave", is_custom=False, when=WHEN)
    store.record_voice(1, 70, 100, WHEN, WHEN + timedelta(minutes=25))
    store.record_message(2, 20, 200, WHEN)

    closed = store.close_week(1, WEEK, datetime(2026, 11, 22, 21, 0, tzinfo=LA))
    assert closed is not None
    assert closed.top_active_members == (MemberCount(user_id=100, messages=1, reactions=1, voice_minutes=25),)
    assert closed.top_active_members[0].activity == 2
    assert closed.top_voice_members == (MemberCount(user_id=100, messages=1, reactions=1, voice_minutes=25),)

    assert _member_rows(store, 1) == {
        (100, "messages"): (0, 1),
        (100, "reactions"): (0, 1),
        (100, "voice_minutes"): (0, 25),
    }
    # Other guild is untouched.
    assert _member_rows(store, 2) == {(200, "messages"): (1, 1)}

    # Building stats in the new week shows empty weekly lists, populated all_time lists.
    next_week = store.build_stats(1, datetime(2026, 11, 23, 10, 0, tzinfo=LA))
    assert next_week.top_active_members == ()
    assert next_week.top_voice_members == ()
    assert next_week.top_active_members_all_time == (
        MemberCount(user_id=100, messages=1, reactions=1, voice_minutes=25),
    )
    assert next_week.top_voice_members_all_time == (
        MemberCount(user_id=100, messages=1, reactions=1, voice_minutes=25),
    )


def test_top_lists_ordering_tiebreakers_limit_and_zero_exclusion(store):
    # Populate 12 users with prior-week history and varying current-week activity.
    prior = datetime(2026, 11, 11, 12, 0, tzinfo=LA)
    for idx in range(1, 13):
        uid = 1000 + idx
        # Give each user idx messages in prior week (spaced by 60s).
        for m in range(idx):
            store.record_message(1, 10, uid, prior + timedelta(seconds=60 * m))
        # Give voice minutes inversely proportional to idx.
        store.record_voice(1, 70, uid, prior, prior + timedelta(minutes=idx * 5))
    store.close_week(1, date(2026, 11, 9), datetime(2026, 11, 15, 21, 0, tzinfo=LA))

    # Weekly ties:
    # - user 201: 2 msgs + 1 react (activity=3), voice=10
    # - user 202: 1 msg + 2 reacts (activity=3), voice=30  -> beats 201 on active (higher voice)
    # - user 203: 3 msgs (activity=3), voice=10           -> loses to 201 on active (higher user_id)
    # - user 204: voice=30, activity=0                    -> excluded from active, loses to 202 on voice (lower activity)
    # - user 205: activity=5, voice=0                     -> #1 active, excluded from voice
    store.record_message(1, 10, 201, WHEN)
    store.record_message(1, 10, 201, WHEN + timedelta(seconds=40))
    store.record_reaction(1, 201, "a", name="a", is_custom=False, when=WHEN)
    store.record_voice(1, 70, 201, WHEN, WHEN + timedelta(minutes=10))

    store.record_message(1, 10, 202, WHEN)
    store.record_reaction(1, 202, "a", name="a", is_custom=False, when=WHEN)
    store.record_reaction(1, 202, "b", name="b", is_custom=False, when=WHEN)
    store.record_voice(1, 70, 202, WHEN, WHEN + timedelta(minutes=30))

    for i in range(3):
        store.record_message(1, 10, 203, WHEN + timedelta(seconds=40 * i))
    store.record_voice(1, 70, 203, WHEN, WHEN + timedelta(minutes=10))

    store.record_voice(1, 70, 204, WHEN, WHEN + timedelta(minutes=30))

    for i in range(5):
        store.record_message(1, 10, 205, WHEN + timedelta(seconds=40 * i))

    stats = store.build_stats(1, WHEN + timedelta(minutes=5))
    assert [m.user_id for m in stats.top_active_members] == [205, 202, 201, 203]
    assert all(m.activity > 0 for m in stats.top_active_members)
    assert [m.user_id for m in stats.top_voice_members] == [202, 204, 201, 203]
    assert all(m.voice_minutes > 0 for m in stats.top_voice_members)

    # All-time lists are capped at TOP_N = 10 and ordered descending.
    assert len(stats.top_active_members_all_time) == TOP_N
    assert len(stats.top_voice_members_all_time) == TOP_N
    assert stats.top_active_members_all_time[0].user_id == 1012
    assert stats.top_active_members_all_time[0].messages == 12
    assert stats.top_voice_members_all_time[0].user_id == 1012
    assert stats.top_voice_members_all_time[0].voice_minutes == 60


def test_wipe_member_removes_per_user_rows_resets_cooldown_and_keeps_aggregates(store):
    store.record_message(1, 10, 50, WHEN)
    store.record_reaction(1, 50, "wave", name="wave", is_custom=False, when=WHEN)
    store.record_voice(1, 70, 50, WHEN, WHEN + timedelta(minutes=12))
    store.record_message(1, 10, 51, WHEN)
    store.record_message(2, 20, 50, WHEN)

    # Not yet flushed — wipe_member must flush first and delete both member_activity (3) + active_members (1).
    removed = store.wipe_member(1, 50)
    assert removed == 4
    assert store.wipe_member(1, 50) == 0

    # User 50 gone in guild 1, intact in guild 2; user 51 intact in guild 1.
    assert all(uid != 50 for uid, _metric in _member_rows(store, 1))
    assert (51, "messages") in _member_rows(store, 1)
    assert (50, "messages") in _member_rows(store, 2)

    active_ids = {
        int(r["user_id"])
        for r in store._conn.execute("SELECT user_id FROM active_members WHERE guild_id = 1")
    }
    assert active_ids == {51}

    # Aggregate totals stay untouched.
    stats = store.build_stats(1, WHEN + timedelta(seconds=5))
    assert stats.messages_weekly == 2
    assert stats.reactions_weekly == 1
    assert stats.voice_minutes == 12

    # Cooldown for (1, 50) was forgotten, so a message 5 seconds later counts immediately.
    store.record_message(1, 10, 50, WHEN + timedelta(seconds=5))
    store.flush()
    assert _member_rows(store, 1)[(50, "messages")] == (1, 1)


def test_snapshot_and_card_state_have_no_user_ids_and_closed_rebuild_works(store):
    uid = 777666555
    store.record_message(1, 10, uid, WHEN)
    store.record_reaction(1, uid, "wave", name="wave", is_custom=False, when=WHEN)
    store.record_voice(1, 70, uid, WHEN, WHEN + timedelta(minutes=20))

    closed = store.close_week(1, WEEK, datetime(2026, 11, 22, 21, 0, tzinfo=LA))
    assert closed is not None

    snap_raw = store._conn.execute(
        "SELECT summary_json FROM weekly_snapshots WHERE guild_id = 1"
    ).fetchone()["summary_json"]
    card_raw = store._conn.execute(
        "SELECT payload FROM weekly_card_state WHERE guild_id = 1"
    ).fetchone()["payload"]

    for raw in (snap_raw, card_raw):
        assert str(uid) not in raw
        assert "user_id" not in raw.lower()
        assert "top_active_members" not in raw
        assert "top_voice_members" not in raw
        parsed = json.loads(raw)
        assert isinstance(parsed, dict)

    # Rebuilding the closed week invokes _apply_closed_card and must not crash.
    rebuilt = store.build_stats(1, datetime(2026, 11, 22, 21, 5, tzinfo=LA), week_start=WEEK)
    assert rebuilt.messages_weekly == 1
    assert rebuilt.top_active_members == ()
    assert rebuilt.top_active_members_all_time == (
        MemberCount(user_id=uid, messages=1, reactions=1, voice_minutes=20),
    )
    assert rebuilt.top_voice_members_all_time == (
        MemberCount(user_id=uid, messages=1, reactions=1, voice_minutes=20),
    )


def test_active_members_all_time_distinct_users_and_excluded_from_payloads(store):
    empty = store.build_stats(1, WHEN)
    assert empty.active_members_all_time == 0

    # User 101 has all three metrics (should count once); 102 voice only; 103 reaction only.
    store.record_message(1, 10, 101, WHEN)
    store.record_reaction(1, 101, "wave", name="wave", is_custom=False, when=WHEN)
    store.record_voice(1, 70, 101, WHEN, WHEN + timedelta(minutes=10))
    store.record_voice(1, 70, 102, WHEN, WHEN + timedelta(minutes=5))
    store.record_reaction(1, 103, "wave", name="wave", is_custom=False, when=WHEN)
    store.flush()
    # A zeroed row in member_activity must not be counted.
    store._conn.execute(
        "INSERT INTO member_activity (guild_id, user_id, metric, weekly, all_time) VALUES (1, 104, 'messages', 0, 0)"
    )

    live = store.build_stats(1, WHEN)
    assert live.active_members_all_time == 3

    closed = store.close_week(1, WEEK, datetime(2026, 11, 22, 21, 0, tzinfo=LA))
    assert closed is not None
    assert closed.active_members_all_time == 3

    snap_raw = store._conn.execute(
        "SELECT summary_json FROM weekly_snapshots WHERE guild_id = 1"
    ).fetchone()["summary_json"]
    card_raw = store._conn.execute(
        "SELECT payload FROM weekly_card_state WHERE guild_id = 1"
    ).fetchone()["payload"]
    assert "active_members_all_time" not in snap_raw
    assert "active_members_all_time" not in card_raw

    # Next week adds another unique member; rebuilding the closed week keeps the live all-time count.
    next_when = datetime(2026, 11, 24, 12, 0, tzinfo=LA)
    store.record_message(1, 10, 105, next_when)
    rebuilt = store.build_stats(1, datetime(2026, 11, 22, 21, 5, tzinfo=LA), week_start=WEEK)
    assert rebuilt.active_members_all_time == 4


def test_ensure_member_message_live_at_is_sticky_and_cog_load_records_enabled_only(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    first = datetime(2026, 11, 27, 16, 0, tzinfo=LA)
    later = datetime(2026, 11, 28, 9, 30, tzinfo=LA)
    guilds = {
        ENABLED: GuildStatsConfig(enabled=True, report_channel_id=99),
        DISABLED: GuildStatsConfig(enabled=False, report_channel_id=99),
    }

    async def load_once(now):
        cog = WeeklyStats(SimpleNamespace(), store=store, guilds=guilds)
        cog._now = lambda: now
        try:
            await cog.cog_load()
        finally:
            cog.cog_unload()

    try:
        assert store.recorded_member_message_live_at(ENABLED) is None
        asyncio.run(load_once(first))
        assert store.recorded_member_message_live_at(ENABLED) == first
        assert store.recorded_member_message_live_at(DISABLED) is None
        assert store.recorded_live_at(ENABLED) is None

        asyncio.run(load_once(later))
        assert store.recorded_member_message_live_at(ENABLED) == first
        assert store.recorded_member_message_live_at(DISABLED) is None

        # Direct call is also sticky.
        assert store.ensure_member_message_live_at(ENABLED, later) == first
    finally:
        store.close()


def test_on_raw_reaction_add_resolves_bot_from_guild_or_bot_cache(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    guild = SimpleNamespace(
        id=ENABLED,
        get_member=lambda uid: SimpleNamespace(id=uid, bot=True) if uid == 20 else None,
    )
    bot = SimpleNamespace(
        get_guild=lambda gid: guild if gid == ENABLED else None,
        get_user=lambda uid: SimpleNamespace(id=uid, bot=True) if uid == 30 else None,
    )
    cog = WeeklyStats(bot, store=store, guilds={ENABLED: GuildStatsConfig(enabled=True, report_channel_id=99)})
    cog._now = lambda: WHEN

    async def scenario():
        # Bot via payload.member -> skipped.
        await cog.on_raw_reaction_add(
            SimpleNamespace(guild_id=ENABLED, user_id=10, member=SimpleNamespace(id=10, bot=True), emoji=_Emoji("a"))
        )
        # Bot via guild.get_member when payload.member is None -> skipped.
        await cog.on_raw_reaction_add(
            SimpleNamespace(guild_id=ENABLED, user_id=20, member=None, emoji=_Emoji("b"))
        )
        # Bot via bot.get_user when payload.member is None -> skipped.
        await cog.on_raw_reaction_add(
            SimpleNamespace(guild_id=ENABLED, user_id=30, member=None, emoji=_Emoji("c"))
        )
        # Nothing resolves -> still counted.
        await cog.on_raw_reaction_add(
            SimpleNamespace(guild_id=ENABLED, user_id=40, member=None, emoji=_Emoji("d"))
        )

    try:
        asyncio.run(scenario())
        store.flush()
        assert _member_rows(store, ENABLED) == {(40, "reactions"): (1, 1)}
    finally:
        store.close()


def test_statswipe_is_owner_only_prefix_command_with_safe_replies(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    guild = SimpleNamespace(id=ENABLED, name="Menaces to Sobriety")
    bot = SimpleNamespace(get_guild=lambda gid: guild if gid == ENABLED else None)
    cog = WeeklyStats(bot, store=store, guilds={ENABLED: GuildStatsConfig(enabled=True, report_channel_id=99)})

    try:
        # Prefix command, not slash; owner-only; docstring starts with "Owner-only."
        assert isinstance(cog.statswipe, commands.Command)
        assert not isinstance(cog.statswipe, discord.app_commands.Command)
        assert cog.statswipe.name == "statswipe"
        assert any("is_owner" in getattr(check, "__qualname__", "") for check in cog.statswipe.checks)
        doc = (cog.statswipe.help or WeeklyStats.statswipe.callback.__doc__ or "").strip()
        assert doc.startswith("Owner-only.")
        assert is_owner_only_name("statswipe")

        store.record_message(ENABLED, 10, 888, WHEN)
        store.record_reaction(ENABLED, 888, "wave", name="wave", is_custom=False, when=WHEN)
        store.flush()

        sent: list[tuple[str, dict]] = []

        async def fake_send(content, **kwargs):
            sent.append((content, kwargs))

        user = SimpleNamespace(id=888, display_name="Alex", name="alex")

        async def scenario():
            # DM without guild_id -> asks for guild id.
            dm_ctx = SimpleNamespace(guild=None, send=fake_send)
            await cog.statswipe.callback(cog, dm_ctx, user)

            # Guild context -> wipes rows.
            guild_ctx = SimpleNamespace(guild=guild, send=fake_send)
            await cog.statswipe.callback(cog, guild_ctx, user)

            # Second wipe -> 0 rows found.
            await cog.statswipe.callback(cog, guild_ctx, user)

            # Explicit guild_id from DM works too.
            await cog.statswipe.callback(cog, dm_ctx, user, ENABLED)

        asyncio.run(scenario())

        assert len(sent) == 4
        assert sent[0][0] == "Pass a guild id."
        assert "Wiped activity stats for Alex (`888`) in Menaces to Sobriety: 3 rows removed." == sent[1][0]
        assert "No per-member" in sent[2][0]
        assert "Alex (`888`)" in sent[2][0]
        assert "No per-member" in sent[3][0]
        for content, kwargs in sent:
            assert "<@" not in content
            assert _mentions_are_off(kwargs["allowed_mentions"])
        assert _member_rows(store, ENABLED) == {}
    finally:
        store.close()
