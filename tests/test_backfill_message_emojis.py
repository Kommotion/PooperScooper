"""Message-emoji history backfill store helpers and CLI tests. No Discord and no config."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

from cogs.utils.stats_schedule import LA
from cogs.utils.stats_store import MessageEmojiBackfillPart, StatsStore

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_message_emojis",
    ROOT / "scripts" / "backfill_message_emojis.py",
)
backfill = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = backfill
_SPEC.loader.exec_module(backfill)


def test_apply_message_emoji_backfill_is_idempotent_and_isolated(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        applied = store.apply_message_emoji_backfill(
            1,
            7,
            (100, 110),
            [
                MessageEmojiBackfillPart(
                    into_current_week=True,
                    emojis=(("111", "spark", True, 3), ("222", "wave", True, 2)),
                )
            ],
        )
        assert applied is True
        again = store.apply_message_emoji_backfill(
            1,
            7,
            (100, 110),
            [
                MessageEmojiBackfillPart(
                    into_current_week=True,
                    emojis=(("111", "spark", True, 3),),
                )
            ],
        )
        assert again is False
        rows = {
            row["emoji_key"]: (row["emoji_name"], row["is_custom"], row["weekly"], row["all_time"])
            for row in store._conn.execute(
                "SELECT emoji_key, emoji_name, is_custom, weekly, all_time FROM message_emoji_counts WHERE guild_id = 1"
            )
        }
        assert rows == {
            "111": ("spark", 1, 3, 3),
            "222": ("wave", 1, 2, 2),
        }
        assert store.message_emoji_spans(1, 7) == [(100, 110)]
        assert store._conn.execute("SELECT COUNT(*) AS n FROM reaction_counts").fetchone()["n"] == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM backfill_span").fetchone()["n"] == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM channel_messages").fetchone()["n"] == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM weekly_snapshots").fetchone()["n"] == 0
    finally:
        store.close()


def test_historical_and_current_week_parts_split_weekly_and_all_time(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        assert store.apply_message_emoji_backfill(
            1,
            8,
            (200, 240),
            [
                MessageEmojiBackfillPart(
                    into_current_week=False,
                    emojis=(("111", "old_spark", True, 5), ("333", "hist", True, 4)),
                )
            ],
        )
        assert store.apply_message_emoji_backfill(
            1,
            8,
            (250, 260),
            [
                MessageEmojiBackfillPart(
                    into_current_week=True,
                    emojis=(("111", "spark", True, 2),),
                )
            ],
        )
        rows = {
            row["emoji_key"]: (row["emoji_name"], row["weekly"], row["all_time"])
            for row in store._conn.execute(
                "SELECT emoji_key, emoji_name, weekly, all_time FROM message_emoji_counts WHERE guild_id = 1"
            )
        }
        assert rows["111"] == ("spark", 2, 7)
        assert rows["333"] == ("hist", 0, 4)
        assert store.message_emoji_spans(1, 8) == [(200, 240), (250, 260)]
    finally:
        store.close()


def test_adjacent_and_overlapping_spans_merge_like_backfill_span(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        assert store.apply_message_emoji_backfill(1, 9, (10, 20), []) is True
        # Adjacent (21, 30) is stored as a separate span (matching _add_span).
        assert store.apply_message_emoji_backfill(1, 9, (21, 30), []) is True
        assert store.message_emoji_spans(1, 9) == [(10, 20), (21, 30)]
        # Overlapping (20, 25) merges (10, 20) and (21, 30) through 20..21? No, 20<=20 merges (10,25), 21<=25 merges (10,30).
        assert store.apply_message_emoji_backfill(1, 9, (20, 25), []) is True
        assert store.message_emoji_spans(1, 9) == [(10, 30)]
    finally:
        store.close()


def test_cli_dry_run_without_live_at_or_before_exits_2(tmp_path, capsys):
    db_path = tmp_path / "empty.sqlite3"
    code = backfill.main(["--dry-run", "--db", str(db_path)])
    assert code == 2
    assert not db_path.exists()
    err = capsys.readouterr().err
    assert "live_at" in err


def test_resolve_cutoff_prefers_override_and_reads_live_at(tmp_path):
    db_path = tmp_path / "stats.sqlite3"
    live_at = datetime(2026, 11, 27, 12, 0, tzinfo=LA)
    store = StatsStore(db_path)
    try:
        store.ensure_message_emoji_live_at(1, live_at)
    finally:
        store.close()

    assert backfill.resolve_cutoff(db_path, 1, None) == live_at
    override = backfill.resolve_cutoff(db_path, 1, "2026-11-26T10:00:00-08:00")
    assert override == datetime(2026, 11, 26, 10, 0, tzinfo=LA)
    assert backfill.resolve_cutoff(db_path, 999, None) is None


def test_tally_message_emojis_skips_bots_code_spans_and_cutoff():
    cutoff = datetime(2026, 11, 27, 12, 0, tzinfo=LA)
    before_current = (cutoff - timedelta(minutes=5)).isoformat()
    before_hist = datetime(2026, 11, 10, 12, 0, tzinfo=LA).isoformat()
    after_cutoff = cutoff.isoformat()

    tally = backfill.MessageEmojiTally()
    buckets: dict[bool, dict[str, list]] = {}

    assert backfill._tally_message_emojis(
        {"timestamp": after_cutoff, "author": {"id": "1"}, "content": "<:a:11111111111111111>"},
        cutoff,
        tally,
        buckets,
    ) == "skip"
    assert backfill._tally_message_emojis(
        {"timestamp": before_current, "author": {"id": "2", "bot": True}, "content": "<:a:11111111111111111>"},
        cutoff,
        tally,
        buckets,
    ) == "skip"
    assert backfill._tally_message_emojis(
        {"timestamp": before_current, "author": {"id": "3"}, "webhook_id": "99", "content": "<:a:11111111111111111>"},
        cutoff,
        tally,
        buckets,
    ) == "skip"
    assert backfill._tally_message_emojis(
        {
            "timestamp": before_current,
            "author": {"id": "4"},
            "content": "hi <:wave:11111111111111111> `<:skip:22222222222222222>` <a:wave:11111111111111111>",
        },
        cutoff,
        tally,
        buckets,
    ) == "current"
    assert backfill._tally_message_emojis(
        {
            "timestamp": before_hist,
            "author": {"id": "5"},
            "content": "<:old:33333333333333333>",
        },
        cutoff,
        tally,
        buckets,
    ) == "historical"

    assert tally.messages == 2
    assert tally.emoji_occurrences == 3
    assert tally.unique_emojis == {"11111111111111111", "33333333333333333"}
    parts = backfill._parts_from_buckets(buckets)
    assert parts == [
        MessageEmojiBackfillPart(into_current_week=False, emojis=(("33333333333333333", "old", True, 1),)),
        MessageEmojiBackfillPart(into_current_week=True, emojis=(("11111111111111111", "wave", True, 2),)),
    ]
