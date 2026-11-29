"""Backfill per-member all-time reactions-given counts from Discord history. REST only.

This does not open a gateway, so it will not disconnect the live bot.
Message text is never read or retained. Only ``all_time`` ``reactions`` rows in
``member_activity`` (plus dedup rows in ``member_reaction_credit`` and
checkpoints in ``member_reaction_done``) are populated; weekly columns are never
touched.

The default cutoff is ``member_reaction_meta.live_at`` for the guild in the
target ``--db``, falling back to ``member_message_meta.live_at``. Messages at
or after the cutoff are left to the live cog. If neither live-at is stored and
``--before``/``--cutoff`` is omitted, the script exits with status 2.

Phase 1 walks target channels/threads oldest to newest and queues every
pre-cutoff ``(message, emoji, reaction_type)`` pair (including reactions on
bot-authored messages) that is not already recorded in ``member_reaction_done``.
Phase 2 calls ``GET /channels/{c}/messages/{m}/reactions/{emoji}`` rotating
across channels under a global rate limiter and a per-channel sliding-window
limiter, skips bot/system reactors, and commits each finished pair atomically.

Rerunning the same window skips pairs already in ``member_reaction_done`` and
makes 0 Get Reactions calls once complete. ``--dry-run`` performs both phases
(including Get Reactions calls) without writing anything and ignores done keys.

``--weekly-fill`` mode makes NO Discord calls: it reads already-backfilled
``member_reaction_credit`` rows joined to ``member_reaction_done`` for
messages created in ``[current stats week start, live_at)`` and adds per-user
counts to ``weekly`` only (idempotent via ``member_weekly_fill``). This assumes
the target DB/copy had no live weekly reaction adds for those same reactions
(live tracking already adds weekly for reactions after ``live_at``).

Examples:
  python scripts/backfill_member_reactions.py --dry-run --limit-pairs 20
  python scripts/backfill_member_reactions.py --channel 123456789 --dry-run
  python scripts/backfill_member_reactions.py --weekly-fill --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import math
import sqlite3
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote as url_quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import discord

from cogs.utils.stats_schedule import LA, week_start_for
from cogs.utils.stats_store import StatsStore, _snowflake_datetime
from scripts.backfill_weekly_stats import (
    CHANNEL_SLEEP_S,
    DEFAULT_DB,
    GUILD_ID,
    PAGE_SLEEP_S,  # noqa: F401 - re-exported / referenced for parity with backfill_weekly_stats
    _Unreadable,
    _as_aware,
    _backup_db,
    _history,
    _request_trace,
    _targets,
    classify_message,
    current_week_start,
    fetch_gaps,
    message_created_at,
    parse_cutoff,
)

DEFAULT_START = datetime(2022, 1, 10, 0, 0, tzinfo=LA)
DEFAULT_RATE = 3.0
DEFAULT_PER_CHANNEL = 4
CHANNEL_WINDOW_S = 5.0
MAX_429_RETRIES = 5
PROGRESS_INTERVAL = 500
MAX_WORKERS = 16


def _clip_emoji_key(value: str) -> str:
    """Match StatsStore's emoji_key normalization so done-key lookups always align."""
    text = str(value).replace("\n", " ").strip()[:100]
    return text or "?"


def emoji_url_path(emoji_param: str) -> str:
    """Single URL-encoded path segment for Discord's ``/reactions/{emoji}`` route."""
    return url_quote(emoji_param, safe="")


@dataclass(frozen=True)
class ReactionPair:
    channel_id: int
    message_id: int
    emoji_key: str
    # Unencoded emoji parameter passed to discord.http.HTTPClient.get_reaction_users
    # (discord.http.Route.__init__ calls urllib.parse.quote(v, safe='') itself;
    # pre-encoding here would double-encode '%' into '%25').
    emoji_param: str
    reaction_type: int


