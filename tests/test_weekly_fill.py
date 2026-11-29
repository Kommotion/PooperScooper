"""Tests for pre-live_at weekly fill (messages, reactions, store, close_week, privacy). Offline."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from discord.utils import time_snowflake

from cogs.utils.stats_schedule import LA
from cogs.utils.stats_store import StatsStore

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


msg_backfill = _load_script("backfill_member_messages", ROOT / "scripts" / "backfill_member_messages.py")
rxn_backfill = _load_script("backfill_member_reactions", ROOT / "scripts" / "backfill_member_reactions.py")

LIVE_AT = datetime(2026, 11, 28, 13, 19, 12, 42354, tzinfo=LA)
WEEK_START = date(2026, 11, 23)


def _msg(
    when: datetime,
    user_id: int,
    *,
    bot: bool = False,
    system: bool = False,
    webhook_id: str | None = None,
    offset: int = 0,
) -> dict:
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
        "content": "secret message text",
    }
    if webhook_id is not None:
        payload["webhook_id"] = webhook_id
    return payload


class _FakeHTTP:
    def __init__(self, pages_by_channel: dict[int, list[dict]]) -> None:
        self.pages_by_channel = {
            cid: sorted(msgs, key=lambda m: int(m["id"])) for cid, msgs in pages_by_channel.items()
        }
        self.channels = [{"id": str(cid), "type": 0, "name": f"ch-{cid}"} for cid in pages_by_channel]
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


def _patch_msg_env(monkeypatch, fake_http: _FakeHTTP) -> None:
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(msg_backfill.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(msg_backfill, "_backup_db", lambda _p: None)

    import scripts.backfill_weekly_stats as bws

    monkeypatch.setattr(bws.asyncio, "sleep", no_sleep)

    import cogs.utils.config as cfg_mod

    monkeypatch.setattr(
        cfg_mod,
        "load_config",
        lambda: SimpleNamespace(token=SimpleNamespace(get_secret_value=lambda: "fake-token")),
    )
    monkeypatch.setattr(msg_backfill.discord.http, "HTTPClient", lambda *_a, **_kw: fake_http)


def _member_rows(store: StatsStore, guild_id: int, metric: str) -> dict[int, tuple[int, int]]:
    rows = store._conn.execute(
        "SELECT user_id, weekly, all_time FROM member_activity WHERE guild_id = ? AND metric = ?",
        (guild_id, metric),
    ).fetchall()
    return {int(r["user_id"]): (int(r["weekly"]), int(r["all_time"])) for r in rows}


def test_weekly_fill_messages_window_cooldown_bots_idempotent_and_dry_run(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "weekly_stats.sqlite3"
    seed = StatsStore(db_path)
    try:
        seed.ensure_member_message_live_at(1, LIVE_AT)
        # Pre-existing all_time count from all-time backfill; weekly starts at 0.
        seed.apply_member_message_backfill(1, 100, (1, 2), {10: 5})
    finally:
        seed.close()

    in_window = datetime(2026, 11, 24, 12, 0, tzinfo=LA)
    before_window = datetime(2026, 11, 22, 23, 59, tzinfo=LA)
    after_live = LIVE_AT + timedelta(minutes=1)

    ch100 = [
        _msg(before_window, 10, offset=1),  # before Monday 00:00 -> ignored
        _msg(in_window, 10, offset=2),  # counted (1)
        _msg(in_window + timedelta(seconds=10), 10, offset=3),  # within 30s cooldown -> skipped
        _msg(in_window + timedelta(seconds=31), 10, offset=4),  # after cooldown -> counted (2)
        _msg(in_window + timedelta(seconds=5), 99, bot=True, offset=5),  # bot -> skipped
        _msg(in_window + timedelta(seconds=6), 98, system=True, offset=6),  # system -> skipped
        _msg(in_window + timedelta(seconds=7), 97, webhook_id="555", offset=7),  # webhook -> skipped
        _msg(after_live, 10, offset=8),  # >= live_at -> ignored
    ]
    ch200 = [
        _msg(in_window + timedelta(seconds=1), 20, offset=9),  # counted (1)
    ]
    fake_http = _FakeHTTP({100: ch100, 200: ch200})
    _patch_msg_env(monkeypatch, fake_http)

    # 1. Dry-run writes nothing.
    code = msg_backfill.main(["--weekly-fill", "--dry-run", "--db", str(db_path), "--guild-id", "1"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mode: dry-run" in out
    assert "channels filled: 2" in out
    assert "channels skipped (already filled): 0" in out
    assert "users: 2" in out
    assert "total added to weekly: 3" in out

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "messages") == {10: (0, 5)}
        assert check.member_weekly_filled_channels(1, WEEK_START, "messages") == set()
        assert check.member_message_spans(1, 100) == [(1, 2)]
    finally:
        check.close()

    # 2. Real run adds only to weekly; all_time and member_message_span unchanged.
    code = msg_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"])
    assert code == 0
    out = capsys.readouterr().out
    assert "mode: applied" in out
    assert "channels filled: 2" in out
    assert "channels skipped (already filled): 0" in out
    assert "users: 2" in out
    assert "total added to weekly: 3" in out

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "messages") == {10: (2, 5), 20: (1, 0)}
        assert check.member_weekly_filled_channels(1, WEEK_START, "messages") == {100, 200}
        assert check.member_message_spans(1, 100) == [(1, 2)]
        assert check.member_message_spans(1, 200) == []
    finally:
        check.close()

    # 3. Rerun adds 0 and skips already-filled channels without calling logs_from.
    calls_before = fake_http.logs_calls
    code = msg_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"])
    assert code == 0
    out = capsys.readouterr().out
    assert "channels filled: 0" in out
    assert "channels skipped (already filled): 2" in out
    assert "total added to weekly: 0" in out
    assert fake_http.logs_calls == calls_before

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "messages") == {10: (2, 5), 20: (1, 0)}
    finally:
        check.close()


def test_weekly_fill_noop_when_live_at_outside_current_open_week(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "weekly_stats.sqlite3"
    seed = StatsStore(db_path)
    try:
        seed.ensure_member_message_live_at(1, LIVE_AT)
        seed.ensure_member_reaction_live_at(1, LIVE_AT)
        seed.close_week(1, WEEK_START, datetime(2026, 11, 29, 21, 0, tzinfo=LA))
    finally:
        seed.close()

    fake_http = _FakeHTTP({100: [_msg(datetime(2026, 11, 24, 12, 0, tzinfo=LA), 10)]})
    _patch_msg_env(monkeypatch, fake_http)

    assert msg_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0
    msg_out = capsys.readouterr().out
    assert "not in the current open week" in msg_out
    assert fake_http.logs_calls == 0

    assert rxn_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0
    rxn_out = capsys.readouterr().out
    assert "not in the current open week" in rxn_out


def test_weekly_fill_reactions_counts_in_window_credits_only_and_idempotent(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "weekly_stats.sqlite3"
    seed = StatsStore(db_path)
    try:
        seed.ensure_member_reaction_live_at(1, LIVE_AT)
        in_win_1 = time_snowflake(datetime(2026, 11, 24, 10, 0, tzinfo=LA), high=False)
        in_win_2 = time_snowflake(datetime(2026, 11, 25, 15, 0, tzinfo=LA), high=False)
        old_msg = time_snowflake(datetime(2026, 11, 20, 12, 0, tzinfo=LA), high=False)
        after_live = time_snowflake(LIVE_AT + timedelta(seconds=1), high=False)

        seed.apply_member_reaction_pair(1, 100, in_win_1, "🔥", 0, [10, 20])
        seed.apply_member_reaction_pair(1, 100, in_win_2, "👍", 0, [10])
        seed.apply_member_reaction_pair(1, 100, old_msg, "🔥", 0, [10, 30])
        seed.apply_member_reaction_pair(1, 200, after_live, "🔥", 0, [40])  # >= live_at -> ignored
    finally:
        seed.close()

    monkeypatch.setattr(rxn_backfill, "_backup_db", lambda _p: None)

    # 1. Dry-run writes nothing.
    assert rxn_backfill.main(["--weekly-fill", "--dry-run", "--db", str(db_path), "--guild-id", "1"]) == 0
    out = capsys.readouterr().out
    assert "mode: dry-run" in out
    assert "channels filled: 1" in out
    assert "users: 2" in out
    assert "total added to weekly: 3" in out

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "reactions") == {10: (0, 3), 20: (0, 1), 30: (0, 1), 40: (0, 1)}
        assert check.member_weekly_filled_channels(1, WEEK_START, "reactions") == set()
    finally:
        check.close()

    # 2. Real run adds in-window credits to weekly only.
    assert rxn_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0
    out = capsys.readouterr().out
    assert "mode: applied" in out
    assert "channels filled: 1" in out
    assert "channels skipped (already filled): 0" in out
    assert "total added to weekly: 3" in out

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "reactions") == {10: (2, 3), 20: (1, 1), 30: (0, 1), 40: (0, 1)}
        assert check.member_weekly_filled_channels(1, WEEK_START, "reactions") == {100}
    finally:
        check.close()

    # 3. Rerun adds 0.
    assert rxn_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0
    out = capsys.readouterr().out
    assert "channels filled: 0" in out
    assert "channels skipped (already filled): 1" in out
    assert "total added to weekly: 0" in out

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "reactions") == {10: (2, 3), 20: (1, 1), 30: (0, 1), 40: (0, 1)}
    finally:
        check.close()


def test_close_week_clears_old_member_weekly_fill_rows(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        store.apply_member_weekly_fill(1, WEEK_START, "messages", 100, {10: 2})
        store.apply_member_weekly_fill(1, WEEK_START, "reactions", 100, {10: 1})
        next_week = WEEK_START + timedelta(days=7)
        store.apply_member_weekly_fill(1, next_week, "messages", 200, {20: 1})

        store.close_week(1, WEEK_START, datetime(2026, 11, 29, 21, 0, tzinfo=LA))

        assert store.member_weekly_filled_channels(1, WEEK_START, "messages") == set()
        assert store.member_weekly_filled_channels(1, WEEK_START, "reactions") == set()
        assert store.member_weekly_filled_channels(1, next_week, "messages") == {200}
    finally:
        store.close()


def test_member_weekly_fill_table_has_no_user_id_column(tmp_path):
    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        cols = [
            str(r["name"]).lower()
            for r in store._conn.execute("PRAGMA table_info(member_weekly_fill)").fetchall()
        ]
        assert cols == ["guild_id", "week_start", "kind", "channel_id"]
        assert all("user" not in col for col in cols)
    finally:
        store.close()


def test_weekly_fill_reactions_skips_live_created_credits(tmp_path, monkeypatch):
    db_path = tmp_path / "weekly_stats.sqlite3"
    in_win_msg = time_snowflake(datetime(2026, 11, 24, 10, 0, tzinfo=LA), high=False)
    after_live = LIVE_AT + timedelta(minutes=5)

    seed = StatsStore(db_path)
    try:
        seed.ensure_member_reaction_live_at(1, LIVE_AT)
        # User 10 reacts live after live_at on a message from earlier in the current week.
        seed.record_reaction(
            1, 10, "🔥", name="🔥", is_custom=False, when=after_live, message_id=in_win_msg, reaction_type=0
        )
        seed.flush()
        # Backfill then processes the same message/emoji with user 10 and user 20.
        added = seed.apply_member_reaction_pair(1, 100, in_win_msg, "🔥", 0, [10, 20])
        assert added == 1
        live_rows = {
            int(r["user_id"]): int(r["live"])
            for r in seed._conn.execute(
                "SELECT user_id, live FROM member_reaction_credit WHERE guild_id = 1"
            ).fetchall()
        }
        assert live_rows == {10: 1, 20: 0}
    finally:
        seed.close()

    monkeypatch.setattr(rxn_backfill, "_backup_db", lambda _p: None)
    assert rxn_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "reactions") == {10: (1, 1), 20: (1, 1)}
    finally:
        check.close()


def test_member_reaction_credit_migration_adds_live_zero_and_fill_counts_it(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy_credit.sqlite3"
    in_win_msg = time_snowflake(datetime(2026, 11, 24, 10, 0, tzinfo=LA), high=False)

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE member_reaction_credit (
                guild_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                emoji_key TEXT NOT NULL,
                reaction_type INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, message_id, emoji_key, reaction_type, user_id)
            );
            CREATE TABLE member_reaction_done (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                emoji_key TEXT NOT NULL,
                reaction_type INTEGER NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (guild_id, message_id, emoji_key, reaction_type)
            );
            CREATE TABLE member_reaction_meta (
                guild_id INTEGER PRIMARY KEY,
                live_at TEXT
            );
            CREATE TABLE member_activity (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                metric TEXT NOT NULL,
                weekly INTEGER NOT NULL DEFAULT 0,
                all_time INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, metric)
            );
            """
        )
        conn.execute(
            "INSERT INTO member_reaction_meta (guild_id, live_at) VALUES (1, ?)",
            (LIVE_AT.isoformat(),),
        )
        conn.execute(
            "INSERT INTO member_reaction_credit (guild_id, message_id, emoji_key, reaction_type, user_id) VALUES (1, ?, '🔥', 0, 10)",
            (in_win_msg,),
        )
        conn.execute(
            "INSERT INTO member_reaction_done (guild_id, channel_id, message_id, emoji_key, reaction_type, status) VALUES (1, 100, ?, '🔥', 0, 'ok')",
            (in_win_msg,),
        )
        conn.execute(
            "INSERT INTO member_activity (guild_id, user_id, metric, weekly, all_time) VALUES (1, 10, 'reactions', 0, 1)"
        )
        conn.commit()
    finally:
        conn.close()

    migrated = StatsStore(db_path)
    try:
        cols = {
            str(r["name"])
            for r in migrated._conn.execute("PRAGMA table_info(member_reaction_credit)").fetchall()
        }
        assert "live" in cols
        row = migrated._conn.execute(
            "SELECT live FROM member_reaction_credit WHERE guild_id = 1 AND user_id = 10"
        ).fetchone()
        assert int(row["live"]) == 0
    finally:
        migrated.close()

    monkeypatch.setattr(rxn_backfill, "_backup_db", lambda _p: None)
    assert rxn_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "reactions") == {10: (1, 1)}
    finally:
        check.close()


