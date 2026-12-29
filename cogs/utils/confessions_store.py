"""SQLite persistence for anonymous confessions, polls, and reply threads."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cogs.utils.constants import DATA_DIR

log = logging.getLogger(__name__)

DEFAULT_DB_PATH = DATA_DIR / "confessions.sqlite3"

MTS_GUILD_ID = 932057681307512922
MTS_CONFESSIONS_CHANNEL_ID = 1081794970815570010
DEFAULT_NEXT_NUMBER = 3418

SUPPORT_DB_PATH = DATA_DIR / "confessions_test.sqlite3"
SUPPORT_GUILD_ID = 1045144253627637830
SUPPORT_TEST_CHANNEL_ID = 1045149015756521493
SUPPORT_DEFAULT_NEXT_NUMBER = 1


@dataclass(frozen=True)
class GuildConfessionsConfig:
    guild_id: int
    guild_name: str
    channel_id: int
    channel_label: str
    default_db_path: Path
    default_next_number: int


MTS_CONFIG = GuildConfessionsConfig(
    guild_id=MTS_GUILD_ID,
    guild_name="Menaces to Sobriety",
    channel_id=MTS_CONFESSIONS_CHANNEL_ID,
    channel_label="live #confessions",
    default_db_path=DEFAULT_DB_PATH,
    default_next_number=DEFAULT_NEXT_NUMBER,
)

SUPPORT_CONFIG = GuildConfessionsConfig(
    guild_id=SUPPORT_GUILD_ID,
    guild_name="Pooperscooper Support",
    channel_id=SUPPORT_TEST_CHANNEL_ID,
    channel_label="#test-channel",
    default_db_path=SUPPORT_DB_PATH,
    default_next_number=SUPPORT_DEFAULT_NEXT_NUMBER,
)

SUPPORTED_GUILDS: dict[int, GuildConfessionsConfig] = {
    MTS_GUILD_ID: MTS_CONFIG,
    SUPPORT_GUILD_ID: SUPPORT_CONFIG,
}

VALID_ENTRY_KINDS = frozenset({"confession", "poll", "reply"})

_META_NEXT_NUMBER = "next_number"
_META_LATEST_STICKY_MESSAGE_ID = "latest_sticky_message_id"
_META_LATEST_STICKY_ENTRY_NUMBER = "latest_sticky_entry_number"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    number INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    thread_id INTEGER,
    parent_number INTEGER,
    content TEXT NOT NULL DEFAULT '',
    has_image INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    deleted_at REAL
);

CREATE INDEX IF NOT EXISTS idx_entries_message_id ON entries(message_id);
CREATE INDEX IF NOT EXISTS idx_entries_thread_id ON entries(thread_id);

CREATE TABLE IF NOT EXISTS polls (
    entry_number INTEGER PRIMARY KEY,
    question TEXT NOT NULL,
    options_json TEXT NOT NULL,
    ends_at REAL NOT NULL,
    ended INTEGER NOT NULL DEFAULT 0,
    message_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS poll_votes (
    entry_number INTEGER NOT NULL,
    voter_id INTEGER NOT NULL,
    option_index INTEGER NOT NULL,
    voted_at REAL NOT NULL,
    PRIMARY KEY (entry_number, voter_id)
);
"""


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return int(text)


@dataclass(frozen=True)
class ConfessionEntry:
    number: int
    kind: str
    guild_id: int
    channel_id: int
    message_id: int
    thread_id: int | None
    parent_number: int | None
    content: str
    has_image: bool
    created_at: float
    deleted_at: float | None = None

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None


@dataclass(frozen=True)
class PollRecord:
    entry_number: int
    question: str
    options: tuple[str, ...]
    ends_at: float
    ended: bool
    message_id: int
    channel_id: int