@dataclass
class MemberReactionTally:
    channels_walked: int = 0
    messages_scanned: int = 0
    reacted_messages: int = 0
    pairs_queued_type0: int = 0
    pairs_queued_type1: int = 0
    pairs_skipped_done: int = 0
    pairs_ok: int = 0
    pairs_unknown_emoji: int = 0
    pairs_missing: int = 0
    history_requests: int = 0
    reaction_requests: int = 0
    requests: int = 0
    limited: int = 0
    users_returned: int = 0
    bot_users_skipped: int = 0
    unique_users_credited: set[int] = field(default_factory=set)
    new_credits: int = 0

    @property
    def pairs_queued(self) -> int:
        return self.pairs_queued_type0 + self.pairs_queued_type1

    @property
    def pairs_finished(self) -> int:
        return self.pairs_ok + self.pairs_unknown_emoji + self.pairs_missing

    @property
    def total_requests(self) -> int:
        return max(self.requests, self.history_requests + self.reaction_requests)


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class GlobalRateLimiter:
    """Async rate limiter pacing acquisitions to at most ``rate`` requests/second."""

    def __init__(
        self,
        rate: float = DEFAULT_RATE,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self.rate = float(rate)
        self._interval = 1.0 / self.rate
        self._clock = clock if clock is not None else time.monotonic
        self._sleeper = sleeper if sleeper is not None else _default_sleep
        self._next_allowed: float | None = None
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = self._clock()
            if self._next_allowed is not None and now + 1e-9 < self._next_allowed:
                delay = self._next_allowed - now
                await self._sleeper(delay)
                now = max(self._clock(), self._next_allowed)
            base = now if self._next_allowed is None else max(now, self._next_allowed)
            self._next_allowed = base + self._interval


class ChannelRateLimiter:
    """Per-channel sliding-window limiter: at most ``max_calls`` per ``window_seconds``."""

    def __init__(
        self,
        max_calls: int = DEFAULT_PER_CHANNEL,
        window_seconds: float = CHANNEL_WINDOW_S,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        self.max_calls = int(max_calls)
        self.window_seconds = float(window_seconds)
        self._clock = clock if clock is not None else time.monotonic
        self._sleeper = sleeper if sleeper is not None else _default_sleep
        self._timestamps: dict[int, deque[float]] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def _prune(self, timestamps: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while timestamps and timestamps[0] <= cutoff + 1e-9:
            timestamps.popleft()

    def wait_time(self, channel_id: int) -> float:
        """Seconds until ``channel_id`` has capacity (0.0 if ready now)."""
        timestamps = self._timestamps.get(int(channel_id))
        if not timestamps:
            return 0.0
        now = self._clock()
        self._prune(timestamps, now)
        if len(timestamps) < self.max_calls:
            return 0.0
        return max(0.0, (timestamps[0] + self.window_seconds) - now)

    def remaining(self, channel_id: int) -> int:
        """Immediate slot capacity remaining for ``channel_id``."""
        timestamps = self._timestamps.get(int(channel_id))
        if not timestamps:
            return self.max_calls
        now = self._clock()
        self._prune(timestamps, now)
        return max(0, self.max_calls - len(timestamps))

    def try_acquire(self, channel_id: int) -> bool:
        """Non-blocking acquire: returns True and records timestamp if capacity exists."""
        cid = int(channel_id)
        timestamps = self._timestamps.setdefault(cid, deque())
        now = self._clock()
        self._prune(timestamps, now)
        if len(timestamps) < self.max_calls:
            timestamps.append(now)
            return True
        return False

    async def acquire(self, channel_id: int) -> None:
        cid = int(channel_id)
        lock = self._locks.setdefault(cid, asyncio.Lock())
        timestamps = self._timestamps.setdefault(cid, deque())
        async with lock:
            now = self._clock()
            self._prune(timestamps, now)
            if len(timestamps) >= self.max_calls:
                target = timestamps[0] + self.window_seconds
                wait = target - now
                if wait > 1e-9:
                    await self._sleeper(wait)
                now = max(self._clock(), target)
                self._prune(timestamps, now)
            timestamps.append(now)


async def _acquire_limiters(
    global_limiter: GlobalRateLimiter,
    channel_limiter: ChannelRateLimiter,
    channel_id: int,
) -> None:
    """Acquire both the global limiter and per-channel sliding window without bursting."""
    wait = channel_limiter.wait_time(channel_id)
    if wait > 0:
        await channel_limiter._sleeper(wait)
    await global_limiter.acquire()
    await channel_limiter.acquire(channel_id)


def resolve_member_reaction_window(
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


def _read_meta_live_at(db_path: Path, table: str, guild_id: int) -> datetime | None:
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        found = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if not found:
            return None
        row = conn.execute(
            f"SELECT live_at FROM {table} WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    return _as_aware(datetime.fromisoformat(str(row[0])))


def resolve_cutoff(db_path: Path, guild_id: int, raw_cutoff: str | None) -> datetime | None:
    """Resolve exclusive cutoff: ``--before``/``--cutoff``, else reaction live_at, else message live_at."""
    parsed = parse_cutoff(raw_cutoff)
    if parsed is not None:
        return parsed
    if not db_path.exists():
        return None
    reaction_live = _read_meta_live_at(db_path, "member_reaction_meta", guild_id)
    if reaction_live is not None:
        return reaction_live
    return _read_meta_live_at(db_path, "member_message_meta", guild_id)


def build_reaction_pairs(channel_id: int, payload: dict) -> list[ReactionPair]:
    """Build ``ReactionPair`` entries from a Discord message JSON payload.

    Bot-authored messages are intentionally included (humans react to bot posts).
    Message content is never read.
    """
    raw_reactions = payload.get("reactions") or ()
    if not raw_reactions:
        return []
    raw_msg_id = payload.get("id")
    if raw_msg_id is None:
        return []
    message_id = int(raw_msg_id)
    cid = int(channel_id)
    pairs: list[ReactionPair] = []
    seen: set[tuple[str, int]] = set()
    for entry in raw_reactions:
        if not isinstance(entry, dict):
            continue
        emoji = entry.get("emoji") or {}
        emoji_id = emoji.get("id")
        if emoji_id:
            emoji_key = _clip_emoji_key(str(emoji_id))
            name_part = str(emoji.get("name") or "").strip() or "_"
            emoji_param = f"{name_part}:{emoji_id}"
        else:
            raw_name = emoji.get("name")
            if not raw_name:
                continue
            emoji_param = str(raw_name)
            emoji_key = _clip_emoji_key(emoji_param)

        details = entry.get("count_details")
        if isinstance(details, dict) and ("normal" in details or "burst" in details):
            normal = int(details.get("normal") or 0)
            burst = int(details.get("burst") or 0)
        else:
            normal = int(entry.get("count") or 0)
            burst = 0

        if normal > 0 and (emoji_key, 0) not in seen:
            seen.add((emoji_key, 0))
            pairs.append(ReactionPair(cid, message_id, emoji_key, emoji_param, 0))
        if burst > 0 and (emoji_key, 1) not in seen:
            seen.add((emoji_key, 1))
            pairs.append(ReactionPair(cid, message_id, emoji_key, emoji_param, 1))
    return pairs


def _retry_after_seconds(exc: Exception) -> float | None:
    if isinstance(exc, discord.RateLimited):
        return max(0.0, float(exc.retry_after))
    if isinstance(exc, discord.HTTPException) and getattr(exc, "status", None) == 429:
        raw = getattr(exc, "retry_after", None)
        if raw is None:
            response = getattr(exc, "response", None)
            headers = getattr(response, "headers", None) if response is not None else None
            if headers is not None:
                raw = headers.get("Retry-After") or headers.get("retry-after")
        if raw is not None:
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                pass
        return 1.0
    return None


def _classify_missing_error(exc: Exception) -> str | None:
    code = getattr(exc, "code", None)
    if code == 10014:
        return "unknown_emoji"
    if code == 10008:
        return "missing"
    if isinstance(exc, discord.NotFound):
        return "missing"
    if isinstance(exc, discord.HTTPException) and getattr(exc, "status", None) == 404:
        return "missing"
    return None


def _is_forbidden(exc: Exception) -> bool:
    if isinstance(exc, discord.Forbidden):
        return True
    return isinstance(exc, discord.HTTPException) and getattr(exc, "status", None) == 403


class _ChannelRotator:
    """Round-robin dispatcher rotating across channels with queued pairs."""

    def __init__(
        self,
        pairs_by_channel: dict[int, deque[ReactionPair]],
        channel_limiter: ChannelRateLimiter,
    ) -> None:
        self._queues: dict[int, deque[ReactionPair]] = {
            int(cid): deque(items) for cid, items in pairs_by_channel.items() if items
        }
        self._order: deque[int] = deque(self._queues.keys())
        self._limiter = channel_limiter
        self._in_flight: dict[int, int] = {}
        self.unreadable: set[int] = set()

    def mark_unreadable(self, channel_id: int) -> None:
        cid = int(channel_id)
        self.unreadable.add(cid)
        self._queues.pop(cid, None)

    def release(self, channel_id: int) -> None:
        cid = int(channel_id)
        count = self._in_flight.get(cid, 0)
        if count <= 1:
            self._in_flight.pop(cid, None)
        else:
            self._in_flight[cid] = count - 1

    def next_pair(self) -> ReactionPair | None:
        alive: deque[int] = deque()
        for cid in self._order:
            if cid in self.unreadable:
                continue
            if self._queues.get(cid):
                alive.append(cid)
        self._order = alive
        if not self._order:
            return None

        # Prefer the next channel in round-robin order that has immediate capacity.
        n = len(self._order)
        for _ in range(n):
            cid = self._order[0]
            if self._limiter.wait_time(cid) <= 0.0 and self._in_flight.get(cid, 0) < self._limiter.remaining(cid):
                self._order.popleft()
                pair = self._queues[cid].popleft()
                if self._queues[cid]:
                    self._order.append(cid)
                else:
                    self._queues.pop(cid, None)
                self._in_flight[cid] = self._in_flight.get(cid, 0) + 1
                return pair
            self._order.rotate(-1)

        # Otherwise choose the channel that becomes ready soonest.
        best_idx = 0
        best_key: tuple[float, int, int] | None = None
        for idx, cid in enumerate(self._order):
            key = (self._limiter.wait_time(cid), self._in_flight.get(cid, 0), idx)
            if best_key is None or key < best_key:
                best_key = key
                best_idx = idx
        self._order.rotate(-best_idx)
        cid = self._order.popleft()
        pair = self._queues[cid].popleft()
        if self._queues[cid]:
            self._order.append(cid)
        else:
            self._queues.pop(cid, None)
        self._in_flight[cid] = self._in_flight.get(cid, 0) + 1
        return pair


async def _collect_pairs(
    http,
    store: StatsStore | None,
    args,
    tally: MemberReactionTally,
    start: datetime,
    cutoff: datetime,
) -> dict[int, deque[ReactionPair]]:
    """Phase 1: walk target channels oldest->newest and queue unfinished reaction pairs."""
    limit_pairs = getattr(args, "limit_pairs", None)
    if limit_pairs is not None and limit_pairs <= 0:
        return {}

    if args.channel is not None:
        targets = [(int(args.channel), int(args.channel))]
    else:
        targets, _names, _emoji_names, _guild_name = await _targets(http, args.guild_id)

    pairs_by_channel: dict[int, deque[ReactionPair]] = {}
    hit_limit = False

    for index, (channel_id, _parent_id) in enumerate(targets):
        if hit_limit:
            break
        tally.channels_walked += 1
        done_keys = set() if store is None else store.member_reaction_done_keys(args.guild_id, channel_id)
        seen_in_channel: set[tuple[int, str, int]] = set()
        gaps = fetch_gaps([], start, cutoff)
        channel_queue: deque[ReactionPair] = deque()

        for after, before in gaps:
            if hit_limit:
                break
            try:
                async for kept, _exhausted in _history(http, channel_id, after, before):
                    tally.history_requests += 1
                    for msg in kept:
                        when = message_created_at(msg)
                        if classify_message(when, cutoff) == "skip":
                            continue
                        tally.messages_scanned += 1
                        msg_pairs = build_reaction_pairs(channel_id, msg)
                        if not msg_pairs:
                            continue
                        tally.reacted_messages += 1
                        for pair in msg_pairs:
                            key = (pair.message_id, pair.emoji_key, pair.reaction_type)
                            if key in seen_in_channel:
                                continue
                            seen_in_channel.add(key)
                            if key in done_keys:
                                tally.pairs_skipped_done += 1
                                continue
                            channel_queue.append(pair)
                            if pair.reaction_type == 0:
                                tally.pairs_queued_type0 += 1
                            else:
                                tally.pairs_queued_type1 += 1
                            if limit_pairs is not None and tally.pairs_queued >= limit_pairs:
                                hit_limit = True
                                break
                        if hit_limit:
                            break
                    if hit_limit:
                        break
            except _Unreadable:
                tally.history_requests += 1

        if channel_queue:
            pairs_by_channel[channel_id] = channel_queue

        if not hit_limit and index + 1 < len(targets):
            await asyncio.sleep(CHANNEL_SLEEP_S)

    return pairs_by_channel


async def _fetch_reaction_page(
    http,
    pair: ReactionPair,
    after: int | None,
    global_limiter: GlobalRateLimiter,
    channel_limiter: ChannelRateLimiter,
    tally: MemberReactionTally,
) -> list[dict]:
    """Fetch one page of up to 100 reaction users, retrying surfaced 429s up to 5 times."""
    attempt = 0
    while True:
        await _acquire_limiters(global_limiter, channel_limiter, pair.channel_id)
        tally.reaction_requests += 1
        try:
            page = await http.get_reaction_users(
                pair.channel_id,
                pair.message_id,
                pair.emoji_param,
                100,
                after=after,
                type=pair.reaction_type,
            )
            return list(page or ())
        except Exception as exc:
            retry_after = _retry_after_seconds(exc)
            if retry_after is None:
                raise
            # When aiohttp's request trace is active (tally.requests > 0), the 429
            # was already counted in on_request_end; count here only for offline mocks.
            if tally.requests == 0:
                tally.limited += 1
            attempt += 1
            if attempt > MAX_429_RETRIES:
                raise
            await asyncio.sleep(retry_after)


async def _fetch_all_reactors(
    http,
    pair: ReactionPair,
    global_limiter: GlobalRateLimiter,
    channel_limiter: ChannelRateLimiter,
    tally: MemberReactionTally,
) -> tuple[str, list[int]]:
    """Paginate all human reactors for one ``ReactionPair``.

    Returns ``(status, human_user_ids)`` where status is ``'ok'``,
    ``'unknown_emoji'``, ``'missing'``, or ``'forbidden'``.
    """
    user_ids: list[int] = []
    after: int | None = None
    while True:
        try:
            page = await _fetch_reaction_page(
                http, pair, after, global_limiter, channel_limiter, tally
            )
        except Exception as exc:
            missing_status = _classify_missing_error(exc)
            if missing_status is not None:
                return missing_status, []
            if _is_forbidden(exc):
                return "forbidden", []
            raise

        tally.users_returned += len(page)
        for user in page:
            if not isinstance(user, dict):
                continue
            if user.get("bot") or user.get("system"):
                tally.bot_users_skipped += 1
                continue
            raw_uid = user.get("id")
            if raw_uid is None:
                continue
            try:
                user_ids.append(int(raw_uid))
            except (TypeError, ValueError):
                continue

        if len(page) < 100:
            break
        last_raw = page[-1].get("id") if isinstance(page[-1], dict) else None
        if last_raw is None:
            break
        last_id = int(last_raw)
        if after is not None and last_id <= after:
            break
        after = last_id

    # Preserve order while deduplicating user ids within a pair.
    return "ok", list(dict.fromkeys(user_ids))


async def _attribute_pairs(
    http,
    store: StatsStore | None,
    guild_id: int,
    pairs_by_channel: dict[int, deque[ReactionPair]],
    tally: MemberReactionTally,
    *,
    rate: float,
    per_channel: int,
    started_monotonic: float,
    clock: Callable[[], float] | None = None,
    sleeper: Callable[[float], Awaitable[None]] | None = None,
) -> None:
    """Phase 2: attribute reactors for queued pairs with channel-rotating concurrency."""
    total_queued = sum(len(q) for q in pairs_by_channel.values())
    if total_queued == 0:
        return

    now_fn = clock if clock is not None else time.monotonic
    global_limiter = GlobalRateLimiter(rate, clock=clock, sleeper=sleeper)
    channel_limiter = ChannelRateLimiter(
        per_channel, CHANNEL_WINDOW_S, clock=clock, sleeper=sleeper
    )
    rotator = _ChannelRotator(pairs_by_channel, channel_limiter)
    last_reported = 0

    def maybe_report_progress() -> None:
        nonlocal last_reported
        done = tally.pairs_finished
        if done - last_reported >= PROGRESS_INTERVAL:
            last_reported = done
            elapsed = max(0.0, now_fn() - started_monotonic)
            print(
                f"progress: {done}/{total_queued} pairs, "
                f"requests={tally.total_requests}, "
                f"429s={tally.limited}, "
                f"elapsed={elapsed:.1f}s",
                flush=True,
            )

    async def worker() -> None:
        while True:
            pair = rotator.next_pair()
            if pair is None:
                return
            try:
                if pair.channel_id in rotator.unreadable:
                    continue
                status, user_ids = await _fetch_all_reactors(
                    http, pair, global_limiter, channel_limiter, tally
                )
                if status == "forbidden":
                    rotator.mark_unreadable(pair.channel_id)
                    continue
                if status == "ok":
                    tally.pairs_ok += 1
                    if store is not None:
                        added = store.apply_member_reaction_pair(
                            guild_id,
                            pair.channel_id,
                            pair.message_id,
                            pair.emoji_key,
                            pair.reaction_type,
                            user_ids,
                            status="ok",
                        )
                        tally.new_credits += added
                        if added > 0:
                            tally.unique_users_credited.update(user_ids)
                    else:
                        tally.new_credits += len(user_ids)
                        tally.unique_users_credited.update(user_ids)
                elif status == "unknown_emoji":
                    tally.pairs_unknown_emoji += 1
                    if store is not None:
                        store.apply_member_reaction_pair(
                            guild_id,
                            pair.channel_id,
                            pair.message_id,
                            pair.emoji_key,
                            pair.reaction_type,
                            [],
                            status="unknown_emoji",
                        )
                else:
                    tally.pairs_missing += 1
                    if store is not None:
                        store.apply_member_reaction_pair(
                            guild_id,
                            pair.channel_id,
                            pair.message_id,
                            pair.emoji_key,
                            pair.reaction_type,
                            [],
                            status="missing",
                        )
                maybe_report_progress()
            finally:
                rotator.release(pair.channel_id)

    worker_count = max(
        1,
        min(
            total_queued,
            max(len(pairs_by_channel), int(math.ceil(rate * 2))),
            MAX_WORKERS,
        ),
    )
    tasks = [asyncio.create_task(worker()) for _ in range(worker_count)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _print_tally(
    tally: MemberReactionTally,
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
    print(f"channels walked: {tally.channels_walked}")
    print(f"messages scanned: {tally.messages_scanned}")
    print(f"reacted messages: {tally.reacted_messages}")
    print(
        f"pairs queued: {tally.pairs_queued} "
        f"(type0={tally.pairs_queued_type0}, type1={tally.pairs_queued_type1})"
    )
    print(f"pairs skipped as already done: {tally.pairs_skipped_done}")
    print(
        f"pairs finished: ok={tally.pairs_ok}, "
        f"unknown_emoji={tally.pairs_unknown_emoji}, "
        f"missing={tally.pairs_missing}"
    )
    print(f"Get Reactions requests: {tally.reaction_requests}")
    print(f"history requests: {tally.history_requests}")
    print(f"total requests: {tally.total_requests}")
    print(f"429 count: {tally.limited}")
    print(f"users returned: {tally.users_returned}")
    print(f"bot users skipped: {tally.bot_users_skipped}")
    print(f"unique users credited: {len(tally.unique_users_credited)}")
    print(f"new credits (all-time reactions credited): {tally.new_credits}")
    print(f"wall seconds: {elapsed_s:.1f}")
    if dry_run:
        print("dry-run wrote nothing; checkpoints were not updated")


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


def _collect_weekly_reaction_counts(
    db_path: Path,
    guild_id: int,
    window_start: datetime,
    window_end: datetime,
    channel_id: int | None,
) -> dict[int, dict[int, int]]:
    """Collect per-channel, per-user backfill reaction counts for the weekly window.

    Only counts ``member_reaction_credit`` rows with ``live = 0``; live-created
    credits already counted weekly when they happened.
    """
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('member_reaction_credit', 'member_reaction_done')"
            ).fetchall()
        }
        if tables != {"member_reaction_credit", "member_reaction_done"}:
            return {}
        credit_cols = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(member_reaction_credit)").fetchall()
        }
        live_filter = " AND c.live = 0" if "live" in credit_cols else ""
        sql = f"""
            SELECT d.channel_id, c.message_id, c.user_id
            FROM member_reaction_credit c
            JOIN member_reaction_done d
              ON d.guild_id = c.guild_id
             AND d.message_id = c.message_id
             AND d.emoji_key = c.emoji_key
             AND d.reaction_type = c.reaction_type
            WHERE c.guild_id = ?{live_filter}
        """
        params: list[int] = [int(guild_id)]
        if channel_id is not None:
            sql += " AND d.channel_id = ?"
            params.append(int(channel_id))
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    counts_by_channel: dict[int, dict[int, int]] = {}
    for cid_raw, msg_id_raw, uid_raw in rows:
        msg_time = _snowflake_datetime(int(msg_id_raw))
        if window_start <= msg_time < window_end:
            cid = int(cid_raw)
            uid = int(uid_raw)
            ch_counts = counts_by_channel.setdefault(cid, {})
            ch_counts[uid] = ch_counts.get(uid, 0) + 1
    return counts_by_channel


def _weekly_fill_reactions(args) -> int:
    db_path = Path(args.db)
    cutoff = resolve_cutoff(db_path, args.guild_id, args.cutoff)
    if cutoff is None:
        print(
            "No recorded member_reaction or member_message live_at in target DB "
            "and no --before/--cutoff provided.",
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

    counts_by_channel = _collect_weekly_reaction_counts(
        db_path,
        args.guild_id,
        window_start,
        window_end,
        args.channel,
    )

    store: StatsStore | None = None
    if not args.dry_run:
        backup = _backup_db(db_path)
        if backup is not None:
            print(f"backup: {backup}")
        store = StatsStore(db_path, busy_timeout_ms=30000)

    channels_filled = 0
    channels_skipped = 0
    total_added = 0
    unique_users: set[int] = set()
    try:
        filled_channels = (
            store.member_weekly_filled_channels(args.guild_id, week_start, "reactions")
            if store is not None
            else _read_filled_channels(db_path, args.guild_id, week_start, "reactions")
        )
        for channel_id in sorted(counts_by_channel):
            if channel_id in filled_channels:
                channels_skipped += 1
                continue
            counts = counts_by_channel[channel_id]
            if store is not None:
                added = store.apply_member_weekly_fill(
                    args.guild_id, week_start, "reactions", channel_id, counts
                )
            else:
                added = sum(counts.values())
            channels_filled += 1
            total_added += added
            unique_users.update(uid for uid, cnt in counts.items() if cnt > 0)
    finally:
        if store is not None:
            store.close()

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


async def _async_main(args) -> int:
    started = time.monotonic()
    db_path = Path(args.db)
    cutoff = resolve_cutoff(db_path, args.guild_id, args.cutoff)
    if cutoff is None:
        print(
            "No recorded member_reaction or member_message live_at in target DB "
            "and no --before/--cutoff provided.",
            file=sys.stderr,
        )
        return 2
    start, cutoff = resolve_member_reaction_window(since=args.since, cutoff=cutoff)
    tally = MemberReactionTally()
    store: StatsStore | None = None
    if not args.dry_run:
        backup = _backup_db(db_path)
        if backup is not None:
            print(f"backup: {backup}")
        store = StatsStore(db_path, busy_timeout_ms=30000)
        store.ensure_member_reaction_live_at(args.guild_id, cutoff)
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
        pairs_by_channel = await _collect_pairs(http, store, args, tally, start, cutoff)
        await _attribute_pairs(
            http,
            store,
            args.guild_id,
            pairs_by_channel,
            tally,
            rate=args.rate,
            per_channel=args.per_channel,
            started_monotonic=started,
        )
    finally:
        if store is not None:
            store.close()
        if http is not None:
            await http.close()
    elapsed = time.monotonic() - started
    _print_tally(tally, elapsed, dry_run=bool(args.dry_run), start=start, cutoff=cutoff)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Backfill per-member all-time reactions-given counts from Discord history (REST only)."
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--channel",
        type=int,
        default=None,
        help="Restrict walk to a single channel or thread id",
    )
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument(
        "--before",
        "--cutoff",
        dest="cutoff",
        default=None,
        help=(
            "Aware ISO datetime override for exclusive cutoff (Pacific if naive). "
            "Default: recorded member_reaction live_at, else member_message live_at."
        ),
    )
    parser.add_argument("--guild-id", type=int, default=GUILD_ID)
    parser.add_argument(
        "--since",
        default=None,
        help="Optional Pacific YYYY-MM-DD, snapped back to that Monday",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=DEFAULT_RATE,
        help=f"Global Get Reactions requests per second (default: {DEFAULT_RATE})",
    )
    parser.add_argument(
        "--per-channel",
        type=int,
        default=DEFAULT_PER_CHANNEL,
        help=f"Max Get Reactions requests per channel per 5 s (default: {DEFAULT_PER_CHANNEL})",
    )
    parser.add_argument(
        "--limit-pairs",
        type=int,
        default=None,
        help="Stop after N queued pairs (for smoke tests)",
    )
    parser.add_argument(
        "--weekly-fill",
        action="store_true",
        help="Fill current-week pre-live_at reaction counts from DB credits into weekly only (no Discord calls)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.weekly_fill:
        return _weekly_fill_reactions(args)
    if args.rate <= 0:
        print("--rate must be > 0", file=sys.stderr)
        return 2
    if args.per_channel < 1:
        print("--per-channel must be >= 1", file=sys.stderr)
        return 2
    if args.limit_pairs is not None and args.limit_pairs < 0:
        print("--limit-pairs must be >= 0", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_async_main(args))
    except discord.LoginFailure:
        print("Discord login failed.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted; finished pairs remain committed.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
