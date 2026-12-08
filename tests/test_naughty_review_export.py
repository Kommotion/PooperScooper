"""Tests for scripts/naughty_review_export.py (strictly offline, no network)."""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cogs.grok import MENACE_ROLE_IDS
from cogs.naughtylist import MTS_GUILD_ID, NAUGHTY_START_AT
from cogs.utils.stats_schedule import LA

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "naughty_review_export.py"
_SPEC = importlib.util.spec_from_file_location("naughty_review_export", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
nre = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(nre)

FAKE_TOKEN = "fake-bot-token-do-not-leak"


class FakeResponse:
    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._raw = (
            body.encode("utf-8")
            if isinstance(body, str)
            else json.dumps(body).encode("utf-8")
        )
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status


class FakeOpener:
    def __init__(self, routes: dict[tuple[str, tuple[tuple[str, str], ...]], list[FakeResponse]] | None = None) -> None:
        self.routes: dict[tuple[str, tuple[tuple[str, str], ...]], list[FakeResponse]] = routes or {}
        self.requests: list[tuple[str, str, dict[str, str], dict[str, str]]] = []

    def add(
        self,
        path: str,
        body: Any,
        *,
        params: dict[str, str] | None = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        key = (path, tuple(sorted((params or {}).items())))
        self.routes.setdefault(key, []).append(FakeResponse(status, body, headers))

    def __call__(self, request: Any, timeout: int = 30) -> FakeResponse:
        parsed = urllib.parse.urlparse(request.full_url)
        path = parsed.path
        if path.startswith("/api/v10"):
            path = path[len("/api/v10") :]
        query = urllib.parse.parse_qs(parsed.query)
        flat_params = tuple(sorted((k, v[0]) for k, v in query.items()))
        req_headers = {k: v for k, v in request.header_items()}
        self.requests.append((request.get_method(), path, dict(flat_params), req_headers))

        key = (path, flat_params)
        queue = self.routes.get(key)
        if not queue:
            return FakeResponse(404, {"message": "Not Found"})
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]


def _make_db(db_path: Path, guild_id: int, enabled_at_iso: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE naughty_state (guild_id INTEGER PRIMARY KEY, enabled_at TEXT)"
        )
        conn.execute(
            "INSERT INTO naughty_state (guild_id, enabled_at) VALUES (?, ?)",
            (guild_id, enabled_at_iso),
        )
        conn.commit()
    finally:
        conn.close()


def _assert_all_gets_and_no_token(opener: FakeOpener, capsys: Any) -> tuple[str, str]:
    for method, _path, _params, _headers in opener.requests:
        assert method == "GET"
    captured = capsys.readouterr()
    assert FAKE_TOKEN not in captured.out
    assert FAKE_TOKEN not in captured.err
    assert "Authorization" not in captured.out
    assert "Authorization" not in captured.err
    return captured.out, captured.err


def test_snowflake_and_start_computation(tmp_path: Path, capsys: Any) -> None:
    dt = datetime(2026, 12, 10, 12, 0, tzinfo=LA)
    expected_sf = (int(dt.timestamp() * 1000) - 1420070400000) << 22
    assert nre.datetime_to_snowflake(dt) == expected_sf

    # Fallback when DB does not exist
    missing_db = tmp_path / "missing.sqlite3"
    assert nre.read_enabled_at(missing_db, MTS_GUILD_ID) == NAUGHTY_START_AT

    # DB with enabled_at
    db_path = tmp_path / "naughty.sqlite3"
    enabled_at = datetime(2026, 12, 6, 10, 0, tzinfo=LA)
    _make_db(db_path, MTS_GUILD_ID, enabled_at.isoformat())
    assert nre.read_enabled_at(db_path, MTS_GUILD_ID) == enabled_at

    # --since before enabled_at is clamped to enabled_at; naive --since treated as PT
    opener = FakeOpener()
    opener.add(f"/guilds/{MTS_GUILD_ID}/channels", [])
    opener.add(f"/guilds/{MTS_GUILD_ID}/threads/active", {"threads": []})
    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=lambda _s: None)
    now = datetime(2026, 12, 12, 15, 0, tzinfo=LA)

    rc = nre.main(
        ["--db", str(db_path), "--since", "2026-12-01T08:00:00"],
        rest=rest,
        now=now,
    )
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)
    assert data["start"] == enabled_at.isoformat()
    assert data["enabled_at"] == enabled_at.isoformat()
    assert data["end"] == now.isoformat()

    # --days 3 from 2026-12-12T15:00 -> 2026-12-09T15:00 (> enabled_at)
    rc = nre.main(["--db", str(db_path), "--days", "3"], rest=rest, now=now)
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)
    assert data["start"] == (now - timedelta(days=3)).isoformat()