def test_weekly_fill_backfill_first_then_live_distinct_user_counts_only_backfill(tmp_path, monkeypatch):
    db_path = tmp_path / "weekly_stats.sqlite3"
    in_win_msg = time_snowflake(datetime(2026, 11, 24, 10, 0, tzinfo=LA), high=False)
    after_live = LIVE_AT + timedelta(minutes=5)

    seed = StatsStore(db_path)
    try:
        seed.ensure_member_reaction_live_at(1, LIVE_AT)
        # Backfill credits user 10 first (live=0, weekly=0, all_time=1).
        assert seed.apply_member_reaction_pair(1, 100, in_win_msg, "🔥", 0, [10]) == 1
        # User 20 reacts live afterwards on the same message (live=1, weekly=1, all_time=1).
        seed.record_reaction(
            1, 20, "🔥", name="🔥", is_custom=False, when=after_live, message_id=in_win_msg, reaction_type=0
        )
        seed.flush()
    finally:
        seed.close()

    monkeypatch.setattr(rxn_backfill, "_backup_db", lambda _p: None)
    assert rxn_backfill.main(["--weekly-fill", "--db", str(db_path), "--guild-id", "1"]) == 0

    check = StatsStore(db_path)
    try:
        assert _member_rows(check, 1, "reactions") == {10: (1, 1), 20: (1, 1)}
    finally:
        check.close()
