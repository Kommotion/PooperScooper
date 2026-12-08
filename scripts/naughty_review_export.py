"""Read-only Discord REST export for the weekly Pooper Claus naughty review.

This does not open a gateway, so it will not disconnect the live bot.
It is strictly GET-only and writes nothing to disk (no files, caches, or logs).
Exported JSON goes to stdout; counts-only diagnostics go to stderr.

Examples:
  python scripts/naughty_review_export.py
  python scripts/naughty_review_export.py --days 14 --counts-only
  python scripts/naughty_review_export.py --since 2026-12-05T10:00:00-08:00
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cogs.grok import MENACE_ROLE_IDS
from cogs.naughtylist import MTS_GUILD_ID, NAUGHTY_START_AT
from cogs.utils.naughty_store import DEFAULT_DB_PATH
from cogs.utils.stats_schedule import LA

# This script is strictly GET-only; it never performs POST, PUT, PATCH, or DELETE.

DISCORD_EPOCH_MS = 1420070400000
DEFAULT_BASE_URL = "https://discord.com/api/v10"
DEFAULT_USER_AGENT = "DiscordBot (https://github.com/PooperScooper, 1.0)"
INCLUDED_CHANNEL_TYPES = frozenset({0, 2, 5, 13})
INCLUDED_THREAD_TYPES = frozenset({10, 11, 12})
INCLUDED_MESSAGE_TYPES = frozenset({0, 19})
MAX_429_RETRIES = 5
MAX_5XX_RETRIES = 3


class DiscordRestError(Exception):
    """Raised when a Discord REST request fails without exposing headers or tokens."""

    def __init__(self, status: int, path: str, message: str = "") -> None:
        self.status = status
        self.path = path
        super().__init__(message or f"Discord REST error {status} on {path}")


def _redact_token(text: str, token: str) -> str:
    if token:
        return text.replace(token, "[REDACTED]")
    return text


def _header_get(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val)
        lower = name.lower()
        for k in headers:
            if str(k).lower() == lower:
                return str(headers[k])
    return None


class DiscordRest:
    """Minimal GET-only Discord REST client using urllib.request."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        opener: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep
        self._user_agent = user_agent

    def get_json(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """Perform a GET request and return decoded JSON, handling 429 and 5xx retries."""
        url = f"{self._base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }

        rate_retries = 0
        server_retries = 0
        while True:
            request = urllib.request.Request(url, headers=headers, method="GET")
            status: int
            resp_headers: Any
            raw_body: bytes

            try:
                resp = self._opener(request, timeout=30)
                status = getattr(resp, "status", None)
                if status is None:
                    status = resp.getcode()
                resp_headers = getattr(resp, "headers", None)
                raw_body = resp.read()
            except urllib.error.HTTPError as exc:
                status = exc.code
                resp_headers = exc.headers
                raw_body = exc.read()
            except urllib.error.URLError as exc:
                msg = _redact_token(str(exc.reason), self._token)
                raise DiscordRestError(0, path, f"Network error on {path}: {msg}") from None

            if status == 429:
                if rate_retries >= MAX_429_RETRIES:
                    raise DiscordRestError(429, path)
                retry_after = _parse_retry_after(raw_body, resp_headers)
                rate_retries += 1
                self._sleep(retry_after)
                continue

            if 500 <= status < 600:
                if server_retries >= MAX_5XX_RETRIES:
                    raise DiscordRestError(status, path)
                server_retries += 1
                self._sleep(0.5 * server_retries)
                continue

            if status >= 400:
                raise DiscordRestError(status, path)

            remaining = _header_get(resp_headers, "X-RateLimit-Remaining")
            if remaining == "0":
                reset_after = _header_get(resp_headers, "X-RateLimit-Reset-After")
                if reset_after is not None:
                    try:
                        delay = float(reset_after)
                    except ValueError:
                        delay = 0.0
                    if delay > 0:
                        self._sleep(delay)

            return json.loads(raw_body.decode("utf-8"))


def _parse_retry_after(raw_body: bytes, headers: Any) -> float:
    if raw_body:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            if isinstance(payload, dict) and "retry_after" in payload:
                return max(0.0, float(payload["retry_after"]))
        except (ValueError, TypeError, UnicodeDecodeError):
            pass
    header_val = _header_get(headers, "Retry-After")
    if header_val is not None:
        try:
            return max(0.0, float(header_val))
        except ValueError:
            pass
    return 1.0


def datetime_to_snowflake(dt: datetime) -> int:
    """Convert a datetime (naive assumed America/Los_Angeles) to a Discord snowflake."""
    aware = dt.replace(tzinfo=LA) if dt.tzinfo is None else dt
    ms = int(aware.timestamp() * 1000)
    return max(0, ms - DISCORD_EPOCH_MS) << 22


def parse_iso_la(raw: str) -> datetime:
    """Parse an ISO 8601 timestamp into America/Los_Angeles (naive assumed LA)."""
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LA)
    return dt.astimezone(LA)