class ConfessionsStore:
    """Persistent WAL-mode SQLite store for anonymous confessions, polls, and reply threads."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        default_next_number: int = DEFAULT_NEXT_NUMBER,
        confessions_channel_id: int = MTS_CONFESSIONS_CHANNEL_ID,
    ) -> None:
        initial_next = int(default_next_number)
        if initial_next < 1:
            raise ValueError("default_next_number must be >= 1")
        self.default_next_number = initial_next
        self.confessions_channel_id = int(confessions_channel_id)
        self.path = Path(DEFAULT_DB_PATH if path is None else path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(_SCHEMA)
        self._migrate_privacy_schema()
        self._seed_meta()

    def _checkpoint_wal(self) -> None:
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error:
            log.warning("Confessions store WAL checkpoint failed", exc_info=True)

    def _migrate_privacy_schema(self) -> None:
        """Idempotently remove legacy author_id column and drop legacy bans table."""
        entry_columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(entries)").fetchall()
        }
        has_author_id = "author_id" in entry_columns
        has_bans_table = (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bans'"
            ).fetchone()
            is not None
        )
        if not has_author_id and not has_bans_table:
            return

        try:
            self._conn.execute("PRAGMA secure_delete=ON;")
        except sqlite3.Error:
            log.warning("Confessions store could not enable secure_delete", exc_info=True)

        with self._conn:
            if has_author_id:
                try:
                    self._conn.execute("ALTER TABLE entries DROP COLUMN author_id")
                except sqlite3.OperationalError:
                    self._conn.execute(
                        """
                        CREATE TABLE entries_migrated (
                            number INTEGER PRIMARY KEY,
                            kind TEXT NOT NULL,
                            guild_id INTEGER NOT NULL,
                            channel_id INTEGER NOT NULL,
                            message_id INTEGER NOT NULL,
                            thread_id INTEGER,
                            parent_number INTEGER,
                            content TEXT NOT NULL DEFAULT '',
                            has_image INTEGER NOT NULL DEFAULT 0,
                            created_at REAL NOT NULL,
                            deleted_at REAL
                        )
                        """
                    )
                    self._conn.execute(
                        """
                        INSERT INTO entries_migrated (
                            number, kind, guild_id, channel_id, message_id,
                            thread_id, parent_number, content,
                            has_image, created_at, deleted_at
                        )
                        SELECT
                            number, kind, guild_id, channel_id, message_id,
                            thread_id, parent_number, content,
                            has_image, created_at, deleted_at
                        FROM entries
                        """
                    )
                    self._conn.execute("DROP TABLE entries")
                    self._conn.execute("ALTER TABLE entries_migrated RENAME TO entries")
                    self._conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_entries_message_id ON entries(message_id)"
                    )
                    self._conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_entries_thread_id ON entries(thread_id)"
                    )

            if has_bans_table:
                self._conn.execute("DELETE FROM bans")
                self._conn.execute("DROP TABLE bans")

        self._checkpoint_wal()

    def _seed_meta(self) -> None:
        defaults = (
            (_META_NEXT_NUMBER, str(self.default_next_number)),
            (_META_LATEST_STICKY_MESSAGE_ID, ""),
            (_META_LATEST_STICKY_ENTRY_NUMBER, ""),
        )
        with self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                defaults,
            )
            self._conn.execute(
                "DELETE FROM meta WHERE key IN ('enabled', 'confessions_channel_id')"
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ConfessionsStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _get_meta(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def _set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO meta (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> ConfessionEntry:
        return ConfessionEntry(
            number=int(row["number"]),
            kind=str(row["kind"]),
            guild_id=int(row["guild_id"]),
            channel_id=int(row["channel_id"]),
            message_id=int(row["message_id"]),
            thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,
            parent_number=int(row["parent_number"]) if row["parent_number"] is not None else None,
            content=str(row["content"] or ""),
            has_image=bool(row["has_image"]),
            created_at=float(row["created_at"]),
            deleted_at=float(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    @staticmethod
    def _row_to_poll(row: sqlite3.Row) -> PollRecord:
        raw_options = json.loads(row["options_json"])
        options = tuple(str(opt) for opt in raw_options)
        return PollRecord(
            entry_number=int(row["entry_number"]),
            question=str(row["question"]),
            options=options,
            ends_at=float(row["ends_at"]),
            ended=bool(row["ended"]),
            message_id=int(row["message_id"]),
            channel_id=int(row["channel_id"]),
        )

    # ------------------------------------------------------------------
    # Meta & shared counter
    # ------------------------------------------------------------------

    def get_next_number(self) -> int:
        raw = self._get_meta(_META_NEXT_NUMBER)
        return int(raw) if raw is not None and raw.strip() else self.default_next_number

    def set_next_number(self, next_number: int) -> int:
        value = int(next_number)
        if value < 1:
            raise ValueError("next_number must be >= 1")
        self._set_meta(_META_NEXT_NUMBER, str(value))
        return value

    def allocate_number(self) -> int:
        """Atomically read and increment the shared confession/poll/reply counter."""
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                (_META_NEXT_NUMBER, str(self.default_next_number)),
            )
            self._conn.execute(
                """
                UPDATE meta
                SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
                WHERE key = ?
                """,
                (_META_NEXT_NUMBER,),
            )
            row = self._conn.execute(
                "SELECT CAST(value AS INTEGER) AS next_val FROM meta WHERE key = ?",
                (_META_NEXT_NUMBER,),
            ).fetchone()
            assert row is not None
            return int(row["next_val"]) - 1

    def get_highest_entry_number(self) -> int | None:
        row = self._conn.execute("SELECT MAX(number) AS max_num FROM entries").fetchone()
        if row is None or row["max_num"] is None:
            return None
        return int(row["max_num"])

    def get_latest_sticky(self) -> tuple[int | None, int | None]:
        msg_id = _parse_optional_int(self._get_meta(_META_LATEST_STICKY_MESSAGE_ID))
        entry_num = _parse_optional_int(self._get_meta(_META_LATEST_STICKY_ENTRY_NUMBER))
        return msg_id, entry_num

    def set_latest_sticky(self, message_id: int | None, entry_number: int | None) -> None:
        msg_val = "" if message_id is None else str(int(message_id))
        num_val = "" if entry_number is None else str(int(entry_number))
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO meta (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (
                    (_META_LATEST_STICKY_MESSAGE_ID, msg_val),
                    (_META_LATEST_STICKY_ENTRY_NUMBER, num_val),
                ),
            )

    # ------------------------------------------------------------------
    # Entries
    # ------------------------------------------------------------------

    def save_entry(
        self,
        number: int,
        kind: str,
        guild_id: int,
        channel_id: int,
        message_id: int,
        content: str = "",
        has_image: bool = False,
        thread_id: int | None = None,
        parent_number: int | None = None,
        created_at: float | None = None,
    ) -> ConfessionEntry:
        if kind not in VALID_ENTRY_KINDS:
            raise ValueError(f"Invalid entry kind: {kind!r}")
        ts = float(time.time() if created_at is None else created_at)
        num = int(number)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO entries (
                    number, kind, guild_id, channel_id, message_id,
                    thread_id, parent_number, content,
                    has_image, created_at, deleted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    num,
                    kind,
                    int(guild_id),
                    int(channel_id),
                    int(message_id),
                    int(thread_id) if thread_id is not None else None,
                    int(parent_number) if parent_number is not None else None,
                    str(content or ""),
                    1 if has_image else 0,
                    ts,
                ),
            )
        entry = self.get_entry(num)
        assert entry is not None
        return entry

    def get_entry(self, number: int) -> ConfessionEntry | None:
        row = self._conn.execute(
            """
            SELECT number, kind, guild_id, channel_id, message_id,
                   thread_id, parent_number, content,
                   has_image, created_at, deleted_at
            FROM entries
            WHERE number = ?
            """,
            (int(number),),
        ).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def get_entry_by_message_id(self, message_id: int) -> ConfessionEntry | None:
        row = self._conn.execute(
            """
            SELECT number, kind, guild_id, channel_id, message_id,
                   thread_id, parent_number, content,
                   has_image, created_at, deleted_at
            FROM entries
            WHERE message_id = ?
            """,
            (int(message_id),),
        ).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def is_reply_thread_for_channel(
        self,
        guild_id: int,
        channel_id: int,
        thread_id: int,
    ) -> bool:
        row = self._conn.execute(
            """
            SELECT 1
            FROM entries
            WHERE guild_id = ? AND channel_id = ? AND thread_id = ?
            LIMIT 1
            """,
            (int(guild_id), int(channel_id), int(thread_id)),
        ).fetchone()
        return row is not None

    def set_entry_thread_id(self, number: int, thread_id: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE entries SET thread_id = ? WHERE number = ?",
                (int(thread_id), int(number)),
            )

    def mark_entry_deleted(self, number: int, deleted_at: float | None = None) -> bool:
        ts = float(time.time() if deleted_at is None else deleted_at)
        with self._conn:
            cursor = self._conn.execute(
                """
                UPDATE entries
                SET deleted_at = ?
                WHERE number = ? AND deleted_at IS NULL
                """,
                (ts, int(number)),
            )
            return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # Polls & anonymous votes
    # ------------------------------------------------------------------

    def create_poll(
        self,
        entry_number: int,
        question: str,
        options: Sequence[str],
        ends_at: float,
        message_id: int,
        channel_id: int,
    ) -> PollRecord:
        opts = [str(opt).strip() for opt in options]
        if not (2 <= len(opts) <= 5) or any(not opt for opt in opts):
            raise ValueError("Polls must have between 2 and 5 non-empty options.")
        num = int(entry_number)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO polls (
                    entry_number, question, options_json, ends_at,
                    ended, message_id, channel_id
                )
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    num,
                    str(question).strip(),
                    json.dumps(opts),
                    float(ends_at),
                    int(message_id),
                    int(channel_id),
                ),
            )
        poll = self.get_poll(num)
        assert poll is not None
        return poll

    def get_poll(self, entry_number: int) -> PollRecord | None:
        row = self._conn.execute(
            """
            SELECT entry_number, question, options_json, ends_at,
                   ended, message_id, channel_id
            FROM polls
            WHERE entry_number = ?
            """,
            (int(entry_number),),
        ).fetchone()
        return self._row_to_poll(row) if row is not None else None

    def get_poll_by_message_id(self, message_id: int) -> PollRecord | None:
        row = self._conn.execute(
            """
            SELECT entry_number, question, options_json, ends_at,
                   ended, message_id, channel_id
            FROM polls
            WHERE message_id = ?
            """,
            (int(message_id),),
        ).fetchone()
        return self._row_to_poll(row) if row is not None else None

    def record_vote(
        self,
        entry_number: int,
        voter_id: int,
        option_index: int,
        *,
        voted_at: float | None = None,
    ) -> tuple[bool, list[int]]:
        """Record or change a user's single anonymous vote on an active poll.

        Returns ``(is_new_or_changed, vote_counts_per_option)``.
        Raises ``ValueError`` if the poll is missing, deleted, ended, or ``option_index`` is out of range.
        """
        num = int(entry_number)
        uid = int(voter_id)
        idx = int(option_index)
        ts = float(time.time() if voted_at is None else voted_at)

        poll = self.get_poll(num)
        if poll is None:
            raise ValueError(f"Poll #{num} does not exist.")
        entry = self.get_entry(num)
        if entry is not None and entry.is_deleted:
            raise ValueError(f"Poll #{num} has been deleted.")
        if poll.ended:
            raise ValueError(f"Poll #{num} has already ended.")
        if not (0 <= idx < len(poll.options)):
            raise ValueError(f"Option index {idx} out of range for poll #{num}.")

        with self._conn:
            existing = self._conn.execute(
                """
                SELECT option_index
                FROM poll_votes
                WHERE entry_number = ? AND voter_id = ?
                """,
                (num, uid),
            ).fetchone()

            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO poll_votes (entry_number, voter_id, option_index, voted_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (num, uid, idx, ts),
                )
                changed = True
            elif int(existing["option_index"]) != idx:
                self._conn.execute(
                    """
                    UPDATE poll_votes
                    SET option_index = ?, voted_at = ?
                    WHERE entry_number = ? AND voter_id = ?
                    """,
                    (idx, ts, num, uid),
                )
                changed = True
            else:
                changed = False

        return changed, self.get_poll_vote_counts(num)

    def get_poll_vote_counts(self, entry_number: int) -> list[int]:
        poll = self.get_poll(int(entry_number))
        if poll is None:
            return []
        counts = [0] * len(poll.options)
        rows = self._conn.execute(
            """
            SELECT option_index, COUNT(*) AS cnt
            FROM poll_votes
            WHERE entry_number = ?
            GROUP BY option_index
            """,
            (poll.entry_number,),
        ).fetchall()
        for row in rows:
            idx = int(row["option_index"])
            if 0 <= idx < len(counts):
                counts[idx] = int(row["cnt"])
        return counts

    def list_due_polls(self, now: float | None = None) -> list[PollRecord]:
        cutoff = float(time.time() if now is None else now)
        rows = self._conn.execute(
            """
            SELECT entry_number, question, options_json, ends_at,
                   ended, message_id, channel_id
            FROM polls
            WHERE ended = 0 AND ends_at <= ?
            ORDER BY ends_at ASC, entry_number ASC
            """,
            (cutoff,),
        ).fetchall()
        return [self._row_to_poll(row) for row in rows]

    def list_active_polls(self) -> list[PollRecord]:
        rows = self._conn.execute(
            """
            SELECT entry_number, question, options_json, ends_at,
                   ended, message_id, channel_id
            FROM polls
            WHERE ended = 0
            ORDER BY ends_at ASC, entry_number ASC
            """
        ).fetchall()
        return [self._row_to_poll(row) for row in rows]

    def mark_poll_ended(self, entry_number: int) -> bool:
        with self._conn:
            cursor = self._conn.execute(
                "UPDATE polls SET ended = 1 WHERE entry_number = ? AND ended = 0",
                (int(entry_number),),
            )
            return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # Status summary
    # ------------------------------------------------------------------

    def get_status_summary(
        self,
        guild_id: int,
        *,
        channel_id: int | None = None,
    ) -> dict[str, int | None]:
        gid = int(guild_id)
        sticky_msg_id, sticky_entry_num = self.get_latest_sticky()
        active_polls_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM polls WHERE ended = 0"
        ).fetchone()
        entries_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM entries WHERE guild_id = ?",
            (gid,),
        ).fetchone()
        resolved_channel_id = self.confessions_channel_id if channel_id is None else int(channel_id)
        return {
            "next_number": self.get_next_number(),
            "confessions_channel_id": resolved_channel_id,
            "latest_sticky_message_id": sticky_msg_id,
            "latest_sticky_entry_number": sticky_entry_num,
            "active_polls": int(active_polls_row["cnt"]) if active_polls_row is not None else 0,
            "total_entries": int(entries_row["cnt"]) if entries_row is not None else 0,
        }
