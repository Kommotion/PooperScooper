"""SQLite store and scoring constants for the Pooper Claus naughty list.

Counts only — never message text, content, or matched words.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from cogs.utils.constants import DATA_DIR
from cogs.utils.stats_schedule import LA

DEFAULT_DB_PATH = DATA_DIR / "naughty_list.sqlite3"

SIGNALS: tuple[str, ...] = ("profanity", "late_night", "burst", "emoji")

DAILY_CAPS: dict[str, int] = {
    "profanity": 5,
    "late_night": 3,
    "burst": 3,
    "emoji": 5,
}

WEIGHTS: dict[str, int] = {
    "profanity": 1,
    "late_night": 1,
    "burst": 2,
    "emoji": 1,
}

# 02:00 through 04:59 America/Los_Angeles counts; 05:00 does not.
LATE_NIGHT_START_HOUR = 2
LATE_NIGHT_END_HOUR = 5

# 5 messages within 15 seconds counts as one burst, then resets.
BURST_MESSAGES = 5
BURST_WINDOW_S = 15

# Members must have been active within this many days of the reveal date.
ACTIVE_WINDOW_DAYS = 14

MANUAL_MAX_ABS_POINTS = 25
MANUAL_REASON_MAX_LEN = 200
_BATCH_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

SKULL_EMOJI = "\U0001F480"
MIDDLE_FINGER_EMOJI = "\U0001F595"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS naughty_state (
    guild_id INTEGER PRIMARY KEY,
    enabled_at TEXT,
    launch_message_id INTEGER,
    revealed_at TEXT,
    reveal_message_id INTEGER,
    paused INTEGER NOT NULL DEFAULT 0,
    avatar_apply_attempted INTEGER NOT NULL DEFAULT 0,
    avatar_applied INTEGER NOT NULL DEFAULT 0,
    had_global_avatar INTEGER NOT NULL DEFAULT 0,
    avatar_backup TEXT,
    avatar_revert_attempted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS naughty_daily (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    signal TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id, day, signal)
);
CREATE TABLE IF NOT EXISTS naughty_member (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    last_active_day TEXT NOT NULL,
    active_days INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
);
CREATE TABLE IF NOT EXISTS naughty_teaser (
    guild_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    message_id INTEGER,
    PRIMARY KEY (guild_id, day)
);
CREATE TABLE IF NOT EXISTS naughty_manual (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    points INTEGER NOT NULL,
    reason TEXT NOT NULL,
    batch_id TEXT,
    entry_idx INTEGER,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'command'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_naughty_manual_batch
    ON naughty_manual (guild_id, batch_id, entry_idx);
CREATE TABLE IF NOT EXISTS naughty_batch (
    guild_id INTEGER NOT NULL,
    batch_id TEXT NOT NULL,
    entries_hash TEXT NOT NULL,
    applied_at TEXT NOT NULL,
    entry_count INTEGER NOT NULL,
    PRIMARY KEY (guild_id, batch_id)
);
"""