def test_channel_selection_and_403_skip(tmp_path: Path, capsys: Any) -> None:
    db_path = tmp_path / "naughty.sqlite3"
    _make_db(db_path, MTS_GUILD_ID, "2026-12-05T10:00:00-08:00")
    now = datetime(2026, 12, 10, 12, 0, tzinfo=LA)
    start_sf = str(nre.datetime_to_snowflake(datetime(2026, 12, 5, 10, 0, tzinfo=LA)))

    opener = FakeOpener()
    opener.add(
        f"/guilds/{MTS_GUILD_ID}/channels",
        [
            {"id": "10", "name": "cat", "type": 4},
            {"id": "20", "name": "general", "type": 0},
            {"id": "30", "name": "news", "type": 5},
            {"id": "40", "name": "voice", "type": 2},
            {"id": "50", "name": "stage", "type": 13},
            {"id": "60", "name": "forum", "type": 15},
            {"id": "70", "name": "secret", "type": 0},
        ],
    )
    opener.add(
        f"/guilds/{MTS_GUILD_ID}/threads/active",
        {
            "threads": [
                {"id": "80", "name": "forum-thread", "type": 11, "parent_id": "60"},
                {"id": "90", "name": "orphan-thread", "type": 11, "parent_id": "999"},
            ]
        },
    )
    for cid in ("20", "30", "40", "50", "80"):
        opener.add(f"/channels/{cid}/messages", [], params={"limit": "100", "after": start_sf})
    opener.add(
        "/channels/70/messages",
        {"message": "Missing Access"},
        params={"limit": "100", "after": start_sf},
        status=403,
    )

    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=lambda _s: None)
    rc = nre.main(["--db", str(db_path)], rest=rest, now=now)
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)

    by_id = {c["id"]: c for c in data["channels"]}
    assert set(by_id.keys()) == {"20", "30", "40", "50", "70", "80"}
    assert by_id["70"]["status"] == "forbidden"
    for cid in ("20", "30", "40", "50", "80"):
        assert by_id[cid]["status"] == "ok"


