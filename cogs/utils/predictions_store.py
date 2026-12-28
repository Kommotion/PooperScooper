"""SQLite persistence for the MTS 2027 Predictions Time Capsule."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from cogs.utils.constants import DATA_DIR
from cogs.utils.stats_schedule import LA

DEFAULT_DB_PATH = DATA_DIR / "predictions_2027.sqlite3"

REVEAL_KEY_ROUNDUP = "new_years_day_2027"
REVEAL_KEY_UNSEAL = "one_year_unseal_2027"
VALID_REVEAL_KEYS = frozenset({REVEAL_KEY_ROUNDUP, REVEAL_KEY_UNSEAL})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    prediction TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS reveal_state (
    guild_id INTEGER NOT NULL,
    reveal_key TEXT NOT NULL,
    claimed_at TEXT,
    posted_at TEXT,
    message_ids TEXT,
    skipped INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, reveal_key)
);
"""


def as_la(moment: datetime) -> datetime:
    """Convert ``moment`` to America/Los_Angeles. Naive datetimes are treated as UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(LA)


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


def _parse_message_ids(raw: str | None) -> tuple[int, ...]:
    if not raw:
        return ()
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        return ()
    if not isinstance(loaded, list):
        return ()
    result: list[int] = []
    for item in loaded:
        try:
            result.append(int(item))
        except (ValueError, TypeError):
            continue
    return tuple(result)


def _validate_reveal_key(reveal_key: str) -> str:
    if reveal_key not in VALID_REVEAL_KEYS:
        raise ValueError(f"Unknown reveal_key: {reveal_key!r}")
    return reveal_key


@dataclass(frozen=True)
class PredictionEntry:
    guild_id: int
    user_id: int
    prediction: str
    display_name: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class RevealState:
    guild_id: int
    reveal_key: str
    claimed_at: datetime | None = None
    posted_at: datetime | None = None
    message_ids: tuple[int, ...] = ()
    skipped: bool = False

    @property
    def is_handled(self) -> bool:
        return self.posted_at is not None or self.skipped

    @property
    def is_claimed_unconfirmed(self) -> bool:
        return self.claimed_at is not None and self.posted_at is None and not self.skipped


class PredictionsStore:
    """Persistent WAL-mode SQLite store for 2027 predictions and reveal state."""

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

    def __enter__(self) -> PredictionsStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @staticmethod
    def _row_to_prediction(row: sqlite3.Row) -> PredictionEntry:
        created = _parse_moment(row["created_at"])
        updated = _parse_moment(row["updated_at"])
        assert created is not None and updated is not None
        return PredictionEntry(
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            prediction=str(row["prediction"]),
            display_name=str(row["display_name"] or ""),
            created_at=created,
            updated_at=updated,
        )

    @staticmethod
    def _row_to_reveal(row: sqlite3.Row) -> RevealState:
        return RevealState(
            guild_id=int(row["guild_id"]),
            reveal_key=str(row["reveal_key"]),
            claimed_at=_parse_moment(row["claimed_at"]),
            posted_at=_parse_moment(row["posted_at"]),
            message_ids=_parse_message_ids(row["message_ids"]),
            skipped=bool(row["skipped"]),
        )

    def upsert_prediction(
        self,
        guild_id: int,
        user_id: int,
        prediction: str,
        *,
        display_name: str = "",
        when: datetime | None = None,
    ) -> tuple[PredictionEntry, bool]:
        """Insert or update a member's prediction. Returns ``(entry, created)``."""
        gid = int(guild_id)
        uid = int(user_id)
        cleaned_name = str(display_name or "").strip()
        moment_iso = _moment_iso(when if when is not None else datetime.now(LA))

        with self._conn:
            existing = self._conn.execute(
                """
                SELECT created_at
                FROM predictions
                WHERE guild_id = ? AND user_id = ?
                """,
                (gid, uid),
            ).fetchone()
            created = existing is None
            if created:
                self._conn.execute(
                    """
                    INSERT INTO predictions (
                        guild_id, user_id, prediction, display_name, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (gid, uid, prediction, cleaned_name, moment_iso, moment_iso),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE predictions
                    SET prediction = ?, display_name = ?, updated_at = ?
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (prediction, cleaned_name, moment_iso, gid, uid),
                )

        entry = self.get_prediction(gid, uid)
        assert entry is not None
        return entry, created

    def get_prediction(self, guild_id: int, user_id: int) -> PredictionEntry | None:
        row = self._conn.execute(
            """
            SELECT guild_id, user_id, prediction, display_name, created_at, updated_at
            FROM predictions
            WHERE guild_id = ? AND user_id = ?
            """,
            (int(guild_id), int(user_id)),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_prediction(row)

    def list_predictions(self, guild_id: int) -> list[PredictionEntry]:
        """Return all predictions for ``guild_id`` ordered stably by ``created_at, user_id``."""
        rows = self._conn.execute(
            """
            SELECT guild_id, user_id, prediction, display_name, created_at, updated_at
            FROM predictions
            WHERE guild_id = ?
            ORDER BY created_at ASC, user_id ASC
            """,
            (int(guild_id),),
        ).fetchall()
        return [self._row_to_prediction(row) for row in rows]

    def count_predictions(self, guild_id: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM predictions WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def get_reveal_state(self, guild_id: int, reveal_key: str) -> RevealState | None:
        key = _validate_reveal_key(reveal_key)
        row = self._conn.execute(
            """
            SELECT guild_id, reveal_key, claimed_at, posted_at, message_ids, skipped
            FROM reveal_state
            WHERE guild_id = ? AND reveal_key = ?
            """,
            (int(guild_id), key),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_reveal(row)

    def claim_reveal(self, guild_id: int, reveal_key: str, when: datetime) -> bool:
        """Atomically claim a reveal slot. Returns True only if unclaimed, unposted, and unskipped."""
        gid = int(guild_id)
        key = _validate_reveal_key(reveal_key)
        when_iso = _moment_iso(when)
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO reveal_state (guild_id, reveal_key)
                VALUES (?, ?)
                """,
                (gid, key),
            )
            cursor = self._conn.execute(
                """
                UPDATE reveal_state
                SET claimed_at = ?
                WHERE guild_id = ?
                  AND reveal_key = ?
                  AND claimed_at IS NULL
                  AND posted_at IS NULL
                  AND skipped = 0
                """,
                (when_iso, gid, key),
            )
            return cursor.rowcount == 1

    def release_reveal(self, guild_id: int, reveal_key: str) -> bool:
        """Clear ``claimed_at`` only when the reveal has neither been posted nor skipped."""
        gid = int(guild_id)
        key = _validate_reveal_key(reveal_key)
        with self._conn:
            cursor = self._conn.execute(
                """
                UPDATE reveal_state
                SET claimed_at = NULL
                WHERE guild_id = ?
                  AND reveal_key = ?
                  AND posted_at IS NULL
                  AND skipped = 0
                """,
                (gid, key),
            )
            return cursor.rowcount == 1

    def mark_reveal_posted(
        self,
        guild_id: int,
        reveal_key: str,
        when: datetime,
        message_ids: list[int] | tuple[int, ...],
    ) -> None:
        """Record a successful reveal post and its Discord message IDs."""
        gid = int(guild_id)
        key = _validate_reveal_key(reveal_key)
        when_iso = _moment_iso(when)
        ids_json = json.dumps([int(mid) for mid in message_ids])
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO reveal_state (
                    guild_id, reveal_key, claimed_at, posted_at, message_ids, skipped
                )
                VALUES (?, ?, ?, ?, ?, 0)
                ON CONFLICT(guild_id, reveal_key) DO UPDATE SET
                    claimed_at = COALESCE(reveal_state.claimed_at, excluded.claimed_at),
                    posted_at = excluded.posted_at,
                    message_ids = excluded.message_ids,
                    skipped = 0
                """,
                (gid, key, when_iso, when_iso, ids_json),
            )

    def mark_reveal_skipped(
        self,
        guild_id: int,
        reveal_key: str,
        when: datetime,
    ) -> None:
        """Mark a reveal as skipped (e.g. 0 predictions) so it does not retry."""
        gid = int(guild_id)
        key = _validate_reveal_key(reveal_key)
        when_iso = _moment_iso(when)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO reveal_state (
                    guild_id, reveal_key, claimed_at, posted_at, message_ids, skipped
                )
                VALUES (?, ?, ?, NULL, NULL, 1)
                ON CONFLICT(guild_id, reveal_key) DO UPDATE SET
                    claimed_at = COALESCE(reveal_state.claimed_at, excluded.claimed_at),
                    skipped = 1
                """,
                (gid, key, when_iso),
            )
