"""Safely apply manual naughty list points from a JSON batch file.

Designed to run alongside the live bot using SQLite WAL mode and busy_timeout.
Defaults to dry-run mode (read-only inspection, writes nothing). Pass ``--commit``
to atomically apply the batch via ``NaughtyStore.apply_manual_batch``.

Examples:
  python scripts/naughty_apply_points.py --batch-id wk-2026-12-13 --file points.json
  python scripts/naughty_apply_points.py --batch-id wk-2026-12-13 --file points.json --commit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cogs.naughtylist import MTS_GUILD_ID
from cogs.utils.naughty_store import (
    _BATCH_ID_RE,
    DEFAULT_DB_PATH,
    SIGNALS,
    WEIGHTS,
    BatchConflictError,
    NaughtyStore,
    _parse_int_id,
    _validate_manual_entry,
)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate and optionally apply manual naughty list points.",
    )
    parser.add_argument("--batch-id", required=True, help="Unique batch identifier (1-64 chars: A-Za-z0-9_-).")
    parser.add_argument("--file", required=True, help="Path to JSON list of {user_id, points, reason}, or '-' for stdin.")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to naughty_list.sqlite3.")
    parser.add_argument("--guild-id", type=int, default=MTS_GUILD_ID, help="Target guild ID.")
    parser.add_argument("--commit", action="store_true", help="Write changes to the database (default is dry run).")
    return parser.parse_args(list(argv) if argv is not None else None)


def _load_entries(file_arg: str) -> list[dict[str, object]]:
    if file_arg == "-":
        raw_text = sys.stdin.read()
    else:
        path = Path(file_arg)
        raw_text = path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    if not isinstance(data, list):
        raise ValueError("JSON root must be a list of entry objects")
    return data


def _validate_and_normalize(
    batch_id: str,
    entries: Sequence[object],
) -> tuple[list[dict[str, object]], str, int]:
    if not isinstance(batch_id, str) or not _BATCH_ID_RE.fullmatch(batch_id):
        raise ValueError("batch_id must be 1-64 characters of letters, digits, dash, or underscore")
    normalized_dicts: list[dict[str, object]] = []
    canonical_rows: list[list[object]] = []
    total_points = 0
    for idx, item in enumerate(entries):
        if not isinstance(item, Mapping):
            raise ValueError(f"Invalid entry at index {idx}: must be an object")
        if "user_id" not in item or "points" not in item or "reason" not in item:
            raise ValueError(f"Invalid entry at index {idx}: missing required fields")
        try:
            uid = _parse_int_id(item["user_id"], "user_id")
            pts, cleaned_reason = _validate_manual_entry(item["points"], item["reason"])
        except ValueError as exc:
            msg = str(exc)
            if "reason" in msg:
                raise ValueError(f"Invalid entry at index {idx}: invalid reason") from exc
            raise ValueError(f"Invalid entry at index {idx}: {msg}") from exc
        normalized_dicts.append({"user_id": uid, "points": pts, "reason": cleaned_reason})
        canonical_rows.append([uid, pts, cleaned_reason])
        total_points += pts

    canonical = json.dumps(canonical_rows, separators=(",", ":"), ensure_ascii=False)
    entries_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return normalized_dicts, entries_hash, total_points


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _read_existing_state(
    db_path: Path,
    guild_id: int,
    batch_id: str,
) -> tuple[dict[int, int], str | None]:
    """Read current per-user total points and existing batch hash via read-only connection."""
    if not db_path.exists():
        return {}, None
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        totals: dict[int, int] = {}
        if _table_exists(conn, "naughty_daily"):
            rows = conn.execute(
                """
                SELECT user_id, signal, SUM(count) AS total
                FROM naughty_daily
                WHERE guild_id = ?
                GROUP BY user_id, signal
                """,
                (guild_id,),
            ).fetchall()
            for row in rows:
                sig = str(row["signal"])
                if sig in WEIGHTS and sig in SIGNALS:
                    uid = int(row["user_id"])
                    totals[uid] = totals.get(uid, 0) + int(row["total"]) * int(WEIGHTS[sig])
        if _table_exists(conn, "naughty_manual"):
            rows = conn.execute(
                """
                SELECT user_id, SUM(points) AS total
                FROM naughty_manual
                WHERE guild_id = ?
                GROUP BY user_id
                """,
                (guild_id,),
            ).fetchall()
            for row in rows:
                uid = int(row["user_id"])
                totals[uid] = totals.get(uid, 0) + int(row["total"])
        existing_hash: str | None = None
        if _table_exists(conn, "naughty_batch"):
            batch_row = conn.execute(
                "SELECT entries_hash FROM naughty_batch WHERE guild_id = ? AND batch_id = ?",
                (guild_id, batch_id),
            ).fetchone()
            if batch_row is not None:
                existing_hash = str(batch_row["entries_hash"])
        return totals, existing_hash
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        raw_entries = _load_entries(args.file)
        entries, entries_hash, total_points = _validate_and_normalize(args.batch_id, raw_entries)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error reading input file: {exc}", file=sys.stderr)
        return 2

    db_path = Path(args.db)
    guild_id = int(args.guild_id)

    if not args.commit:
        try:
            running_totals, existing_hash = _read_existing_state(db_path, guild_id, args.batch_id)
        except sqlite3.Error as exc:
            print(f"Database error: {exc}", file=sys.stderr)
            return 1

        if existing_hash is not None:
            if existing_hash != entries_hash:
                print(
                    f"Batch conflict: batch_id={args.batch_id} was already applied with different entries",
                    file=sys.stderr,
                )
                return 3
            print(
                f"DRY RUN batch_id={args.batch_id} status=already_applied inserted=0 total_points={total_points}"
            )
            return 0

        print(
            f"DRY RUN batch_id={args.batch_id} status=would_apply entries={len(entries)} total_points={total_points}"
        )
        for item in entries:
            uid = int(item["user_id"])
            pts = int(item["points"])
            running_totals[uid] = running_totals.get(uid, 0) + pts
            print(
                f"  user_id={uid} points={pts:+d} new_total={running_totals[uid]} reason={item['reason']}"
            )
        return 0

    store: NaughtyStore | None = None
    try:
        store = NaughtyStore(db_path)
        result = store.apply_manual_batch(guild_id, args.batch_id, entries)
    except BatchConflictError as exc:
        print(f"Batch conflict: {exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()

    print(
        f"COMMIT batch_id={result.batch_id} status={result.status} "
        f"inserted={result.inserted} total_points={result.total_points}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