def test_filtering_and_member_lookup_cache(tmp_path: Path, capsys: Any) -> None:
    db_path = tmp_path / "naughty.sqlite3"
    enabled_at = datetime(2026, 12, 5, 10, 0, tzinfo=LA)
    _make_db(db_path, MTS_GUILD_ID, enabled_at.isoformat())
    now = datetime(2026, 12, 10, 12, 0, tzinfo=LA)
    start_sf = str(nre.datetime_to_snowflake(enabled_at))

    role_list = sorted(MENACE_ROLE_IDS)
    assert len(role_list) == 4

    opener = FakeOpener()
    opener.add(f"/guilds/{MTS_GUILD_ID}/channels", [{"id": "100", "name": "general", "type": 0}])
    opener.add(f"/guilds/{MTS_GUILD_ID}/threads/active", {"threads": []})

    messages = [
        # Bot -> skipped, no member lookup
        {
            "id": "1001",
            "type": 0,
            "content": "bot msg",
            "timestamp": "2026-12-06T12:00:00-08:00",
            "author": {"id": "900", "username": "mybot", "bot": True},
        },
        # Webhook -> skipped
        {
            "id": "1002",
            "type": 0,
            "webhook_id": "777",
            "content": "hook msg",
            "timestamp": "2026-12-06T12:01:00-08:00",
            "author": {"id": "901", "username": "hook"},
        },
        # Non-default/reply type -> skipped
        {
            "id": "1003",
            "type": 7,
            "content": "joined",
            "timestamp": "2026-12-06T12:02:00-08:00",
            "author": {"id": "1", "username": "u1"},
        },
        # Empty content -> skipped
        {
            "id": "1004",
            "type": 0,
            "content": "   ",
            "timestamp": "2026-12-06T12:03:00-08:00",
            "author": {"id": "1", "username": "u1"},
        },
        # Before start -> dropped
        {
            "id": "1005",
            "type": 0,
            "content": "too early",
            "timestamp": "2026-12-05T09:59:00-08:00",
            "author": {"id": "1", "username": "u1"},
        },
        # Non-menace author -> skipped
        {
            "id": "1006",
            "type": 0,
            "content": "normie",
            "timestamp": "2026-12-06T12:04:00-08:00",
            "author": {"id": "2", "username": "u2"},
        },
        # Author who left guild (404) -> skipped
        {
            "id": "1007",
            "type": 0,
            "content": "left",
            "timestamp": "2026-12-06T12:05:00-08:00",
            "author": {"id": "3", "username": "u3"},
        },
        # 4 menace authors (one per role ID), plus repeat of author 10 to test cache
        {
            "id": "1008",
            "type": 0,
            "content": "msg r0",
            "timestamp": "2026-12-06T12:06:00-08:00",
            "author": {"id": "10", "username": "u10", "global_name": "G10"},
        },
        {
            "id": "1009",
            "type": 19,
            "content": "reply r0",
            "timestamp": "2026-12-06T12:07:00-08:00",
            "author": {"id": "10", "username": "u10", "global_name": "G10"},
        },
        {
            "id": "1010",
            "type": 0,
            "content": "msg r1",
            "timestamp": "2026-12-06T12:08:00-08:00",
            "author": {"id": "11", "username": "u11", "global_name": "G11"},
        },
        {
            "id": "1011",
            "type": 0,
            "content": "msg r2",
            "timestamp": "2026-12-06T12:09:00-08:00",
            "author": {"id": "12", "username": "u12"},
        },
        {
            "id": "1012",
            "type": 0,
            "content": "msg r3",
            "timestamp": "2026-12-06T12:10:00-08:00",
            "author": {"id": "13", "username": "u13"},
        },
        # After end -> dropped
        {
            "id": "1013",
            "type": 0,
            "content": "future",
            "timestamp": "2026-12-10T12:01:00-08:00",
            "author": {"id": "10", "username": "u10"},
        },
    ]
    opener.add("/channels/100/messages", messages, params={"limit": "100", "after": start_sf})

    opener.add(f"/guilds/{MTS_GUILD_ID}/members/2", {"roles": ["999999"], "user": {"id": "2", "username": "u2"}})
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/3", {"message": "Unknown Member"}, status=404)
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/10", {"nick": "Nick10", "roles": [str(role_list[0])], "user": {"id": "10", "username": "u10", "global_name": "G10"}})
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/11", {"roles": [str(role_list[1])], "user": {"id": "11", "username": "u11", "global_name": "G11"}})
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/12", {"roles": [str(role_list[2])], "user": {"id": "12", "username": "u12"}})
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/13", {"roles": [str(role_list[3])], "user": {"id": "13", "username": "u13"}})

    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=lambda _s: None)
    rc = nre.main(["--db", str(db_path)], rest=rest, now=now)
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)

    assert [m["id"] for m in data["messages"]] == ["1008", "1009", "1010", "1011", "1012"]
    assert [m["author"] for m in data["messages"]] == ["Nick10", "Nick10", "G11", "u12", "u13"]

    member_lookups = [p for _m, p, _q, _h in opener.requests if "/members/" in p]
    assert "/guilds/{}/members/900".format(MTS_GUILD_ID) not in member_lookups
    assert member_lookups.count(f"/guilds/{MTS_GUILD_ID}/members/10") == 1