def read_enabled_at(db_path: Path, guild_id: int) -> datetime:
    """Read enabled_at from naughty_state using a read-only SQLite URI, or fall back."""
    uri = f"file:{db_path}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        row = conn.execute(
            "SELECT enabled_at FROM naughty_state WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()
        if row and row[0]:
            return parse_iso_la(str(row[0]))
    except (sqlite3.Error, ValueError):
        return NAUGHTY_START_AT
    finally:
        if conn is not None:
            conn.close()
    return NAUGHTY_START_AT


def _load_token() -> str:
    from cogs.utils.config import load_config

    return load_config().token.get_secret_value()


def _display_name(author: Mapping[str, Any], member: Mapping[str, Any], author_id: str) -> str:
    user = member.get("user") if isinstance(member.get("user"), Mapping) else author
    return (
        member.get("nick")
        or (user.get("global_name") if isinstance(user, Mapping) else None)
        or (user.get("username") if isinstance(user, Mapping) else None)
        or author_id
    )


def _collect_channels(rest: DiscordRest, guild_id: int) -> list[dict[str, Any]]:
    raw_channels = rest.get_json(f"/guilds/{guild_id}/channels") or []
    guild_channel_ids = {int(c["id"]) for c in raw_channels}

    selected: dict[int, dict[str, Any]] = {}
    for ch in raw_channels:
        if ch.get("type") in INCLUDED_CHANNEL_TYPES:
            selected[int(ch["id"])] = ch

    threads_resp = rest.get_json(f"/guilds/{guild_id}/threads/active") or {}
    threads = (
        threads_resp.get("threads", [])
        if isinstance(threads_resp, Mapping)
        else threads_resp
    )
    for th in threads:
        if th.get("type") not in INCLUDED_THREAD_TYPES:
            continue
        parent_id = th.get("parent_id")
        if parent_id is not None and int(parent_id) in guild_channel_ids:
            selected[int(th["id"])] = th

    return [selected[cid] for cid in sorted(selected)]


