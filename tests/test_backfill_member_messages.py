"""Per-member message history backfill store helpers and CLI tests. Offline."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from discord.utils import time_snowflake

from cogs.utils.stats_schedule import LA
from cogs.utils.stats_store import StatsStore

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_member_messages",
    ROOT / "scripts" / "backfill_member_messages.py",
)
backfill = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = backfill
_SPEC.loader.exec_module(backfill)


def _msg(when: datetime, user_id: int, *, bot: bool = False, system: bool = False, webhook_id: str | None = None, offset: int = 0) -> dict:
    sf = time_snowflake(when, high=False) + offset
    author: dict = {"id": str(user_id)}
    if bot:
        author["bot"] = True
    if system:
        author["system"] = True
    payload: dict = {
        "id": str(sf),
        "timestamp": when.isoformat(),
        "author": author,
        "content": "secret message text that must never be stored",
    }
    if webhook_id is not None:
        payload["webhook_id"] = webhook_id
    return payload


class _FakeHTTP:
    """Offline stand-in for discord.http.HTTPClient."""

    def __init__(self, pages_by_channel: dict[int, list[dict]], channels: list[dict] | None = None) -> None:
        self.pages_by_channel = {cid: sorted(msgs, key=lambda m: int(m["id"])) for cid, msgs in pages_by_channel.items()}
        self.channels = channels or [{"id": str(cid), "type": 0, "name": f"ch-{cid}"} for cid in pages_by_channel]
        self.logs_calls = 0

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
        msgs = [m for m in self.pages_by_channel.get(int(channel_id), []) if int(m["id"]) > int(after)]
        return msgs[:limit]


def test_apply_member_message_backfill_is_idempotent_all_time_only_and_isolated(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        applied = store.apply_member_message_backfill(1, 7, (100, 110), {10: 3, 20: 2})
        assert applied is True
        again = store.apply_member_message_backfill(1, 7, (100, 110), {10: 3, 20: 2})
        assert again is False
        rows = {
            (int(r["user_id"]), str(r["metric"])): (int(r["weekly"]), int(r["all_time"]))
            for r in store._conn.execute(
                "SELECT user_id, metric, weekly, all_time FROM member_activity WHERE guild_id = 1"
            )
        }
        assert rows == {
            (10, "messages"): (0, 3),
            (20, "messages"): (0, 2),
        }
        assert store.member_message_spans(1, 7) == [(100, 110)]
        assert store._conn.execute("SELECT COUNT(*) AS n FROM channel_messages").fetchone()["n"] == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM active_members").fetchone()["n"] == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM backfill_span").fetchone()["n"] == 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM message_emoji_span").fetchone()["n"] == 0
    finally:
        store.close()


def test_overlapping_member_message_spans_merge(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        assert store.apply_member_message_backfill(1, 9, (10, 20), {}) is True
        assert store.apply_member_message_backfill(1, 9, (21, 30), {}) is True
        assert store.member_message_spans(1, 9) == [(10, 20), (21, 30)]
        assert store.apply_member_message_backfill(1, 9, (20, 25), {}) is True
        assert store.member_message_spans(1, 9) == [(10, 30)]
    finally:
        store.close()


def test_cli_dry_run_without_live_at_or_before_exits_2(tmp_path, capsys):
    db_path = tmp_path / "empty.sqlite3"
    code = backfill.main(["--dry-run", "--db", str(db_path)])
    assert code == 2
    assert not db_path.exists()
    err = capsys.readouterr().err
    assert "live_at" in err


def test_resolve_cutoff_prefers_override_and_reads_member_message_live_at(tmp_path):
    db_path = tmp_path / "stats.sqlite3"
    live_at = datetime(2026, 11, 27, 12, 0, tzinfo=LA)
    store = StatsStore(db_path)
    try:
        store.ensure_member_message_live_at(1, live_at)
    finally:
        store.close()

    assert backfill.resolve_cutoff(db_path, 1, None) == live_at
    override = backfill.resolve_cutoff(db_path, 1, "2026-11-26T10:00:00-08:00")
    assert override == datetime(2026, 11, 26, 10, 0, tzinfo=LA)
    assert backfill.resolve_cutoff(db_path, 999, None) is None


def test_tally_member_message_skips_bots_webhooks_system_cutoff_and_applies_cooldown():
    cutoff = datetime(2026, 11, 27, 12, 0, tzinfo=LA)
    base = cutoff - timedelta(minutes=10)
    tally = backfill.MemberMessageTally()
    counts: dict[int, int] = {}
    last_counted: dict[int, datetime] = {}

    # At/after cutoff -> skipped.
    assert backfill._tally_member_message(_msg(cutoff, 1), cutoff, tally, counts, last_counted) is False
    assert backfill._tally_member_message(_msg(cutoff + timedelta(seconds=1), 1), cutoff, tally, counts, last_counted) is False
    # Bot / webhook / system -> skipped.
    assert backfill._tally_member_message(_msg(base, 2, bot=True), cutoff, tally, counts, last_counted) is False
    assert backfill._tally_member_message(_msg(base, 3, webhook_id="99"), cutoff, tally, counts, last_counted) is False
    assert backfill._tally_member_message(_msg(base, 4, system=True), cutoff, tally, counts, last_counted) is False

    # Human burst at t, t+10s, t+31s, t+45s, t+61s -> 5 scanned, 3 counted.
    results = [
        backfill._tally_member_message(_msg(base + timedelta(seconds=s), 10, offset=i), cutoff, tally, counts, last_counted)
        for i, s in enumerate((0, 10, 31, 45, 61))
    ]
    assert results == [True, False, True, False, True]
    assert tally.messages_scanned == 5
    assert tally.messages_counted == 3
    assert tally.unique_users == {10}
    assert counts == {10: 3}


def test_walk_dry_run_writes_nothing_and_real_run_is_idempotent_with_per_channel_cooldown(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "stats.sqlite3"
    cutoff = datetime(2026, 11, 27, 12, 0, tzinfo=LA)
    base = datetime(2026, 11, 25, 10, 0, tzinfo=LA)

    store = StatsStore(db_path)
    try:
        store.ensure_member_message_live_at(1, cutoff)
    finally:
        store.close()

    # Channel 100: user 10 sends 5 msgs (3 counted after cooldown), plus bot/webhook/system/post-cutoff.
    # Channel 200: user 10 sends 1 msg at base+5s (counted because cooldown resets per channel).
    # Channel 300: empty channel -> empty finished gap still recorded with {}.
    ch100 = [
        _msg(base + timedelta(seconds=0), 10, offset=1),
        _msg(base + timedelta(seconds=10), 10, offset=2),
        _msg(base + timedelta(seconds=31), 10, offset=3),
        _msg(base + timedelta(seconds=45), 10, offset=4),
        _msg(base + timedelta(seconds=61), 10, offset=5),
        _msg(base + timedelta(seconds=70), 99, bot=True, offset=6),
        _msg(base + timedelta(seconds=75), 98, webhook_id="777", offset=7),
        _msg(base + timedelta(seconds=80), 97, system=True, offset=8),
        _msg(cutoff, 10, offset=9),
    ]
    ch200 = [
        _msg(base + timedelta(seconds=5), 10, offset=10),
        _msg(base + timedelta(seconds=10), 20, offset=11),
    ]
    fake_http = _FakeHTTP({100: ch100, 200: ch200, 300: []})

    async def no_sleep(_seconds):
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

    # 1. Dry run writes nothing.
    code = backfill.main(["--dry-run", "--db", str(db_path), "--guild-id", "1", "--since", "2026-11-23"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mode: dry-run" in out
    assert "messages scanned (human, pre-cutoff): 7" in out
    assert "messages counted after cooldown: 5" in out
    assert "unique users: 2" in out
    assert "channels walked: 3" in out

    check = StatsStore(db_path)
    try:
        assert check._conn.execute("SELECT COUNT(*) AS n FROM member_activity").fetchone()["n"] == 0
        assert check._conn.execute("SELECT COUNT(*) AS n FROM member_message_span").fetchone()["n"] == 0
    finally:
        check.close()

    # 2. Real run populates all_time only and records spans (including empty ch300).
    code = backfill.main(["--db", str(db_path), "--guild-id", "1", "--since", "2026-11-23"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mode: applied" in out
    assert "messages scanned (human, pre-cutoff): 7" in out
    assert "messages counted after cooldown: 5" in out

    check = StatsStore(db_path)
    try:
        rows = {
            (int(r["user_id"]), str(r["metric"])): (int(r["weekly"]), int(r["all_time"]))
            for r in check._conn.execute(
                "SELECT user_id, metric, weekly, all_time FROM member_activity WHERE guild_id = 1"
            )
        }
        assert rows == {
            (10, "messages"): (0, 4),  # 3 in ch100 + 1 in ch200
            (20, "messages"): (0, 1),  # 1 in ch200
        }
        assert len(check.member_message_spans(1, 100)) == 1
        assert len(check.member_message_spans(1, 200)) == 1
        assert len(check.member_message_spans(1, 300)) == 1
        # Secret content never written to DB.
        assert b"secret message text" not in db_path.read_bytes()
    finally:
        check.close()

    # 3. Second real run over the exact same window is a complete no-op.
    calls_before = fake_http.logs_calls
    code = backfill.main(["--db", str(db_path), "--guild-id", "1", "--since", "2026-11-23"])
    assert code == 0
    out = capsys.readouterr().out
    assert "messages scanned (human, pre-cutoff): 0" in out
    assert "messages counted after cooldown: 0" in out
    assert fake_http.logs_calls == calls_before

    check = StatsStore(db_path)
    try:
        rows = {
            (int(r["user_id"]), str(r["metric"])): (int(r["weekly"]), int(r["all_time"]))
            for r in check._conn.execute(
                "SELECT user_id, metric, weekly, all_time FROM member_activity WHERE guild_id = 1"
            )
        }
        assert rows == {
            (10, "messages"): (0, 4),
            (20, "messages"): (0, 1),
        }
    finally:
        check.close()