def test_pagination_and_truncation(tmp_path: Path, capsys: Any) -> None:
    db_path = tmp_path / "naughty.sqlite3"
    enabled_at = datetime(2026, 12, 5, 10, 0, tzinfo=LA)
    _make_db(db_path, MTS_GUILD_ID, enabled_at.isoformat())
    now = datetime(2026, 12, 10, 12, 0, tzinfo=LA)
    start_sf = str(nre.datetime_to_snowflake(enabled_at))

    # Page 1: 100 messages returned newest-first (ids 199 down to 100)
    page1 = [
        {
            "id": str(i),
            "type": 0,
            "content": f"m{i}",
            "timestamp": (datetime(2026, 12, 6, 10, 0, tzinfo=LA) + timedelta(seconds=i)).isoformat(),
            "author": {"id": "10", "username": "u10"},
        }
        for i in range(199, 99, -1)
    ]
    # Page 2: 2 messages returned newest-first (ids 201, 200)
    page2 = [
        {
            "id": "201",
            "type": 0,
            "content": "m201",
            "timestamp": "2026-12-06T11:00:01-08:00",
            "author": {"id": "10", "username": "u10"},
        },
        {
            "id": "200",
            "type": 0,
            "content": "m200",
            "timestamp": "2026-12-06T11:00:00-08:00",
            "author": {"id": "10", "username": "u10"},
        },
    ]

    role_id = str(next(iter(MENACE_ROLE_IDS)))
    opener = FakeOpener()
    opener.add(f"/guilds/{MTS_GUILD_ID}/channels", [{"id": "100", "name": "general", "type": 0}])
    opener.add(f"/guilds/{MTS_GUILD_ID}/threads/active", {"threads": []})
    opener.add("/channels/100/messages", page1, params={"limit": "100", "after": start_sf})
    opener.add("/channels/100/messages", page2, params={"limit": "100", "after": "199"})
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/10", {"roles": [role_id], "user": {"id": "10", "username": "u10"}})

    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=lambda _s: None)
    rc = nre.main(["--db", str(db_path)], rest=rest, now=now)
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)
    assert len(data["messages"]) == 102
    assert data["messages"][0]["id"] == "100"
    assert data["messages"][-1]["id"] == "201"
    assert data["channels"][0]["status"] == "ok"

    # Truncation with --max-messages-per-channel 50
    rc = nre.main(["--db", str(db_path), "--max-messages-per-channel", "50"], rest=rest, now=now)
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)
    assert data["channels"][0]["status"] == "truncated"
    assert len(data["messages"]) == 50


def test_output_shape_and_counts_only(tmp_path: Path, capsys: Any) -> None:
    db_path = tmp_path / "naughty.sqlite3"
    enabled_at = datetime(2026, 12, 5, 10, 0, tzinfo=LA)
    _make_db(db_path, MTS_GUILD_ID, enabled_at.isoformat())
    now = datetime(2026, 12, 10, 12, 0, tzinfo=LA)
    start_sf = str(nre.datetime_to_snowflake(enabled_at))
    role_id = str(next(iter(MENACE_ROLE_IDS)))

    opener = FakeOpener()
    opener.add(f"/guilds/{MTS_GUILD_ID}/channels", [{"id": "100", "name": "general", "type": 0}])
    opener.add(f"/guilds/{MTS_GUILD_ID}/threads/active", {"threads": []})
    opener.add(
        "/channels/100/messages",
        [
            {
                "id": "555",
                "type": 0,
                "content": "secret naughty text",
                "timestamp": "2026-12-07T02:00:00+00:00",
                "author": {"id": "42", "username": "u42"},
            }
        ],
        params={"limit": "100", "after": start_sf},
    )
    opener.add(f"/guilds/{MTS_GUILD_ID}/members/42", {"roles": [role_id], "user": {"id": "42", "username": "u42"}})

    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=lambda _s: None)
    rc = nre.main(["--db", str(db_path)], rest=rest, now=now)
    assert rc == 0
    out, _ = _assert_all_gets_and_no_token(opener, capsys)
    data = json.loads(out)

    assert set(data.keys()) == {"guild_id", "start", "end", "enabled_at", "channels", "messages"}
    msg = data["messages"][0]
    assert set(msg.keys()) == {
        "id",
        "author_id",
        "author",
        "channel_id",
        "channel",
        "timestamp_pt",
        "content",
        "jump_url",
    }
    assert isinstance(msg["id"], str)
    assert isinstance(msg["author_id"], str)
    assert isinstance(msg["channel_id"], str)
    assert msg["timestamp_pt"].endswith(("-08:00", "-07:00"))
    assert msg["jump_url"] == f"https://discord.com/channels/{MTS_GUILD_ID}/100/555"

    # --counts-only
    rc = nre.main(["--db", str(db_path), "--counts-only"], rest=rest, now=now)
    assert rc == 0
    out, err = _assert_all_gets_and_no_token(opener, capsys)
    assert "secret naughty text" not in out
    assert "secret naughty text" not in err
    counts = json.loads(out)
    assert counts["messages"] == []
    assert counts["eligible_authors"] == 1
    assert counts["messages_included"] == 1
    assert counts["channels"][0]["included"] == 1