def export_review(
    rest: DiscordRest,
    *,
    guild_id: int,
    start: datetime,
    end: datetime,
    enabled_at: datetime,
    counts_only: bool = False,
    max_messages_per_channel: int = 5000,
) -> tuple[dict[str, Any], int, int]:
    """Fetch and filter guild messages in [start, end], returning (payload, authors, included)."""
    channels = _collect_channels(rest, guild_id)
    member_cache: dict[str, dict[str, Any] | None] = {}
    eligible_authors: set[str] = set()
    channel_reports: list[dict[str, Any]] = []
    exported_messages: list[tuple[datetime, int, dict[str, Any]]] = []
    total_included = 0
    start_snowflake = datetime_to_snowflake(start)

    for ch in channels:
        ch_id = str(ch["id"])
        ch_name = str(ch.get("name") or "")
        after = str(start_snowflake)
        fetched = 0
        included = 0
        scanned_raw = 0
        status = "ok"

        while True:
            try:
                page = rest.get_json(
                    f"/channels/{ch_id}/messages",
                    params={"limit": 100, "after": after},
                )
            except DiscordRestError as exc:
                if exc.status == 403:
                    status = "forbidden"
                    break
                if exc.status == 404:
                    status = "not_found"
                    break
                raise

            if not page:
                break

            page_sorted = sorted(page, key=lambda m: int(m["id"]))
            after = str(page_sorted[-1]["id"])
            passed_end = False
            hit_cap = False

            for msg in page_sorted:
                if scanned_raw >= max_messages_per_channel:
                    hit_cap = True
                    break
                scanned_raw += 1

                ts = parse_iso_la(str(msg["timestamp"]))
                if ts > end:
                    passed_end = True
                    continue

                author = msg.get("author") or {}
                if author.get("bot") or msg.get("webhook_id"):
                    continue

                fetched += 1

                if msg.get("type") not in INCLUDED_MESSAGE_TYPES:
                    continue

                content = msg.get("content") or ""
                if not content.strip():
                    continue

                if ts < start:
                    continue

                author_id = str(author.get("id") or "")
                if not author_id:
                    continue

                if author_id not in member_cache:
                    try:
                        member_cache[author_id] = rest.get_json(
                            f"/guilds/{guild_id}/members/{author_id}"
                        )
                    except DiscordRestError as exc:
                        if exc.status == 404:
                            member_cache[author_id] = None
                        else:
                            raise

                member = member_cache[author_id]
                if member is None:
                    continue

                role_ids = {int(r) for r in member.get("roles", ())}
                if not (role_ids & MENACE_ROLE_IDS):
                    continue

                included += 1
                total_included += 1
                eligible_authors.add(author_id)

                if not counts_only:
                    msg_id = str(msg["id"])
                    exported_messages.append(
                        (
                            ts,
                            int(msg_id),
                            {
                                "id": msg_id,
                                "author_id": author_id,
                                "author": _display_name(author, member, author_id),
                                "channel_id": ch_id,
                                "channel": ch_name,
                                "timestamp_pt": ts.isoformat(),
                                "content": content,
                                "jump_url": f"https://discord.com/channels/{guild_id}/{ch_id}/{msg_id}",
                            },
                        )
                    )

            if hit_cap or (
                scanned_raw >= max_messages_per_channel and len(page) == 100 and not passed_end
            ):
                status = "truncated"
                break
            if passed_end or len(page) < 100:
                break

        channel_reports.append(
            {
                "id": ch_id,
                "name": ch_name,
                "status": status,
                "fetched": fetched,
                "included": included,
            }
        )

    exported_messages.sort(key=lambda item: (item[0], item[1]))
    payload: dict[str, Any] = {
        "guild_id": guild_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "enabled_at": enabled_at.isoformat(),
        "channels": channel_reports,
        "messages": [] if counts_only else [item[2] for item in exported_messages],
    }
    if counts_only:
        payload["eligible_authors"] = len(eligible_authors)
        payload["messages_included"] = total_included

    return payload, len(eligible_authors), total_included


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Discord REST export for the weekly naughty review.",
    )
    parser.add_argument("--days", type=int, default=7, help="Lookback days (default: 7).")
    parser.add_argument("--since", type=str, default=None, help="ISO 8601 start timestamp (overrides --days).")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Path to naughty_list.sqlite3.")
    parser.add_argument("--guild-id", type=int, default=MTS_GUILD_ID, help="Target guild ID.")
    parser.add_argument("--counts-only", action="store_true", help="Omit messages and include totals only.")
    parser.add_argument(
        "--max-messages-per-channel",
        type=int,
        default=5000,
        help="Safety cap on messages scanned per channel (default: 5000).",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    rest: DiscordRest | None = None,
    now: datetime | None = None,
) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.days <= 0:
        print("Error: --days must be a positive integer.", file=sys.stderr)
        return 2
    if args.max_messages_per_channel <= 0:
        print("Error: --max-messages-per-channel must be a positive integer.", file=sys.stderr)
        return 2

    end = datetime.now(LA) if now is None else (now.replace(tzinfo=LA) if now.tzinfo is None else now.astimezone(LA))

    if args.since is not None:
        try:
            candidate_start = parse_iso_la(args.since)
        except ValueError:
            print("Error: --since must be a valid ISO 8601 timestamp.", file=sys.stderr)
            return 2
    else:
        candidate_start = end - timedelta(days=args.days)

    enabled_at = read_enabled_at(args.db, args.guild_id)
    start = max(candidate_start, enabled_at)

    token = ""
    if rest is None:
        token = _load_token()
        rest = DiscordRest(token)

    try:
        payload, author_count, included_count = export_review(
            rest,
            guild_id=args.guild_id,
            start=start,
            end=end,
            enabled_at=enabled_at,
            counts_only=args.counts_only,
            max_messages_per_channel=args.max_messages_per_channel,
        )
    except DiscordRestError as exc:
        print(_redact_token(str(exc), token), file=sys.stderr)
        return 1

    print(
        f"Scanned {len(payload['channels'])} channels; "
        f"included {included_count} messages from {author_count} eligible authors.",
        file=sys.stderr,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