def as_la(moment: datetime) -> datetime:
    """Convert ``moment`` to America/Los_Angeles. Naive datetimes are treated as UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(LA)


def la_day_iso(value: date | datetime | str) -> str:
    """ISO date string (YYYY-MM-DD) in America/Los_Angeles."""
    if isinstance(value, datetime):
        return as_la(value).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return date.fromisoformat(str(value)).isoformat()


def _moment_iso(value: datetime | str) -> str:
    if isinstance(value, datetime):
        return as_la(value).isoformat()
    parsed = datetime.fromisoformat(str(value))
    return as_la(parsed).isoformat()


def _parse_moment(raw: str | None) -> datetime | None:
    if not raw:
        return None
    parsed = datetime.fromisoformat(str(raw))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=LA)
    return parsed.astimezone(LA)


def is_late_night(when: datetime) -> bool:
    """True when ``when`` falls in [LATE_NIGHT_START_HOUR, LATE_NIGHT_END_HOUR) LA time."""
    hour = as_la(when).hour
    return LATE_NIGHT_START_HOUR <= hour < LATE_NIGHT_END_HOUR


def count_naughty_emojis(text: str | None) -> int:
    """Count skull and middle-finger emoji occurrences (including skin-tone variants)."""
    if not text or not isinstance(text, str):
        return 0
    return text.count(SKULL_EMOJI) + text.count(MIDDLE_FINGER_EMOJI)


def is_naughty_reaction_emoji(emoji: object) -> bool:
    """True for standard Unicode skull or middle-finger reactions (including skin tones)."""
    if emoji is None:
        return False
    if getattr(emoji, "id", None) is not None:
        return False
    name = getattr(emoji, "name", None)
    if not isinstance(name, str) or not name:
        name = str(emoji)
    return SKULL_EMOJI in name or MIDDLE_FINGER_EMOJI in name


@dataclass(frozen=True)
class NaughtyState:
    guild_id: int
    enabled_at: datetime | None = None
    launch_message_id: int | None = None
    revealed_at: datetime | None = None
    reveal_message_id: int | None = None
    paused: bool = False
    avatar_apply_attempted: bool = False
    avatar_applied: bool = False
    had_global_avatar: bool = False
    avatar_backup: str | None = None
    avatar_revert_attempted: bool = False


@dataclass(frozen=True)
class MemberScore:
    user_id: int
    profanity: int = 0
    late_night: int = 0
    burst: int = 0
    emoji: int = 0
    points: int = 0
    active_days: int = 0
    last_active_day: str | None = None
    manual: int = 0

    @property
    def signals(self) -> dict[str, int]:
        return {
            "profanity": self.profanity,
            "late_night": self.late_night,
            "burst": self.burst,
            "emoji": self.emoji,
        }

    def dominant_signal(self) -> str:
        """Signal contributing the most weighted points (deterministic tie-break)."""
        best = SIGNALS[0]
        best_weighted = -1
        counts = self.signals
        for sig in SIGNALS:
            weighted = counts[sig] * WEIGHTS[sig]
            if weighted > best_weighted:
                best_weighted = weighted
                best = sig
        return best


class BatchConflictError(ValueError):
    """Raised when a manual points batch ID is reused with different entries."""


@dataclass(frozen=True)
class BatchResult:
    batch_id: str
    status: str
    inserted: int
    total_points: int


def _validate_manual_entry(points: object, reason: object) -> tuple[int, str]:
    """Validate and normalize ``(points, reason)`` for a manual points entry."""
    if isinstance(points, bool) or not isinstance(points, int):
        raise ValueError("points must be a nonzero integer")
    if points == 0 or abs(points) > MANUAL_MAX_ABS_POINTS:
        raise ValueError(f"points must be nonzero and between -{MANUAL_MAX_ABS_POINTS} and {MANUAL_MAX_ABS_POINTS}")
    if not isinstance(reason, str):
        raise ValueError("reason must be a non-empty string")
    cleaned = reason.strip()
    if not cleaned:
        raise ValueError("reason must not be empty")
    return points, cleaned[:MANUAL_REASON_MAX_LEN]


def _parse_int_id(value: object, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    raise ValueError(f"{field_name} must be an integer")


class NaughtyStore:
    """Persistent count-only SQLite store for the naughty list."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(DEFAULT_DB_PATH if path is None else path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> NaughtyStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def state(self, guild_id: int) -> NaughtyState | None:
        row = self._conn.execute(
            """
            SELECT
                guild_id,
                enabled_at,
                launch_message_id,
                revealed_at,
                reveal_message_id,
                paused,
                avatar_apply_attempted,
                avatar_applied,
                had_global_avatar,
                avatar_backup,
                avatar_revert_attempted
            FROM naughty_state
            WHERE guild_id = ?
            """,
            (int(guild_id),),
        ).fetchone()
        if row is None:
            return None
        return NaughtyState(
            guild_id=int(row["guild_id"]),
            enabled_at=_parse_moment(row["enabled_at"]),
            launch_message_id=int(row["launch_message_id"]) if row["launch_message_id"] is not None else None,
            revealed_at=_parse_moment(row["revealed_at"]),
            reveal_message_id=int(row["reveal_message_id"]) if row["reveal_message_id"] is not None else None,
            paused=bool(row["paused"]),
            avatar_apply_attempted=bool(row["avatar_apply_attempted"]),
            avatar_applied=bool(row["avatar_applied"]),
            had_global_avatar=bool(row["had_global_avatar"]),
            avatar_backup=str(row["avatar_backup"]) if row["avatar_backup"] is not None else None,
            avatar_revert_attempted=bool(row["avatar_revert_attempted"]),
        )

    def claim_launch(self, guild_id: int, when: datetime) -> bool:
        """Atomically claim the launch for ``guild_id``. Returns True only when not yet enabled."""
        gid = int(guild_id)
        when_iso = _moment_iso(when)
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO naughty_state (guild_id) VALUES (?)",
                (gid,),
            )
            cursor = self._conn.execute(
                """
                UPDATE naughty_state
                SET enabled_at = ?
                WHERE guild_id = ? AND enabled_at IS NULL
                """,
                (when_iso, gid),
            )
            return cursor.rowcount == 1

    def enable(self, guild_id: int, when: datetime) -> datetime:
        """Enable scoring for ``guild_id``. Idempotent: keeps the first ``enabled_at``."""
        gid = int(guild_id)
        when_iso = _moment_iso(when)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO naughty_state (guild_id, enabled_at)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    enabled_at = COALESCE(naughty_state.enabled_at, excluded.enabled_at)
                """,
                (gid, when_iso),
            )
        current = self.enabled_at(gid)
        assert current is not None
        return current

    def disable(self, guild_id: int) -> None:
        """Pause scoring by setting ``paused = 1`` while keeping ``enabled_at`` and stored counts."""
        with self._conn:
            self._conn.execute(
                "UPDATE naughty_state SET paused = 1 WHERE guild_id = ?",
                (int(guild_id),),
            )

    def resume(self, guild_id: int) -> None:
        """Resume scoring by setting ``paused = 0``."""
        with self._conn:
            self._conn.execute(
                "UPDATE naughty_state SET paused = 0 WHERE guild_id = ?",
                (int(guild_id),),
            )

    def reset_launch(self, guild_id: int) -> None:
        """Clear ``enabled_at`` and ``launch_message_id`` after a failed launch post."""
        with self._conn:
            self._conn.execute(
                """
                UPDATE naughty_state
                SET enabled_at = NULL, launch_message_id = NULL
                WHERE guild_id = ?
                """,
                (int(guild_id),),
            )

    def enabled_at(self, guild_id: int) -> datetime | None:
        row = self._conn.execute(
            "SELECT enabled_at FROM naughty_state WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
        if row is None:
            return None
        return _parse_moment(row["enabled_at"])

    def revealed_at(self, guild_id: int) -> datetime | None:
        row = self._conn.execute(
            "SELECT revealed_at FROM naughty_state WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
        if row is None:
            return None
        return _parse_moment(row["revealed_at"])

    def set_launch_message(self, guild_id: int, message_id: int) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO naughty_state (guild_id, launch_message_id)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    launch_message_id = excluded.launch_message_id
                """,
                (int(guild_id), int(message_id)),
            )

    def add_signal(
        self,
        guild_id: int,
        user_id: int,
        day: date | datetime | str,
        signal: str,
        amount: int = 1,
    ) -> int:
        """Add up to the daily cap for ``signal`` and return the amount actually added."""
        if signal not in DAILY_CAPS:
            raise ValueError(f"Unknown naughty signal: {signal!r}")
        delta = int(amount)
        if delta <= 0:
            return 0
        gid = int(guild_id)
        uid = int(user_id)
        day_str = la_day_iso(day)
        cap = int(DAILY_CAPS[signal])
        with self._conn:
            row = self._conn.execute(
                """
                SELECT count
                FROM naughty_daily
                WHERE guild_id = ? AND user_id = ? AND day = ? AND signal = ?
                """,
                (gid, uid, day_str, signal),
            ).fetchone()
            current = int(row["count"]) if row is not None else 0
            room = max(0, cap - current)
            added = min(delta, room)
            if added <= 0:
                return 0
            self._conn.execute(
                """
                INSERT INTO naughty_daily (guild_id, user_id, day, signal, count)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id, day, signal) DO UPDATE SET
                    count = count + excluded.count
                """,
                (gid, uid, day_str, signal, added),
            )
            return added

    def touch_active(self, guild_id: int, user_id: int, day: date | datetime | str) -> bool:
        """Bump ``active_days`` once per new LA calendar day."""
        gid = int(guild_id)
        uid = int(user_id)
        day_str = la_day_iso(day)
        with self._conn:
            row = self._conn.execute(
                """
                SELECT last_active_day
                FROM naughty_member
                WHERE guild_id = ? AND user_id = ?
                """,
                (gid, uid),
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO naughty_member (guild_id, user_id, last_active_day, active_days)
                    VALUES (?, ?, ?, 1)
                    """,
                    (gid, uid, day_str),
                )
                return True
            last_day = str(row["last_active_day"])
            if day_str <= last_day:
                return False
            self._conn.execute(
                """
                UPDATE naughty_member
                SET last_active_day = ?, active_days = active_days + 1
                WHERE guild_id = ? AND user_id = ?
                """,
                (day_str, gid, uid),
            )
            return True

    def scores(self, guild_id: int) -> dict[int, MemberScore]:
        """Per-user totals with per-signal breakdown and weighted points."""
        gid = int(guild_id)

        member_rows = self._conn.execute(
            """
            SELECT user_id, last_active_day, active_days
            FROM naughty_member
            WHERE guild_id = ?
            """,
            (gid,),
        ).fetchall()
        members: dict[int, tuple[str | None, int]] = {}
        for row in member_rows:
            uid = int(row["user_id"])
            members[uid] = (str(row["last_active_day"]), int(row["active_days"]))

        signal_rows = self._conn.execute(
            """
            SELECT user_id, signal, SUM(count) AS total
            FROM naughty_daily
            WHERE guild_id = ?
            GROUP BY user_id, signal
            """,
            (gid,),
        ).fetchall()
        per_user: dict[int, dict[str, int]] = {
            uid: {sig: 0 for sig in SIGNALS} for uid in members
        }
        for row in signal_rows:
            uid = int(row["user_id"])
            sig = str(row["signal"])
            if sig not in DAILY_CAPS:
                continue
            bucket = per_user.setdefault(uid, {item: 0 for item in SIGNALS})
            bucket[sig] = int(row["total"])

        manual_rows = self._conn.execute(
            """
            SELECT user_id, SUM(points) AS total
            FROM naughty_manual
            WHERE guild_id = ?
            GROUP BY user_id
            """,
            (gid,),
        ).fetchall()
        manual_by_user: dict[int, int] = {}
        for row in manual_rows:
            uid = int(row["user_id"])
            per_user.setdefault(uid, {item: 0 for item in SIGNALS})
            manual_by_user[uid] = int(row["total"])

        result: dict[int, MemberScore] = {}
        for uid, counts in per_user.items():
            last_active_day, active_days = members.get(uid, (None, 0))
            manual_pts = manual_by_user.get(uid, 0)
            points = sum(counts[sig] * int(WEIGHTS[sig]) for sig in SIGNALS) + manual_pts
            result[uid] = MemberScore(
                user_id=uid,
                profanity=counts["profanity"],
                late_night=counts["late_night"],
                burst=counts["burst"],
                emoji=counts["emoji"],
                points=points,
                active_days=active_days,
                last_active_day=last_active_day,
                manual=manual_pts,
            )
        return result

    def add_manual(
        self,
        guild_id: int,
        user_id: int,
        points: int,
        reason: str,
        *,
        batch_id: str | None = None,
        entry_idx: int | None = None,
        source: str = "command",
        when: datetime | str | None = None,
    ) -> int:
        """Insert a single manual points adjustment and return its row id."""
        gid = _parse_int_id(guild_id, "guild_id")
        uid = _parse_int_id(user_id, "user_id")
        pts, cleaned_reason = _validate_manual_entry(points, reason)
        if batch_id is not None:
            if not isinstance(batch_id, str) or not _BATCH_ID_RE.fullmatch(batch_id):
                raise ValueError("batch_id must be 1-64 characters of letters, digits, dash, or underscore")
        if entry_idx is not None and (isinstance(entry_idx, bool) or not isinstance(entry_idx, int)):
            raise ValueError("entry_idx must be an integer")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        created_at = _moment_iso(when if when is not None else datetime.now(LA))
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO naughty_manual (
                    guild_id, user_id, points, reason, batch_id, entry_idx, created_at, source
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (gid, uid, pts, cleaned_reason, batch_id, entry_idx, created_at, source.strip()),
            )
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    def apply_manual_batch(
        self,
        guild_id: int,
        batch_id: str,
        entries: Sequence[Mapping[str, object]],
    ) -> BatchResult:
        """Atomically apply a batch of manual points entries, idempotent by ``batch_id``."""
        gid = _parse_int_id(guild_id, "guild_id")
        if not isinstance(batch_id, str) or not _BATCH_ID_RE.fullmatch(batch_id):
            raise ValueError("batch_id must be 1-64 characters of letters, digits, dash, or underscore")
        if isinstance(entries, (str, bytes, Mapping)) or not isinstance(entries, Sequence):
            raise ValueError("entries must be a sequence of entry dicts")

        normalized: list[tuple[int, int, str]] = []
        for idx, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise ValueError(f"Invalid entry at index {idx}: must be a mapping")
            if "user_id" not in entry or "points" not in entry or "reason" not in entry:
                raise ValueError(f"Invalid entry at index {idx}: missing required fields")
            try:
                uid = _parse_int_id(entry["user_id"], "user_id")
                pts, cleaned_reason = _validate_manual_entry(entry["points"], entry["reason"])
            except ValueError as exc:
                msg = str(exc)
                if "reason" in msg:
                    raise ValueError(f"Invalid entry at index {idx}: invalid reason") from exc
                raise ValueError(f"Invalid entry at index {idx}: {msg}") from exc
            normalized.append((uid, pts, cleaned_reason))

        canonical = json.dumps(
            [[uid, pts, rsn] for uid, pts, rsn in normalized],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        entries_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        total_points = sum(pts for _, pts, _ in normalized)

        if self._conn.in_transaction:
            self._conn.rollback()

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self._conn.execute(
                "SELECT entries_hash FROM naughty_batch WHERE guild_id = ? AND batch_id = ?",
                (gid, batch_id),
            ).fetchone()
            if existing is not None:
                self._conn.rollback()
                if str(existing["entries_hash"]) == entries_hash:
                    return BatchResult(
                        batch_id=batch_id,
                        status="already_applied",
                        inserted=0,
                        total_points=total_points,
                    )
                raise BatchConflictError(
                    f"Batch {batch_id!r} was already applied with different entries"
                )

            now_iso = _moment_iso(datetime.now(LA))
            for idx, (uid, pts, rsn) in enumerate(normalized):
                self._conn.execute(
                    """
                    INSERT INTO naughty_manual (
                        guild_id, user_id, points, reason, batch_id, entry_idx, created_at, source
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'batch')
                    """,
                    (gid, uid, pts, rsn, batch_id, idx, now_iso),
                )
            self._conn.execute(
                """
                INSERT INTO naughty_batch (guild_id, batch_id, entries_hash, applied_at, entry_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (gid, batch_id, entries_hash, now_iso, len(normalized)),
            )
            self._conn.commit()
            return BatchResult(
                batch_id=batch_id,
                status="applied",
                inserted=len(normalized),
                total_points=total_points,
            )
        except Exception:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise

    def manual_entries(
        self,
        guild_id: int,
        *,
        user_id: int | None = None,
    ) -> list[dict[str, object]]:
        """Return manual points rows for ``guild_id`` ordered by id."""
        gid = _parse_int_id(guild_id, "guild_id")
        if user_id is None:
            rows = self._conn.execute(
                """
                SELECT id, user_id, points, reason, batch_id, created_at, source
                FROM naughty_manual
                WHERE guild_id = ?
                ORDER BY id ASC
                """,
                (gid,),
            ).fetchall()
        else:
            uid = _parse_int_id(user_id, "user_id")
            rows = self._conn.execute(
                """
                SELECT id, user_id, points, reason, batch_id, created_at, source
                FROM naughty_manual
                WHERE guild_id = ? AND user_id = ?
                ORDER BY id ASC
                """,
                (gid, uid),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_teaser(self, guild_id: int, day: date | datetime | str) -> bool:
        """Atomically claim a teaser slot for ``day``. Returns True only the first time."""
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO naughty_teaser (guild_id, day, message_id)
                VALUES (?, ?, NULL)
                """,
                (int(guild_id), la_day_iso(day)),
            )
            return cursor.rowcount == 1

    def set_teaser_message(
        self,
        guild_id: int,
        day: date | datetime | str,
        message_id: int,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE naughty_teaser
                SET message_id = ?
                WHERE guild_id = ? AND day = ?
                """,
                (int(message_id), int(guild_id), la_day_iso(day)),
            )

    def claim_reveal(self, guild_id: int, when: datetime) -> bool:
        """Atomically claim the reveal for ``guild_id``. True only the first time."""
        gid = int(guild_id)
        when_iso = _moment_iso(when)
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO naughty_state (guild_id) VALUES (?)",
                (gid,),
            )
            cursor = self._conn.execute(
                """
                UPDATE naughty_state
                SET revealed_at = ?
                WHERE guild_id = ? AND revealed_at IS NULL
                """,
                (when_iso, gid),
            )
            return cursor.rowcount == 1

    def set_reveal_message(self, guild_id: int, message_id: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE naughty_state SET reveal_message_id = ? WHERE guild_id = ?",
                (int(message_id), int(guild_id)),
            )

    def release_reveal(self, guild_id: int) -> bool:
        """Clear ``revealed_at`` only when ``reveal_message_id`` is still null."""
        with self._conn:
            cursor = self._conn.execute(
                """
                UPDATE naughty_state
                SET revealed_at = NULL
                WHERE guild_id = ? AND reveal_message_id IS NULL
                """,
                (int(guild_id),),
            )
            return cursor.rowcount == 1

    def claim_avatar_apply(self, guild_id: int) -> bool:
        """Atomically mark ``avatar_apply_attempted = 1``. True only the first time."""
        gid = int(guild_id)
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO naughty_state (guild_id) VALUES (?)",
                (gid,),
            )
            cursor = self._conn.execute(
                """
                UPDATE naughty_state
                SET avatar_apply_attempted = 1
                WHERE guild_id = ? AND avatar_apply_attempted = 0
                """,
                (gid,),
            )
            return cursor.rowcount == 1

    def note_avatar_applied(
        self,
        guild_id: int,
        *,
        had_global_avatar: bool,
        backup: str | None,
    ) -> None:
        """Persist that the Christmas avatar was applied along with backup metadata."""
        gid = int(guild_id)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO naughty_state (
                    guild_id,
                    avatar_apply_attempted,
                    avatar_applied,
                    had_global_avatar,
                    avatar_backup
                )
                VALUES (?, 1, 1, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    avatar_apply_attempted = 1,
                    avatar_applied = 1,
                    had_global_avatar = excluded.had_global_avatar,
                    avatar_backup = excluded.avatar_backup
                """,
                (gid, 1 if had_global_avatar else 0, backup),
            )

    def claim_avatar_revert(self, guild_id: int) -> bool:
        """Atomically mark ``avatar_revert_attempted = 1`` when applied and not yet attempted."""
        gid = int(guild_id)
        with self._conn:
            cursor = self._conn.execute(
                """
                UPDATE naughty_state
                SET avatar_revert_attempted = 1
                WHERE guild_id = ? AND avatar_applied = 1 AND avatar_revert_attempted = 0
                """,
                (gid,),
            )
            return cursor.rowcount == 1