def test_rate_limit_retries_and_errors(tmp_path: Path, capsys: Any) -> None:
    sleeps: list[float] = []
    opener = FakeOpener()
    opener.add(
        f"/guilds/{MTS_GUILD_ID}/channels",
        {"retry_after": 1.25},
        status=429,
    )
    opener.add(
        f"/guilds/{MTS_GUILD_ID}/channels",
        {"message": "Server Error"},
        status=500,
    )
    opener.add(
        f"/guilds/{MTS_GUILD_ID}/channels",
        [],
        status=200,
        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "0.5"},
    )
    opener.add(f"/guilds/{MTS_GUILD_ID}/threads/active", {"threads": []})

    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=sleeps.append)
    rc = nre.main(["--db", str(tmp_path / "missing.sqlite3")], rest=rest, now=datetime(2026, 12, 10, tzinfo=LA))
    assert rc == 0
    _assert_all_gets_and_no_token(opener, capsys)
    assert 1.25 in sleeps
    assert 0.5 in sleeps

    # 401 -> nonzero exit with no token in stderr
    err_opener = FakeOpener()
    err_opener.add(f"/guilds/{MTS_GUILD_ID}/channels", {"message": "Unauthorized"}, status=401)
    err_rest = nre.DiscordRest(FAKE_TOKEN, opener=err_opener, sleep=lambda _s: None)
    rc = nre.main(["--db", str(tmp_path / "missing.sqlite3")], rest=err_rest, now=datetime(2026, 12, 10, tzinfo=LA))
    assert rc == 1
    _out, err = _assert_all_gets_and_no_token(err_opener, capsys)
    assert "401" in err

    # Bad arguments -> exit code 2
    assert nre.main(["--days", "0"], rest=rest) == 2
    assert nre.main(["--since", "not-a-date"], rest=rest) == 2
    capsys.readouterr()


def test_nothing_written_to_disk(tmp_path: Path, capsys: Any) -> None:
    opener = FakeOpener()
    opener.add(f"/guilds/{MTS_GUILD_ID}/channels", [])
    opener.add(f"/guilds/{MTS_GUILD_ID}/threads/active", {"threads": []})
    rest = nre.DiscordRest(FAKE_TOKEN, opener=opener, sleep=lambda _s: None)

    before = list(tmp_path.iterdir())
    rc = nre.main(["--db", str(tmp_path / "absent.sqlite3")], rest=rest, now=datetime(2026, 12, 10, tzinfo=LA))
    assert rc == 0
    _assert_all_gets_and_no_token(opener, capsys)
    assert list(tmp_path.iterdir()) == before

    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert ".write_text" not in source
    assert ".write_bytes" not in source
    assert not re.search(r"""open\([^)]*['"][wa]""", source)
