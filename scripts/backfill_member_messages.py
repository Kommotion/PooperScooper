"""Backfill per-member all-time message counts from Discord history. REST only.

This does not open a gateway, so it will not disconnect the live bot.
Message text is never read or retained. Only ``all_time`` ``messages`` rows in
``member_activity`` are populated; weekly columns are never touched.

The default cutoff is ``member_message_meta.live_at`` for the guild in the
target ``--db``. Messages at or after the cutoff are left to the live cog. If
no live-at is stored and ``--before``/``--cutoff`` is omitted, the script exits
with status 2.

Channels are walked one at a time from oldest to newest and the 30-second
message cooldown is applied per ``(user, channel)`` across pages of that
channel (resetting between channels). Because channels are walked
independently, cross-channel bursts within 30 s are counted once per channel
(rare), and after a resume the first message in the resumed range is not
suppressed.

Rerunning the same window is a no-op for counts: each channel stores the
inclusive snowflake spans already applied in ``member_message_span``. Dry-run
ignores checkpoints and writes nothing.

Examples:
  python scripts/backfill_member_messages.py --dry-run
  python scripts/backfill_member_messages.py --channel 123456789 --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import discord

from cogs.utils.stats_schedule import LA, week_start_for
from cogs.utils.stats_store import MEMBER_MESSAGE_COOLDOWN_S, StatsStore
from scripts.backfill_weekly_stats import (
    CHANNEL_SLEEP_S,
    DEFAULT_DB,
    GUILD_ID,
    _Unreadable,
    _as_aware,
    _author_is_bot,
    _backup_db,
    _history,
    _id_in_ranges,
    _request_trace,
    _targets,
    classify_message,
    current_week_start,
    fetch_gaps,
    message_created_at,
    parse_cutoff,
    uncovered_ranges,
)

DEFAULT_START = datetime(2022, 1, 10, 0, 0, tzinfo=LA)


@dataclass
class MemberMessageTally:
    messages_scanned: int = 0
    messages_counted: int = 0
    unique_users: set[int] = field(default_factory=set)
    requests: int = 0
    limited: int = 0
    channels_walked: int = 0


def resolve_member_message_window(
    *,
    since: str | None,
    cutoff: datetime,
) -> tuple[datetime, datetime]:
    """Inclusive Pacific start (Monday 2022-01-10 by default) and exclusive cutoff."""
    end = _as_aware(cutoff).astimezone(LA)
    if since:
        day = date.fromisoformat(since)
        monday = week_start_for(datetime(day.year, day.month, day.day, tzinfo=LA))
        start = datetime(monday.year, monday.month, monday.day, tzinfo=LA)
    else:
        start = DEFAULT_START
    return start, end


def resolve_cutoff(db_path: Path, guild_id: int, raw_cutoff: str | None) -> datetime | None:
    """Resolve the exclusive cutoff from ``--before``/``--cutoff`` or ``member_message_meta``."""
    parsed = parse_cutoff(raw_cutoff)
    if parsed is not None:
        return parsed
    if not db_path.exists():
        return None
    store = StatsStore(db_path, busy_timeout_ms=30000)
    try:
        return store.recorded_member_message_live_at(guild_id)
    finally:
        store.close()


def _tally_member_message(
    payload: dict,
    cutoff: datetime,
    tally: MemberMessageTally,
    counts: dict[int, int],
    last_counted: dict[int, datetime],
) -> bool:
    """Apply one history message to per-member counts with the 30 s cooldown.

    Returns True when the message passed the cooldown and was counted.
    Message content is never read.
    """
    when = message_created_at(payload)
    if classify_message(when, cutoff) == "skip" or _author_is_bot(payload):
        return False
    author = payload.get("author") or {}
    raw_id = author.get("id")
    if raw_id is None:
        return False
    try:
        user_id = int(raw_id)
    except (TypeError, ValueError):
        return False
    tally.messages_scanned += 1
    last = last_counted.get(user_id)
    if last is not None and (when - last) < timedelta(seconds=MEMBER_MESSAGE_COOLDOWN_S):
        return False
    last_counted[user_id] = when
    counts[user_id] = counts.get(user_id, 0) + 1
    tally.messages_counted += 1
    tally.unique_users.add(user_id)
    return True


def _print_tally(
    tally: MemberMessageTally,
    elapsed_s: float,
    *,
    dry_run: bool,
    start: datetime,
    cutoff: datetime,
) -> None:
    label = "dry-run" if dry_run else "applied"
    print(f"mode: {label}")
    print(f"cutoff: {cutoff.isoformat()}")
    print(f"window: {start.isoformat()} -> {cutoff.isoformat()}")
    print(f"messages scanned (human, pre-cutoff): {tally.messages_scanned}")
    print(f"messages counted after cooldown: {tally.messages_counted}")
    print(f"unique users: {len(tally.unique_users)}")
    print(f"request count: {tally.requests}")
    print(f"429 count: {tally.limited}")
    print(f"wall seconds: {elapsed_s:.1f}")
    print(f"channels walked: {tally.channels_walked}")
    if dry_run:
        print("dry-run wrote nothing; checkpoints were not updated")


async def _walk(
    http,
    store: StatsStore | None,
    args,
    tally: MemberMessageTally,
    start: datetime,
    cutoff: datetime,
) -> None:
    if args.channel is not None:
        targets = [(int(args.channel), int(args.channel))]
    else:
        targets, _names, _emoji_names, _guild_name = await _targets(http, args.guild_id)
    for index, (channel_id, _parent_id) in enumerate(targets):
        tally.channels_walked += 1
        spans = [] if store is None else store.member_message_spans(args.guild_id, channel_id)
        gaps = fetch_gaps(spans, start, cutoff)
        last_counted: dict[int, datetime] = {}
        for after, before in gaps:
            finished = False
            try:
                async for kept, exhausted in _history(http, channel_id, after, before):
                    finished = exhausted
                    if not kept:
                        continue
                    id_lo = int(kept[0]["id"])
                    id_hi = int(kept[-1]["id"])
                    if store is None:
                        pieces = [(id_lo, id_hi)]
                    else:
                        pieces = uncovered_ranges(
                            id_lo, id_hi, store.member_message_spans(args.guild_id, channel_id)
                        )
                    counts: dict[int, int] = {}
                    counted_ids: list[int] = []
                    for msg in kept:
                        message_id = int(msg["id"])
                        if not _id_in_ranges(message_id, pieces):
                            continue
                        _tally_member_message(msg, cutoff, tally, counts, last_counted)
                        counted_ids.append(message_id)
                    if store is not None and counted_ids:
                        store.apply_member_message_backfill(
                            args.guild_id,
                            channel_id,
                            (min(counted_ids), max(counted_ids)),
                            counts,
                        )
            except _Unreadable:
                finished = False
            if finished and store is not None:
                gap_low = after + 1
                gap_high = before - 1
                if gap_low <= gap_high:
                    store.apply_member_message_backfill(
                        args.guild_id,
                        channel_id,
                        (gap_low, gap_high),
                        {},
                    )
        if index + 1 < len(targets):
            await asyncio.sleep(CHANNEL_SLEEP_S)


async def _async_main(args) -> int:
    if args.weekly_fill:
        return await _async_weekly_fill(args)
    started = time.monotonic()
    db_path = Path(args.db)
    cutoff = resolve_cutoff(db_path, args.guild_id, args.cutoff)
    if cutoff is None:
        print(
            "No recorded member_message live_at in target DB and no --before/--cutoff provided.",
            file=sys.stderr,
        )
        return 2
    start, cutoff = resolve_member_message_window(since=args.since, cutoff=cutoff)
    tally = MemberMessageTally()
    store: StatsStore | None = None
    if not args.dry_run:
        backup = _backup_db(db_path)
        if backup is not None:
            print(f"backup: {backup}")
        store = StatsStore(db_path, busy_timeout_ms=30000)
    http = None
    try:
        from cogs.utils.config import load_config

        token = load_config().token.get_secret_value()
        trace = await _request_trace(tally)
        http = discord.http.HTTPClient(asyncio.get_running_loop(), http_trace=trace)
        await http.static_login(token)
        token = ""
        print(f"window start: {start.isoformat()}")
        print(f"window end: {cutoff.isoformat()}")
        await _walk(http, store, args, tally, start, cutoff)
    finally:
        if store is not None:
            store.close()
        if http is not None:
            await http.close()
    elapsed = time.monotonic() - started
    _print_tally(tally, elapsed, dry_run=bool(args.dry_run), start=start, cutoff=cutoff)
    return 0


def _read_last_posted_week_start(db_path: Path, guild_id: int) -> date | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'guild_state'"
        ).fetchone()
        if not found:
            return None
        row = conn.execute(
            "SELECT last_posted_week_start FROM guild_state WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    return date.fromisoformat(str(row[0]))


def _read_filled_channels(db_path: Path, guild_id: int, week_start: date, kind: str) -> set[int]:
    if not db_path.exists():
        return set()
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'member_weekly_fill'"
        ).fetchone()
        if not found:
            return set()
        rows = conn.execute(
            "SELECT channel_id FROM member_weekly_fill WHERE guild_id = ? AND week_start = ? AND kind = ?",
            (int(guild_id), week_start.isoformat(), str(kind)),
        ).fetchall()
        return {int(row[0]) for row in rows}
    except sqlite3.Error:
        return set()
    finally:
        conn.close()


async def _async_weekly_fill(args) -> int:
    db_path = Path(args.db)
    cutoff = resolve_cutoff(db_path, args.guild_id, args.cutoff)
    if cutoff is None:
        print(
            "No recorded member_message live_at in target DB and no --before/--cutoff provided.",
            file=sys.stderr,
        )
        return 2
    week_start = current_week_start(cutoff)
    window_start = datetime(week_start.year, week_start.month, week_start.day, tzinfo=LA)
    window_end = _as_aware(cutoff).astimezone(LA)

    last_posted = _read_last_posted_week_start(db_path, args.guild_id)
    if last_posted is not None and last_posted >= week_start:
        print(
            f"live_at ({window_end.isoformat()}) is not in the current open week "
            f"(week {week_start.isoformat()} already closed; last_posted={last_posted.isoformat()}); "
            "nothing to do."
        )
        return 0
    if window_end <= window_start:
        print(f"window: {window_start.isoformat()} -> {window_end.isoformat()}")
        print("empty weekly-fill window; nothing to do.")
        return 0

    store: StatsStore | None = None
    if not args.dry_run:
        backup = _backup_db(db_path)
        if backup is not None:
            print(f"backup: {backup}")
        store = StatsStore(db_path, busy_timeout_ms=30000)

    tally = MemberMessageTally()
    channels_filled = 0
    channels_skipped = 0
    total_added = 0
    unique_users: set[int] = set()
    http = None
    try:
        from cogs.utils.config import load_config

        token = load_config().token.get_secret_value()
        trace = await _request_trace(tally)
        http = discord.http.HTTPClient(asyncio.get_running_loop(), http_trace=trace)
        await http.static_login(token)
        token = ""
        if args.channel is not None:
            targets = [(int(args.channel), int(args.channel))]
        else:
            targets, _names, _emoji_names, _guild_name = await _targets(http, args.guild_id)

        filled_channels = (
            store.member_weekly_filled_channels(args.guild_id, week_start, "messages")
            if store is not None
            else _read_filled_channels(db_path, args.guild_id, week_start, "messages")
        )
        gaps = fetch_gaps([], window_start, window_end)
        for index, (channel_id, _parent_id) in enumerate(targets):
            if channel_id in filled_channels:
                channels_skipped += 1
                continue
            counts: dict[int, int] = {}
            last_counted: dict[int, datetime] = {}
            finished = True
            for after, before in gaps:
                try:
                    async for kept, exhausted in _history(http, channel_id, after, before):
                        if not exhausted and not kept:
                            continue
                        for msg in kept:
                            if classify_message(message_created_at(msg), window_end) != "current":
                                continue
                            _tally_member_message(msg, window_end, tally, counts, last_counted)
                        if exhausted:
                            break
                except _Unreadable:
                    finished = False
                    break
            if finished:
                if store is not None:
                    added = store.apply_member_weekly_fill(
                        args.guild_id, week_start, "messages", channel_id, counts
                    )
                else:
                    added = sum(counts.values())
                channels_filled += 1
                total_added += added
                unique_users.update(uid for uid, cnt in counts.items() if cnt > 0)
            if index + 1 < len(targets):
                await asyncio.sleep(CHANNEL_SLEEP_S)
    finally:
        if store is not None:
            store.close()
        if http is not None:
            await http.close()

    label = "dry-run" if args.dry_run else "applied"
    print(f"mode: {label}")
    print(f"window: {window_start.isoformat()} -> {window_end.isoformat()}")
    print(f"channels filled: {channels_filled}")
    print(f"channels skipped (already filled): {channels_skipped}")
    print(f"users: {len(unique_users)}")
    print(f"total added to weekly: {total_added}")
    if args.dry_run:
        print("dry-run wrote nothing; member_weekly_fill was not updated")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Backfill per-member all-time message counts from Discord history (REST only)."
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--channel", type=int, default=None, help="Restrict walk to a single channel or thread id")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument(
        "--before",
        "--cutoff",
        dest="cutoff",
        default=None,
        help="Aware ISO datetime override for exclusive cutoff (Pacific if naive). Default: recorded member_message live_at.",
    )
    parser.add_argument("--guild-id", type=int, default=GUILD_ID)
    parser.add_argument("--since", default=None, help="Optional Pacific YYYY-MM-DD, snapped back to that Monday")
    parser.add_argument(
        "--weekly-fill",
        action="store_true",
        help="Fill current-week pre-live_at message counts into weekly only (idempotent via member_weekly_fill)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(_async_main(args))
    except discord.LoginFailure:
        print("Discord login failed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
