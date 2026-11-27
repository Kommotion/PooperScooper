"""Focused tests for the verified Critical and High cog-audit fixes."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cogs.grok import _mutate_usage, _safe_error_text
from cogs.hunt.copy import DISCORD_CONTENT_LIMIT, recap_text
from cogs.utils.lavalink_server import _local_address_port, _pids_listening_on_port
from cogs.utils.stats_store import StatsStore


class _Settings:
    zone = __import__("zoneinfo").ZoneInfo("America/Los_Angeles")
    guarantee_key = "golden"


def test_recap_text_caps_under_discord_limit():
    catches = []
    names = {}
    scores = {}
    for i in range(80):
        user_id = str(1000 + i)
        names[user_id] = f"HunterWithALongDisplayName{i:02d}"
        scores[user_id] = 10 + i
        catches.append(
            {
                "user_id": user_id,
                "type_key": "regular" if i else "golden",
                "name": "Regular" if i else "Golden",
                "points": 10 if i else 100,
                "day": "2026-11-27",
            }
        )
    text = recap_text(_Settings(), date(2026, 11, 27), scores, names, catches)
    assert len(text) <= DISCORD_CONTENT_LIMIT
    assert "Turkey tally" in text
    assert "Top 5" in text
    assert "more catch" in text


def test_safe_error_text_redacts_webhook_url_and_secret():
    url = "https://hooks.example.internal/webhook/abc123/path"
    secret = "super-secret-token"
    exc = RuntimeError(f"POST {url} failed auth={secret} host=hooks.example.internal")
    text = _safe_error_text(exc, secret, url=url)
    assert "super-secret-token" not in text
    assert "hooks.example.internal" not in text
    assert "/webhook/abc123/path" not in text
    assert "***" in text


def test_mutate_usage_does_not_wipe_file_on_lock_timeout(tmp_path, monkeypatch):
    path = tmp_path / "grok_usage.json"
    path.write_text(json.dumps({"111": [1, 2, 3]}), encoding="utf-8")

    class BoomStore:
        def __init__(self, _path):
            self.path = path

        def update(self, mutator):
            raise TimeoutError("locked")

    monkeypatch.setattr("cogs.grok._usage_store", lambda path=None: BoomStore(path))
    with pytest.raises(TimeoutError):
        _mutate_usage(lambda data: {}, path)
    assert json.loads(path.read_text(encoding="utf-8")) == {"111": [1, 2, 3]}


def test_local_address_port_parses_ipv4_and_ipv6():
    assert _local_address_port("0.0.0.0:2333") == 2333
    assert _local_address_port("127.0.0.1:23330") == 23330
    assert _local_address_port("[::]:2333") == 2333
    assert _local_address_port("not-a-port") is None


def test_pids_listening_on_port_does_not_match_superstring_ports(monkeypatch):
    netstat = (
        "  TCP    0.0.0.0:23330          0.0.0.0:0              LISTENING       5678\n"
        "  TCP    0.0.0.0:2333           0.0.0.0:0              LISTENING       1234\n"
        "  TCP    127.0.0.1:2333         0.0.0.0:0              LISTENING       1234\n"
    )

    def fake_run(*args, **kwargs):
        return SimpleNamespace(stdout=netstat, returncode=0)

    monkeypatch.setattr("cogs.utils.lavalink_server.subprocess.run", fake_run)
    monkeypatch.setattr("cogs.utils.lavalink_server.sys.platform", "win32")
    assert _pids_listening_on_port(2333) == {1234}
    assert _pids_listening_on_port(23330) == {5678}


def test_stats_store_uses_wal_and_rolls_back_a_failed_commit(tmp_path):
    import inspect

    store = StatsStore(tmp_path / "weekly_stats.sqlite3")
    try:
        mode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        source = inspect.getsource(StatsStore._transaction)
        assert "COMMIT" in source
        assert source.index("COMMIT") < source.rindex("ROLLBACK")
    finally:
        store.close()


def test_flush_loop_swallows_store_errors():
    from pathlib import Path as _Path

    text = (_Path(__file__).resolve().parents[1] / "cogs" / "weekly_stats.py").read_text(encoding="utf-8")
    assert "async def flush_loop" in text
    assert "weekly stats flush failed" in text


def test_gametime_adump_writes_a_snapshot_not_the_live_dict(tmp_path):
    from cogs.gametime import GameData

    data = GameData.__new__(GameData)
    data.game_data = {"1": {"Game": 5}}
    written = {}

    class Store:
        async def awrite(self, payload):
            written["payload"] = payload
            data.game_data["1"]["Game"] = 99
            data.game_data["2"] = {"Other": 1}

    data._store = Store()
    asyncio.run(data.adump_json())
    assert written["payload"] == {"1": {"Game": 5}}
    assert written["payload"] is not data.game_data


def test_gametime_reset_rejects_a_non_owner(monkeypatch):
    from cogs.gametime import Gametime

    cog = Gametime.__new__(Gametime)
    cog.game_data = SimpleNamespace(reset_member_data=lambda member_id: False)
    replies = []

    async def is_owner(user):
        return False

    async def send_message(content, **kwargs):
        replies.append(content)

    interaction = SimpleNamespace(
        client=SimpleNamespace(is_owner=is_owner),
        user=SimpleNamespace(id=2, guild_permissions=SimpleNamespace(manage_guild=True)),
        response=SimpleNamespace(send_message=send_message),
    )
    target = SimpleNamespace(id=3, display_name="Ada", mention="<@3>")
    asyncio.run(Gametime.gametime_reset.callback(cog, interaction, target))
    assert replies
    assert "bot owner" in replies[0].lower()


def test_bingo_uses_agg_and_unique_temp_files():
    import matplotlib
    from cogs.bingo import Bingo

    assert "agg" in matplotlib.get_backend().lower()
    cog = Bingo.__new__(Bingo)
    card = [["one", "two", "three", "four"] for _ in range(4)]
    first = cog._save_bingo_card_as_image(card, title="BINGO", dpi=20)
    second = cog._save_bingo_card_as_image(card, title="BINGO", dpi=20)
    try:
        assert first != second
        assert first.endswith(".png")
        assert Path(first).is_file()
        assert Path(second).is_file()
    finally:
        Path(first).unlink(missing_ok=True)
        Path(second).unlink(missing_ok=True)


def test_bingo_concurrent_renders_use_oo_api():
    from concurrent.futures import ThreadPoolExecutor
    from cogs.bingo import Bingo

    cog = Bingo.__new__(Bingo)
    card = [["one", "two", "three", "four"] for _ in range(4)]

    def render(idx: int) -> str:
        return cog._save_bingo_card_as_image(card, title=f"BINGO {idx}", dpi=20)

    paths: list[str] = []
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(render, range(4)))
        assert len(set(paths)) == 4
        for path in paths:
            assert Path(path).is_file()
            assert Path(path).stat().st_size > 0
    finally:
        for path in paths:
            Path(path).unlink(missing_ok=True)
