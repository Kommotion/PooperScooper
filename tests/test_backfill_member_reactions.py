"""Per-member all-time reaction backfill CLI, limiters, and HTTP mock tests. Offline."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord.http import Route
from discord.utils import time_snowflake

from cogs.utils.stats_schedule import LA
from cogs.utils.stats_store import StatsStore

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_member_reactions",
    ROOT / "scripts" / "backfill_member_reactions.py",
)
backfill = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = backfill
_SPEC.loader.exec_module(backfill)


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str] | None = None, reason: str = "Error") -> None:
        self.status = status
        self.headers = headers or {}
        self.reason = reason


def _make_http_exc(cls, status: int, code: int = 0, message: str = "error", headers: dict[str, str] | None = None):
    return cls(_FakeResponse(status, headers=headers), {"code": code, "message": message})


def _msg(
    when: datetime,
    *,
    author_id: int = 1,
    bot: bool = False,
    system: bool = False,
    webhook_id: str | None = None,
    reactions: list[dict] | None = None,
    offset: int = 0,
) -> dict:
    sf = time_snowflake(when, high=False) + offset
    author: dict = {"id": str(author_id)}
    if bot:
        author["bot"] = True
    if system:
        author["system"] = True
    payload: dict = {
        "id": str(sf),
        "timestamp": when.isoformat(),
        "author": author,
        "content": "secret message body that must never be persisted",
    }
    if webhook_id is not None:
        payload["webhook_id"] = webhook_id
    if reactions is not None:
        payload["reactions"] = reactions
    return payload


class _FakeHTTP:
    """Offline stand-in for discord.http.HTTPClient."""

    def __init__(
        self,
        pages_by_channel: dict[int, list[dict]],
        reactors: dict[tuple[int, int, str, int], list[dict] | list[Exception | list[dict]]],
        *,
        channels: list[dict] | None = None,
    ) -> None:
        self.pages_by_channel = {
            cid: sorted(msgs, key=lambda m: int(m["id"]))
            for cid, msgs in pages_by_channel.items()
        }
        self.channels = channels or [
            {"id": str(cid), "type": 0, "name": f"ch-{cid}"}
            for cid in pages_by_channel
        ]
        # Map (channel_id, message_id, emoji_param, reaction_type) -> users list or queue of scripted responses.
        self.reactors = reactors
        self.logs_calls = 0
        self.reaction_calls: list[tuple[int, int, str, int, int | None, int | None]] = []

    async def static_login(self, _token: str):
        return None

    async def close(self):
        return None

    async def get_all_guild_channels(self, _guild_id: int):
        return list(self.channels)

    async def get_active_threads(self, _guild_id: int):
        return {"threads": []}

    async def get_public_archived_threads(self, _channel_id: int, **_kwargs):
        return {"threads": [], "has_more": False}

    async def get_private_archived_threads(self, _channel_id: int, **_kwargs):
        return {"threads": [], "has_more": False}

    async def get_joined_private_archived_threads(self, _channel_id: int, **_kwargs):
        return {"threads": [], "has_more": False}

    async def request(self, route):
        if "emojis" in getattr(route, "path", ""):
            return []
        return {"name": "Test Guild"}

    async def logs_from(self, channel_id: int, limit: int, *, after: int = 0):
        self.logs_calls += 1
        msgs = [
            m
            for m in self.pages_by_channel.get(int(channel_id), [])
            if int(m["id"]) > int(after)
        ]
        return msgs[:limit]

    async def get_reaction_users(
        self,
        channel_id: int,
        message_id: int,
        emoji: str,
        limit: int,
        *,
        after: int | None = None,
        type: int | None = None,
    ):
        self.reaction_calls.append((int(channel_id), int(message_id), str(emoji), int(limit), after, type))
        key = (int(channel_id), int(message_id), str(emoji), int(type or 0))
        entry = self.reactors.get(key, [])
        if isinstance(entry, BaseException):
            raise entry
        # Scripted sequence of exceptions/pages (used to test 429 retry behavior).
        if isinstance(entry, deque):
            nxt = entry.popleft()
            if isinstance(nxt, BaseException):
                raise nxt
            users = nxt
        else:
            users = entry
        ordered = sorted(users, key=lambda u: int(u["id"]))
        if after is not None:
            ordered = [u for u in ordered if int(u["id"]) > int(after)]
        return ordered[:limit]


def _patch_offline(monkeypatch, fake_http: _FakeHTTP) -> None:
    async def no_sleep(_seconds: float):
        return None

    monkeypatch.setattr(backfill.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(backfill, "_backup_db", lambda _p: None)

    import scripts.backfill_weekly_stats as bws

    monkeypatch.setattr(bws.asyncio, "sleep", no_sleep)

    import cogs.utils.config as cfg_mod

    monkeypatch.setattr(
        cfg_mod,
        "load_config",
        lambda: SimpleNamespace(token=SimpleNamespace(get_secret_value=lambda: "fake-token")),
    )
    monkeypatch.setattr(backfill.discord.http, "HTTPClient", lambda *_a, **_kw: fake_http)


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


def test_build_reaction_pairs_custom_unicode_normal_burst_and_fallback():
    payload = {
        "id": "1234567890",
        "reactions": [
            # Custom with name, both normal and burst -> 2 pairs.
            {
                "count": 3,
                "count_details": {"normal": 2, "burst": 1},
                "emoji": {"id": "999001", "name": "party_blob"},
            },
            # Custom with missing name -> fallback "_:id", burst only -> 1 pair (type 1).
            {
                "count": 1,
                "count_details": {"normal": 0, "burst": 1},
                "emoji": {"id": "999002", "name": None},
            },
            # Unicode without count_details -> fallback normal=count, burst=0 -> 1 pair (type 0).
            {
                "count": 4,
                "emoji": {"id": None, "name": "🔥"},
            },
            # Zero count -> skipped.
            {
                "count": 0,
                "count_details": {"normal": 0, "burst": 0},
                "emoji": {"id": None, "name": "👍"},
            },
        ],
    }

    pairs = backfill.build_reaction_pairs(777, payload)
    assert [(p.channel_id, p.message_id, p.emoji_key, p.emoji_param, p.reaction_type) for p in pairs] == [
        (777, 1234567890, "999001", "party_blob:999001", 0),
        (777, 1234567890, "999001", "party_blob:999001", 1),
        (777, 1234567890, "999002", "_:999002", 1),
        (777, 1234567890, "🔥", "🔥", 0),
    ]

    # Passing emoji_param into discord.py's Route produces single URL-encoding (never double %25).
    custom_route = Route(
        "GET",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}",
        channel_id=777,
        message_id=1234567890,
        emoji=pairs[0].emoji_param,
    )
    assert custom_route.url.endswith("/reactions/party_blob%3A999001")
    assert "%25" not in custom_route.url

    unnamed_route = Route(
        "GET",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}",
        channel_id=777,
        message_id=1234567890,
        emoji=pairs[2].emoji_param,
    )
    assert unnamed_route.url.endswith("/reactions/_%3A999002")

    unicode_route = Route(
        "GET",
        "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}",
        channel_id=777,
        message_id=1234567890,
        emoji=pairs[3].emoji_param,
    )
    assert unicode_route.url.endswith("/reactions/%F0%9F%94%A5")
    assert "%25" not in unicode_route.url


def test_cli_exits_2_without_cutoff_and_does_not_create_db(tmp_path, capsys):
    db_path = tmp_path / "missing.sqlite3"
    code = backfill.main(["--dry-run", "--db", str(db_path)])
    assert code == 2
    assert not db_path.exists()
    err = capsys.readouterr().err
    assert "live_at" in err


def test_resolve_cutoff_precedence_override_reaction_then_message_live_at(tmp_path):
    db_path = tmp_path / "stats.sqlite3"
    msg_live = datetime(2026, 11, 27, 12, 0, tzinfo=LA)
    react_live = datetime(2026, 11, 28, 13, 0, tzinfo=LA)

    store = StatsStore(db_path)
    try:
        store.ensure_member_message_live_at(1, msg_live)
    finally:
        store.close()

    # Falls back to member_message_meta when member_reaction_meta is absent.
    assert backfill.resolve_cutoff(db_path, 1, None) == msg_live
    assert backfill.resolve_cutoff(db_path, 999, None) is None

    # Prefers member_reaction_meta once present.
    store = StatsStore(db_path)
    try:
        store._conn.execute(
            "INSERT INTO member_reaction_meta (guild_id, live_at) VALUES (?, ?)",
            (1, react_live.isoformat()),
        )
    finally:
        store.close()
    assert backfill.resolve_cutoff(db_path, 1, None) == react_live

    # CLI --before/--cutoff overrides both.
    override = backfill.resolve_cutoff(db_path, 1, "2026-11-26T10:00:00-08:00")
    assert override == datetime(2026, 11, 26, 10, 0, tzinfo=LA)


def test_limiters_respect_global_rate_and_per_channel_sliding_window_with_fake_clock():
    async def run_global():
        clock = _FakeClock(0.0)
        limiter = backfill.GlobalRateLimiter(3.0, clock=clock, sleeper=clock.sleep)
        times: list[float] = []
        for _ in range(10):
            await limiter.acquire()
            times.append(clock())
        return times

    global_times = asyncio.run(run_global())
    assert len(global_times) == 10
    assert global_times[0] == pytest.approx(0.0)
    # 10 calls at 3.0 req/s -> 9 intervals of 1/3 s = 3.0 s.
    assert global_times[-1] == pytest.approx(3.0, abs=1e-6)
    for a, b in zip(global_times, global_times[1:]):
        assert (b - a) >= (1.0 / 3.0) - 1e-6

    async def run_channel():
        clock = _FakeClock(0.0)
        limiter = backfill.ChannelRateLimiter(4, 5.0, clock=clock, sleeper=clock.sleep)
        ch1_times: list[float] = []
        ch2_times: list[float] = []
        for i in range(12):
            await limiter.acquire(100)
            ch1_times.append(clock())
            if i == 0:
                # Another channel is independent and allowed immediately at the same timestamp.
                await limiter.acquire(200)
                ch2_times.append(clock())
            # Small progression between calls within burst.
            clock.now += 0.1
        return ch1_times, ch2_times

    ch1_times, ch2_times = asyncio.run(run_channel())
    assert len(ch1_times) == 12
    assert ch2_times == [pytest.approx(0.0)]
    # In any open-left 5.0 s sliding window (t - 5.0, t], ch1 never exceeds 4 calls.
    for t in ch1_times:
        in_window = [x for x in ch1_times if (t - 5.0 + 1e-9) < x <= t + 1e-9]
        assert len(in_window) <= 4, (t, in_window)
    # 5th call on ch1 must wait until at least t = 5.0 s after the 1st call.
    assert ch1_times[4] >= ch1_times[0] + 5.0 - 1e-6
    assert ch1_times[8] >= ch1_times[4] + 5.0 - 1e-6


def test_bot_messages_included_bot_system_reactors_skipped_cutoff_enforced_and_pagination_at_100(
    tmp_path, monkeypatch, capsys
):
    db_path = tmp_path / "stats.sqlite3"
    cutoff = datetime(2026, 11, 28, 12, 0, tzinfo=LA)
    base = datetime(2026, 11, 25, 10, 0, tzinfo=LA)

    # Bot-authored message with 205 reactors (200 humans + 3 bots + 2 system) to test pagination across 3 pages.
    # Also include a human message at cutoff and after cutoff (both must be excluded).
    bot_msg = _msg(
        base,
        author_id=999,
        bot=True,
        reactions=[{"count": 205, "emoji": {"id": None, "name": "🎉"}}],
        offset=1,
    )
    at_cutoff_msg = _msg(
        cutoff,
        author_id=10,
        reactions=[{"count": 2, "emoji": {"id": None, "name": "🔥"}}],
        offset=2,
    )
    after_cutoff_msg = _msg(
        cutoff + timedelta(seconds=10),
        author_id=10,
        reactions=[{"count": 2, "emoji": {"id": None, "name": "🔥"}}],
        offset=3,
    )
    bot_msg_id = int(bot_msg["id"])

    # Build 205 reactors: first 100 are all bots/system (ids 1..100) so pagination MUST still advance!
    # Next 105 (ids 101..205): 100 humans on page 2, 5 humans on page 3.
    users_205: list[dict] = []
    for uid in range(1, 51):
        users_205.append({"id": str(uid), "bot": True})
    for uid in range(51, 101):
        users_205.append({"id": str(uid), "system": True})
    for uid in range(101, 206):
        users_205.append({"id": str(uid)})

    fake_http = _FakeHTTP(
        {100: [bot_msg, at_cutoff_msg, after_cutoff_msg]},
        {
            (100, bot_msg_id, "🎉", 0): users_205,
            (100, int(at_cutoff_msg["id"]), "🔥", 0): [{"id": "500"}],
            (100, int(after_cutoff_msg["id"]), "🔥", 0): [{"id": "501"}],
        },
    )
    _patch_offline(monkeypatch, fake_http)

    code = backfill.main(
        [
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "messages scanned: 1" in out
    assert "reacted messages: 1" in out
    assert "Get Reactions requests: 3" in out
    assert "users returned: 205" in out
    assert "bot users skipped: 100" in out
    assert "unique users credited: 105" in out
    assert "new credits (all-time reactions credited): 105" in out

    # Verify pagination calls used after=None, after=100, after=200.
    assert [call[4] for call in fake_http.reaction_calls] == [None, 100, 200]

    store = StatsStore(db_path)
    try:
        rows = _member_reactions(store, 1)
        assert len(rows) == 105
        # Only human ids 101..205 credited; weekly == 0, all_time == 1.
        for uid in range(101, 206):
            assert rows[uid] == (0, 1)
        # Bot/system ids and post-cutoff users absent.
        for uid in (1, 50, 51, 100, 500, 501):
            assert uid not in rows
        # Reaction live_at row was ensured.
        assert store.recorded_member_reaction_live_at(1) == cutoff
        # Secret content never stored.
        assert b"secret message body" not in db_path.read_bytes()
    finally:
        store.close()


def test_dry_run_real_run_idempotent_rerun_and_preexisting_live_credit_no_double_count(
    tmp_path, monkeypatch, capsys
):
    db_path = tmp_path / "stats.sqlite3"
    cutoff = datetime(2026, 11, 28, 12, 0, tzinfo=LA)
    base = datetime(2026, 11, 25, 10, 0, tzinfo=LA)
    live_when = datetime(2026, 11, 28, 13, 0, tzinfo=LA)

    m1 = _msg(
        base,
        author_id=10,
        reactions=[
            {"count": 2, "count_details": {"normal": 2, "burst": 0}, "emoji": {"id": None, "name": "🔥"}},
            {"count": 1, "count_details": {"normal": 0, "burst": 1}, "emoji": {"id": "777", "name": "spark"}},
        ],
        offset=1,
    )
    m2 = _msg(
        base + timedelta(minutes=5),
        author_id=20,
        reactions=[{"count": 1, "emoji": {"id": "888", "name": None}}],
        offset=2,
    )
    m1_id, m2_id = int(m1["id"]), int(m2["id"])

    # Pre-seed DB with member_reaction_meta live_at AND a pre-existing live reaction by user 10 on (m1, 🔥, 0).
    store = StatsStore(db_path)
    try:
        store.ensure_member_reaction_live_at(1, cutoff)
        store.record_reaction(
            1, 10, "🔥", name="🔥", is_custom=False, when=live_when, message_id=m1_id, reaction_type=0
        )
        store.flush()
    finally:
        store.close()

    fake_http = _FakeHTTP(
        {100: [m1], 200: [m2]},
        {
            (100, m1_id, "🔥", 0): [{"id": "10"}, {"id": "20"}],
            (100, m1_id, "spark:777", 1): [{"id": "20"}, {"id": "30"}],
            (200, m2_id, "_:888", 0): [{"id": "30"}],
        },
    )
    _patch_offline(monkeypatch, fake_http)

    # 1. Dry-run makes Get Reactions calls, ignores done keys, and writes NOTHING.
    code = backfill.main(["--dry-run", "--db", str(db_path), "--guild-id", "1", "--since", "2026-11-23"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mode: dry-run" in out
    assert "pairs queued: 3 (type0=2, type1=1)" in out
    assert "Get Reactions requests: 3" in out
    assert "dry-run wrote nothing" in out
    assert len(fake_http.reaction_calls) == 3

    check = StatsStore(db_path)
    try:
        # Only the pre-existing live reaction for user 10 exists.
        assert _member_reactions(check, 1) == {10: (1, 1)}
        assert check.member_reaction_done_keys(1, 100) == set()
        assert check.member_reaction_done_keys(1, 200) == set()
    finally:
        check.close()

    # 2. Real run credits all-time only, without double-counting user 10's pre-existing live credit.
    fake_http.reaction_calls.clear()
    code = backfill.main(["--db", str(db_path), "--guild-id", "1", "--since", "2026-11-23"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mode: applied" in out
    assert "pairs finished: ok=3, unknown_emoji=0, missing=0" in out
    assert "Get Reactions requests: 3" in out
    # 5 total human reactions across 3 pairs minus 1 pre-existing live credit for user 10 = 4 new credits.
    assert "new credits (all-time reactions credited): 4" in out
    assert len(fake_http.reaction_calls) == 3

    check = StatsStore(db_path)
    try:
        # User 10 kept (weekly=1, all_time=1) — NOT double-counted!
        # User 20 got +2 all_time, weekly stays 0.
        # User 30 got +2 all_time, weekly stays 0.
        assert _member_reactions(check, 1) == {
            10: (1, 1),
            20: (0, 2),
            30: (0, 2),
        }
        assert check.member_reaction_done_keys(1, 100) == {(m1_id, "🔥", 0), (m1_id, "777", 1)}
        assert check.member_reaction_done_keys(1, 200) == {(m2_id, "888", 0)}
    finally:
        check.close()

    # 3. Rerun after completion makes 0 Get Reactions calls and credits 0.
    fake_http.reaction_calls.clear()
    code = backfill.main(["--db", str(db_path), "--guild-id", "1", "--since", "2026-11-23"])
    assert code == 0
    out = capsys.readouterr().out
    assert "pairs queued: 0 (type0=0, type1=0)" in out
    assert "pairs skipped as already done: 3" in out
    assert "Get Reactions requests: 0" in out
    assert "new credits (all-time reactions credited): 0" in out
    assert len(fake_http.reaction_calls) == 0

    check = StatsStore(db_path)
    try:
        assert _member_reactions(check, 1) == {
            10: (1, 1),
            20: (0, 2),
            30: (0, 2),
        }
    finally:
        check.close()


def test_errors_404_10014_10008_403_and_429_retry(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "stats.sqlite3"
    cutoff = datetime(2026, 11, 28, 12, 0, tzinfo=LA)
    base = datetime(2026, 11, 25, 10, 0, tzinfo=LA)

    m_ok_429 = _msg(base, reactions=[{"count": 1, "emoji": {"id": None, "name": "🔥"}}], offset=1)
    m_unknown_emoji = _msg(base, reactions=[{"count": 1, "emoji": {"id": "4041", "name": "gone"}}], offset=2)
    m_missing_msg = _msg(base, reactions=[{"count": 1, "emoji": {"id": None, "name": "💀"}}], offset=3)
    m_generic_404 = _msg(base, reactions=[{"count": 1, "emoji": {"id": None, "name": "❓"}}], offset=4)
    m_forbidden = _msg(base, reactions=[{"count": 1, "emoji": {"id": None, "name": "🔒"}}], offset=5)

    # Script two 429s before succeeding on m_ok_429.
    retry_queue: deque = deque(
        [
            discord.RateLimited(0.25),
            _make_http_exc(discord.HTTPException, 429, message="rate limited", headers={"Retry-After": "0.5"}),
            [{"id": "42"}],
        ]
    )

    fake_http = _FakeHTTP(
        {
            100: [m_ok_429, m_unknown_emoji, m_missing_msg, m_generic_404],
            200: [m_forbidden],
        },
        {
            (100, int(m_ok_429["id"]), "🔥", 0): retry_queue,
            (100, int(m_unknown_emoji["id"]), "gone:4041", 0): _make_http_exc(
                discord.HTTPException, 400, code=10014, message="Unknown Emoji"
            ),
            (100, int(m_missing_msg["id"]), "💀", 0): _make_http_exc(
                discord.NotFound, 404, code=10008, message="Unknown Message"
            ),
            (100, int(m_generic_404["id"]), "❓", 0): _make_http_exc(
                discord.NotFound, 404, code=0, message="Not Found"
            ),
            (200, int(m_forbidden["id"]), "🔒", 0): _make_http_exc(
                discord.Forbidden, 403, code=50001, message="Missing Access"
            ),
        },
    )
    _patch_offline(monkeypatch, fake_http)

    code = backfill.main(
        [
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "pairs finished: ok=1, unknown_emoji=1, missing=2" in out
    assert "429 count: 2" in out
    assert "new credits (all-time reactions credited): 1" in out

    store = StatsStore(db_path)
    try:
        assert _member_reactions(store, 1) == {42: (0, 1)}
        statuses = {
            (int(r["channel_id"]), int(r["message_id"]), str(r["emoji_key"])): str(r["status"])
            for r in store._conn.execute(
                "SELECT channel_id, message_id, emoji_key, status FROM member_reaction_done WHERE guild_id = 1"
            )
        }
        assert statuses == {
            (100, int(m_ok_429["id"]), "🔥"): "ok",
            (100, int(m_unknown_emoji["id"]), "4041"): "unknown_emoji",
            (100, int(m_missing_msg["id"]), "💀"): "missing",
            (100, int(m_generic_404["id"]), "❓"): "missing",
        }
        # 403 channel left undone.
        assert store.member_reaction_done_keys(1, 200) == set()
    finally:
        store.close()

    # Rerun skips all 4 done pairs in ch100 (including unknown_emoji and missing), only retries ch200.
    fake_http.reaction_calls.clear()
    fake_http.reactors[(200, int(m_forbidden["id"]), "🔒", 0)] = [{"id": "77"}]
    code = backfill.main(
        [
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
        ]
    )
    assert code == 0
    assert len(fake_http.reaction_calls) == 1
    assert fake_http.reaction_calls[0][0] == 200


def test_limit_pairs_and_channel_rotation(tmp_path, monkeypatch):
    db_path = tmp_path / "stats.sqlite3"
    cutoff = datetime(2026, 11, 28, 12, 0, tzinfo=LA)
    base = datetime(2026, 11, 25, 10, 0, tzinfo=LA)

    # 3 channels, 2 reacted messages each -> 6 pairs total.
    ch_msgs: dict[int, list[dict]] = {}
    reactors: dict[tuple[int, int, str, int], list[dict]] = {}
    offset = 1
    for cid in (100, 200, 300):
        msgs = []
        for idx in range(2):
            m = _msg(
                base + timedelta(minutes=offset),
                reactions=[{"count": 1, "emoji": {"id": None, "name": "👍"}}],
                offset=offset,
            )
            offset += 1
            msgs.append(m)
            reactors[(cid, int(m["id"]), "👍", 0)] = [{"id": str(1000 + cid + idx)}]
        ch_msgs[cid] = msgs

    # First verify channel rotator alternates channels cleanly.
    limiter = backfill.ChannelRateLimiter(4, 5.0)
    pairs_by_ch = {
        cid: deque(
            backfill.ReactionPair(cid, int(m["id"]), "👍", "👍", 0)
            for m in ch_msgs[cid]
        )
        for cid in (100, 200, 300)
    }
    rotator = backfill._ChannelRotator(pairs_by_ch, limiter)
    dispatched: list[int] = []
    while True:
        pair = rotator.next_pair()
        if pair is None:
            break
        dispatched.append(pair.channel_id)
        rotator.release(pair.channel_id)
    assert dispatched == [100, 200, 300, 100, 200, 300]

    # Now verify --limit-pairs 2 stops after 2 pairs and a follow-up finishes the remaining 4.
    fake_http = _FakeHTTP(ch_msgs, reactors)
    _patch_offline(monkeypatch, fake_http)

    code = backfill.main(
        [
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
            "--limit-pairs",
            "2",
        ]
    )
    assert code == 0
    assert len(fake_http.reaction_calls) == 2

    fake_http.reaction_calls.clear()
    code = backfill.main(
        [
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
        ]
    )
    assert code == 0
    assert len(fake_http.reaction_calls) == 4


def test_attribute_pairs_combined_limiters_and_rotation_under_fake_clock():
    clock = _FakeClock(0.0)
    call_log: list[tuple[float, int]] = []

    class _ClockHTTP:
        async def get_reaction_users(self, channel_id, message_id, emoji, limit, *, after=None, type=None):
            call_log.append((clock(), int(channel_id)))
            return [{"id": "10"}]

    pairs_by_ch = {
        100: deque(backfill.ReactionPair(100, 1000 + i, "🔥", "🔥", 0) for i in range(6)),
        200: deque(backfill.ReactionPair(200, 2000 + i, "🔥", "🔥", 0) for i in range(6)),
    }
    tally = backfill.MemberReactionTally()

    asyncio.run(
        backfill._attribute_pairs(
            _ClockHTTP(),
            None,
            1,
            pairs_by_ch,
            tally,
            rate=3.0,
            per_channel=4,
            started_monotonic=0.0,
            clock=clock,
            sleeper=clock.sleep,
        )
    )

    assert len(call_log) == 12
    assert tally.pairs_ok == 12
    # Must rotate across channels instead of draining channel 100 first.
    first_four_channels = [cid for _t, cid in call_log[:4]]
    assert 100 in first_four_channels and 200 in first_four_channels

    # Global rate: 12 calls at <= 3.0 req/s take at least 11 / 3.0 s.
    all_times = sorted(t for t, _cid in call_log)
    assert all_times[-1] - all_times[0] >= (11.0 / 3.0) - 1e-6

    # Per-channel sliding window: never > 4 calls in any 5.0 s window for any channel.
    for cid in (100, 200):
        ch_times = sorted(t for t, c in call_log if c == cid)
        assert len(ch_times) == 6
        for t in ch_times:
            in_win = [x for x in ch_times if (t - 5.0 + 1e-9) < x <= t + 1e-9]
            assert len(in_win) <= 4, (cid, t, in_win)


def test_channel_flag_and_backup_behavior_and_midrun_resume(tmp_path, monkeypatch):
    db_path = tmp_path / "stats.sqlite3"
    cutoff = datetime(2026, 11, 28, 12, 0, tzinfo=LA)
    base = datetime(2026, 11, 25, 10, 0, tzinfo=LA)

    m1 = _msg(base, reactions=[{"count": 1, "emoji": {"id": None, "name": "🔥"}}], offset=1)
    m2 = _msg(base + timedelta(minutes=1), reactions=[{"count": 1, "emoji": {"id": None, "name": "👍"}}], offset=2)
    m3 = _msg(base + timedelta(minutes=2), reactions=[{"count": 1, "emoji": {"id": None, "name": "🎉"}}], offset=3)

    backup_calls: list[Path] = []

    fake_http = _FakeHTTP(
        {100: [m1, m2], 200: [m3]},
        {
            (100, int(m1["id"]), "🔥", 0): [{"id": "10"}],
            (100, int(m2["id"]), "👍", 0): [{"id": "20"}],
            (200, int(m3["id"]), "🎉", 0): [{"id": "30"}],
        },
    )
    _patch_offline(monkeypatch, fake_http)
    monkeypatch.setattr(backfill, "_backup_db", lambda p: backup_calls.append(p) or None)

    # Dry-run with --channel 100: does NOT back up DB and only walks channel 100.
    code = backfill.main(
        [
            "--dry-run",
            "--channel",
            "100",
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
        ]
    )
    assert code == 0
    assert backup_calls == []
    assert {c[0] for c in fake_http.reaction_calls} == {100}

    # Simulate an interruption (task cancellation, as on Ctrl-C) on m2 during a real run
    # -> m1 stays committed in SQLite and m2 remains undone for resume.
    fake_http.reaction_calls.clear()
    fake_http.reactors[(100, int(m2["id"]), "👍", 0)] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        backfill.main(
            [
                "--channel",
                "100",
                "--db",
                str(db_path),
                "--guild-id",
                "1",
                "--cutoff",
                cutoff.isoformat(),
                "--since",
                "2026-11-23",
            ]
        )
    assert len(backup_calls) == 1

    store = StatsStore(db_path)
    try:
        assert _member_reactions(store, 1) == {10: (0, 1)}
        assert store.member_reaction_done_keys(1, 100) == {(int(m1["id"]), "🔥", 0)}
    finally:
        store.close()

    # Resume finishes m2 without redoing m1.
    fake_http.reaction_calls.clear()
    fake_http.reactors[(100, int(m2["id"]), "👍", 0)] = [{"id": "20"}]
    code = backfill.main(
        [
            "--channel",
            "100",
            "--db",
            str(db_path),
            "--guild-id",
            "1",
            "--cutoff",
            cutoff.isoformat(),
            "--since",
            "2026-11-23",
        ]
    )
    assert code == 0
    assert len(fake_http.reaction_calls) == 1
    assert fake_http.reaction_calls[0][1] == int(m2["id"])

    store = StatsStore(db_path)
    try:
        assert _member_reactions(store, 1) == {10: (0, 1), 20: (0, 1)}
    finally:
        store.close()

