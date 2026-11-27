"""LockedJsonFile stale-lock expiry and normal read/write behavior."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from cogs.utils.json_store import LockedJsonFile


def test_read_write_update_without_a_lock(tmp_path: Path):
    store = LockedJsonFile(tmp_path / "data.json", default=dict, indent=2)
    assert store.read() == {}
    store.write({"a": 1})
    assert store.read() == {"a": 1}
    result = store.update(lambda data: {**data, "b": 2})
    assert result == {"a": 1, "b": 2}
    assert store.read() == {"a": 1, "b": 2}


def test_stale_lock_is_expired_and_write_proceeds(tmp_path: Path):
    path = tmp_path / "data.json"
    store = LockedJsonFile(path, default=dict, lock_timeout=0.2, lock_stale=0.05)
    store.lock_path.write_text("", encoding="utf-8")
    stale_age = time.time() - 5
    # Make the leftover lock look old.
    os_utime = store.lock_path.stat()
    import os

    os.utime(store.lock_path, (stale_age, stale_age))
    assert store.lock_path.exists()
    store.write({"ok": True})
    assert path.read_text(encoding="utf-8")
    assert not store.lock_path.exists()
    assert store.read() == {"ok": True}
    del os_utime


def test_fresh_lock_is_not_stolen(tmp_path: Path):
    path = tmp_path / "data.json"
    store = LockedJsonFile(path, default=dict, lock_timeout=0.15, lock_stale=30.0)
    store.lock_path.write_text("", encoding="utf-8")
    with pytest.raises(TimeoutError):
        store.read()
    assert store.lock_path.exists()
