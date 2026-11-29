"""Per-member reaction credit dedup, live recording, and backfill apply tests. Offline."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from discord.utils import time_snowflake

from cogs.utils.stats_schedule import LA
from cogs.utils.stats_store import StatsStore
from cogs.weekly_stats import GuildStatsConfig, WeeklyStats

WEEK = date(2026, 11, 23)
LIVE_AT = datetime(2026, 11, 28, 13, 19, 12, 42354, tzinfo=LA)
WHEN = datetime(2026, 11, 28, 14, 0, tzinfo=LA)
OLD_MSG_TIME = datetime(2024, 6, 15, 12, 0, tzinfo=LA)
NEW_MSG_TIME = datetime(2026, 11, 28, 13, 25, 0, tzinfo=LA)
ENABLED = 4242
DISABLED = 1111


class _Emoji:
    def __init__(self, name: str, emoji_id: int | None = None) -> None:
        self.name = name
        self.id = emoji_id

    def __str__(self) -> str:
        return self.name


def _member_reactions(store: StatsStore, guild_id: int) -> dict[int, tuple[int, int]]:
    rows = store._conn.execute(
        """
        SELECT user_id, weekly, all_time
        FROM member_activity
        WHERE guild_id = ? AND metric = 'reactions'
        """,
        (guild_id,),
    ).fetchall()
    return {int(r["user_id"]): (int(r["weekly"]), int(r["all_time"])) for r in rows}


def _credits(store: StatsStore, guild_id: int) -> set[tuple[int, str, int, int]]:
    rows = store._conn.execute(
        """
        SELECT message_id, emoji_key, reaction_type, user_id
        FROM member_reaction_credit
        WHERE guild_id = ?
        """,
        (guild_id,),
    ).fetchall()
    return {
        (int(r["message_id"]), str(r["emoji_key"]), int(r["reaction_type"]), int(r["user_id"]))
        for r in rows
    }


@pytest.fixture
def store(tmp_path):
    opened = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        yield opened
    finally:
        opened.close()


def test_live_reaction_after_or_at_live_at_counts_weekly_and_all_time_without_credit(store):
    exact_live = datetime(2026, 11, 28, 13, 19, 12, 42000, tzinfo=LA)
    store.ensure_member_reaction_live_at(1, exact_live)

    sf_at = time_snowflake(exact_live, high=False)
    sf_after = time_snowflake(NEW_MSG_TIME, high=False)

    # Same user reacts twice on a post-live message (e.g. remove + re-add): both count.
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=sf_after, reaction_type=0)
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=sf_after, reaction_type=0)
    # Message created AT live_at also behaves as post-live (no credit).
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=sf_at, reaction_type=0)
    store.flush()

    assert _member_reactions(store, 1) == {10: (3, 3)}
    assert _credits(store, 1) == set()


def test_live_reaction_before_live_at_credits_once_and_separates_emoji_and_type(store):
    store.ensure_member_reaction_live_at(1, LIVE_AT)
    old_sf = time_snowflake(OLD_MSG_TIME, high=False)

    # First add creates credit and counts weekly + all_time.
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.flush()
    assert _member_reactions(store, 1) == {10: (1, 1)}
    assert _credits(store, 1) == {(old_sf, "🔥", 0, 10)}

    # Second add (remove + re-add) counts weekly and aggregates, NOT all_time.
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.flush()
    assert _member_reactions(store, 1) == {10: (2, 1)}
    assert _credits(store, 1) == {(old_sf, "🔥", 0, 10)}

    # Different emoji on same message is a separate credit.
    store.record_reaction(1, 10, "999", name="spark", is_custom=True, when=WHEN, message_id=old_sf, reaction_type=0)
    # Same emoji with burst/super reaction_type=1 is also a separate credit.
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=1)
    store.flush()
    assert _member_reactions(store, 1) == {10: (4, 3)}
    assert _credits(store, 1) == {
        (old_sf, "🔥", 0, 10),
        (old_sf, "999", 0, 10),
        (old_sf, "🔥", 1, 10),
    }

    # Aggregate reaction_counts and heatmap still counted all 4 events.
    stats = store.build_stats(1, WHEN)
    assert stats.reactions_weekly == 4
    assert stats.reactions_all_time == 4
    assert stats.active_members == 1


def test_duplicate_pre_live_credits_inside_one_buffer_count_once_all_time(store):
    store.ensure_member_reaction_live_at(1, LIVE_AT)
    old_sf = time_snowflake(OLD_MSG_TIME, high=False)

    # Three identical adds in one unflushed buffer -> weekly +3, all_time +1.
    for _ in range(3):
        store.record_reaction(1, 10, "👍", name="👍", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.flush()

    assert _member_reactions(store, 1) == {10: (3, 1)}
    assert _credits(store, 1) == {(old_sf, "👍", 0, 10)}

    # Closed week (late Sunday): duplicate adds inside one buffer yield weekly +0, all_time +1 for a new emoji.
    store.close_week(1, WEEK, datetime(2026, 11, 29, 21, 0, tzinfo=LA))
    late_sunday = datetime(2026, 11, 29, 21, 30, tzinfo=LA)
    store.record_reaction(1, 10, "🎉", name="🎉", is_custom=False, when=late_sunday, message_id=old_sf, reaction_type=0)
    store.record_reaction(1, 10, "🎉", name="🎉", is_custom=False, when=late_sunday, message_id=old_sf, reaction_type=0)
    store.flush()

    assert _member_reactions(store, 1) == {10: (0, 2)}
    assert (old_sf, "🎉", 0, 10) in _credits(store, 1)


def test_apply_member_reaction_pair_dedups_with_live_credits_and_is_idempotent(store):
    store.ensure_member_reaction_live_at(1, LIVE_AT)
    old_sf = time_snowflake(OLD_MSG_TIME, high=False)
    old_sf_2 = old_sf + 1

    # User 10 reacts live on old_sf; leave buffered (unflushed) to verify apply flushes first.
    store.record_reaction(1, 10, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)

    # Backfill sees users [10, 20, 20, 30] on old_sf: 10 already credited -> +0, 20 and 30 -> +1 each.
    added = store.apply_member_reaction_pair(1, 555, old_sf, "🔥", 0, [10, 20, 20, 30])
    assert added == 2
    assert _member_reactions(store, 1) == {
        10: (1, 1),
        20: (0, 1),
        30: (0, 1),
    }

    # Second call for the same pair is a no-op (even with a new user id).
    again = store.apply_member_reaction_pair(1, 555, old_sf, "🔥", 0, [10, 20, 30, 40])
    assert again == 0
    assert _member_reactions(store, 1) == {
        10: (1, 1),
        20: (0, 1),
        30: (0, 1),
    }

    # Live reaction by user 20 AFTER backfill credited them adds weekly only, not all_time.
    store.record_reaction(1, 20, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.flush()
    assert _member_reactions(store, 1)[20] == (1, 1)

    # Status='unknown_emoji' / 'missing' with empty users still marks done and returns 0.
    assert store.apply_member_reaction_pair(1, 555, old_sf_2, "dead", 0, [], status="unknown_emoji") == 0
    assert store.apply_member_reaction_pair(1, 555, old_sf_2, "dead", 0, [99], status="ok") == 0
    status_row = store._conn.execute(
        """
        SELECT status FROM member_reaction_done
        WHERE guild_id = 1 AND message_id = ? AND emoji_key = 'dead' AND reaction_type = 0
        """,
        (old_sf_2,),
    ).fetchone()
    assert status_row["status"] == "unknown_emoji"

    # Done keys are scoped by guild and channel.
    assert store.apply_member_reaction_pair(1, 777, old_sf_2, "✨", 1, [50]) == 1
    assert store.apply_member_reaction_pair(2, 555, old_sf, "🔥", 0, [60]) == 1

    assert store.member_reaction_done_keys(1, 555) == {
        (old_sf, "🔥", 0),
        (old_sf_2, "dead", 0),
    }
    assert store.member_reaction_done_keys(1, 777) == {(old_sf_2, "✨", 1)}
    assert store.member_reaction_done_keys(2, 555) == {(old_sf, "🔥", 0)}
    assert store.member_reaction_done_keys(1, 999) == set()


def test_reaction_live_at_seeds_from_member_message_live_at_is_sticky_and_cached(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    msg_live = datetime(2026, 11, 28, 13, 19, 12, 42354, tzinfo=LA)
    later = datetime(2026, 11, 29, 9, 0, tzinfo=LA)
    fallback_when = datetime(2026, 11, 28, 15, 0, tzinfo=LA)

    try:
        # Guild 1 already has member_message_meta -> reaction live_at seeds from it.
        assert store.recorded_member_reaction_live_at(1) is None
        store.ensure_member_message_live_at(1, msg_live)
        seeded = store.ensure_member_reaction_live_at(1, later)
        assert seeded == msg_live
        assert store.recorded_member_reaction_live_at(1) == msg_live
        assert store.ensure_member_reaction_live_at(1, later) == msg_live

        # Guild 2 has no member_message_meta -> seeds from `when` and stays sticky.
        assert store.recorded_member_reaction_live_at(2) is None
        saved = store.ensure_member_reaction_live_at(2, fallback_when)
        assert saved == fallback_when
        assert store.ensure_member_reaction_live_at(2, later) == fallback_when

        # Cached in memory: subsequent reads do not query SQLite.
        traced: list[str] = []
        store._conn.set_trace_callback(traced.append)
        assert store.recorded_member_reaction_live_at(1) == msg_live
        assert store.recorded_member_reaction_live_at(2) == fallback_when
        store._conn.set_trace_callback(None)
        assert traced == []
    finally:
        store.close()


def test_cog_load_ensures_member_reaction_live_at_for_enabled_guilds_only(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    existing_msg_live = datetime(2026, 11, 28, 13, 19, 12, 42354, tzinfo=LA)
    load_time = datetime(2026, 11, 28, 16, 0, tzinfo=LA)
    later = datetime(2026, 11, 29, 10, 0, tzinfo=LA)
    other_enabled = 5353
    guilds = {
        ENABLED: GuildStatsConfig(enabled=True, report_channel_id=99),
        other_enabled: GuildStatsConfig(enabled=True, report_channel_id=99),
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
        store.ensure_member_message_live_at(ENABLED, existing_msg_live)
        asyncio.run(load_once(load_time))
        assert store.recorded_member_reaction_live_at(ENABLED) == existing_msg_live
        assert store.recorded_member_reaction_live_at(other_enabled) == load_time
        assert store.recorded_member_reaction_live_at(DISABLED) is None

        # Reloading later does not overwrite.
        asyncio.run(load_once(later))
        assert store.recorded_member_reaction_live_at(ENABLED) == existing_msg_live
        assert store.recorded_member_reaction_live_at(other_enabled) == load_time
        assert store.recorded_member_reaction_live_at(DISABLED) is None
    finally:
        store.close()


def test_wipe_member_removes_reaction_credits_and_counts_them(store):
    store.ensure_member_reaction_live_at(1, LIVE_AT)
    store.ensure_member_reaction_live_at(2, LIVE_AT)
    old_sf = time_snowflake(OLD_MSG_TIME, high=False)

    # Flush one credit, leave a second buffered, plus another user and another guild.
    store.record_reaction(1, 50, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.flush()
    store.record_reaction(1, 50, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=1)
    store.record_reaction(1, 51, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.record_reaction(2, 50, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)

    # Guild 1 user 50: 1 member_activity + 1 active_members + 2 member_reaction_credit = 4 rows.
    removed = store.wipe_member(1, 50)
    assert removed == 4
    assert store.wipe_member(1, 50) == 0

    assert _credits(store, 1) == {(old_sf, "🔥", 0, 51)}
    assert _credits(store, 2) == {(old_sf, "🔥", 0, 50)}
    assert _member_reactions(store, 1) == {51: (1, 1)}
    assert _member_reactions(store, 2) == {50: (1, 1)}


def test_snapshot_and_card_state_have_no_user_ids_and_close_week_keeps_credits(store):
    uid = 998877665
    store.ensure_member_reaction_live_at(1, LIVE_AT)
    old_sf = time_snowflake(OLD_MSG_TIME, high=False)

    store.record_reaction(1, uid, "🔥", name="🔥", is_custom=False, when=WHEN, message_id=old_sf, reaction_type=0)
    store.apply_member_reaction_pair(1, 555, old_sf, "✨", 0, [uid])

    closed = store.close_week(1, WEEK, datetime(2026, 11, 29, 21, 0, tzinfo=LA))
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
        assert "member_reaction" not in raw
        assert isinstance(json.loads(raw), dict)

    # close_week must not wipe credit/done/meta tables.
    assert _credits(store, 1) == {(old_sf, "🔥", 0, uid), (old_sf, "✨", 0, uid)}
    assert store.member_reaction_done_keys(1, 555) == {(old_sf, "✨", 0)}
    assert store.recorded_member_reaction_live_at(1) == LIVE_AT


def test_cog_on_raw_reaction_add_passes_message_id_and_burst_type(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    store.ensure_member_reaction_live_at(ENABLED, LIVE_AT)
    old_sf = time_snowflake(OLD_MSG_TIME, high=False)
    new_sf = time_snowflake(NEW_MSG_TIME, high=False)

    bot = SimpleNamespace(get_guild=lambda _gid: None, get_user=lambda _uid: None)
    cog = WeeklyStats(bot, store=store, guilds={ENABLED: GuildStatsConfig(enabled=True, report_channel_id=99)})
    cog._now = lambda: WHEN

    async def scenario():
        # Normal unicode reaction on pre-live message (twice -> 1 credit, weekly 2, all_time 1).
        for _ in range(2):
            await cog.on_raw_reaction_add(
                SimpleNamespace(
                    guild_id=ENABLED,
                    user_id=40,
                    member=None,
                    emoji=_Emoji("🔥"),
                    message_id=old_sf,
                    burst=False,
                )
            )
        # Burst (super) custom reaction on pre-live message -> reaction_type=1, emoji_key="777".
        await cog.on_raw_reaction_add(
            SimpleNamespace(
                guild_id=ENABLED,
                user_id=40,
                member=None,
                emoji=_Emoji("spark", emoji_id=777),
                message_id=old_sf,
                burst=True,
            )
        )
        # Post-live reaction -> no credit, counts weekly + all_time.
        await cog.on_raw_reaction_add(
            SimpleNamespace(
                guild_id=ENABLED,
                user_id=40,
                member=None,
                emoji=_Emoji("🔥"),
                message_id=new_sf,
                burst=False,
            )
        )
        # Bot reaction on pre-live message -> skipped completely.
        await cog.on_raw_reaction_add(
            SimpleNamespace(
                guild_id=ENABLED,
                user_id=99,
                member=SimpleNamespace(id=99, bot=True),
                emoji=_Emoji("🔥"),
                message_id=old_sf,
                burst=False,
            )
        )

    try:
        asyncio.run(scenario())
        store.flush()
        assert _member_reactions(store, ENABLED) == {40: (4, 3)}
        assert _credits(store, ENABLED) == {
            (old_sf, "🔥", 0, 40),
            (old_sf, "777", 1, 40),
        }
    finally:
        store.close()
