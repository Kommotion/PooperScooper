"""Unit tests for manual naughty list points, !naughty add, and batch apply script."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

from cogs.naughtylist import MTS_GUILD_ID, NaughtyList, rank_reveal
from cogs.utils.constants import PROJECT_ROOT
from cogs.utils.naughty_store import (
    MANUAL_MAX_ABS_POINTS,
    MANUAL_REASON_MAX_LEN,
    BatchConflictError,
    MemberScore,
    NaughtyStore,
)
from cogs.utils.stats_schedule import LA
from tests.test_naughty_list import (
    FIRST_MENACE_ROLE,
    NON_MENACE_ROLE,
    FakeBot,
    FakeGuild,
    FakeMember,
    _bind_cog_commands,
    _make_ctx,
    _mentions_none,
)


def _load_apply_script():
    script_path = PROJECT_ROOT / "scripts" / "naughty_apply_points.py"
    spec = importlib.util.spec_from_file_location("naughty_apply_points", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_add_manual_scores_and_validation(tmp_path):
    store = NaughtyStore(tmp_path / "manual.sqlite3")
    try:
        day = date(2026, 12, 10)
        store.touch_active(MTS_GUILD_ID, 101, day)
        store.add_signal(MTS_GUILD_ID, 101, day, "profanity", 2)  # 2 pts

        row_id_1 = store.add_manual(MTS_GUILD_ID, 101, 5, "roasted Angel build")
        row_id_2 = store.add_manual(MTS_GUILD_ID, 101, -2, "correction")
        row_id_3 = store.add_manual(MTS_GUILD_ID, 202, -4, "manual-only negative")
        assert row_id_1 < row_id_2 < row_id_3

        scores = store.scores(MTS_GUILD_ID)
        s101 = scores[101]
        assert isinstance(s101, MemberScore)
        assert s101.manual == 3
        assert s101.points == 5
        assert s101.signals == {"profanity": 2, "late_night": 0, "burst": 0, "emoji": 0}
        assert s101.dominant_signal() == "profanity"

        s202 = scores[202]
        assert s202.manual == -4
        assert s202.points == -4
        assert s202.active_days == 0
        assert s202.last_active_day is None

        all_entries = store.manual_entries(MTS_GUILD_ID)
        assert [e["id"] for e in all_entries] == [row_id_1, row_id_2, row_id_3]
        assert len(store.manual_entries(MTS_GUILD_ID, user_id=101)) == 2

        long_reason = "x" * (MANUAL_REASON_MAX_LEN + 50)
        store.add_manual(MTS_GUILD_ID, 303, 1, long_reason)
        u303_entries = store.manual_entries(MTS_GUILD_ID, user_id=303)
        assert len(str(u303_entries[0]["reason"])) == MANUAL_REASON_MAX_LEN

        for bad_pts in (0, MANUAL_MAX_ABS_POINTS + 1, -(MANUAL_MAX_ABS_POINTS + 1), True, 1.5, "3"):
            with pytest.raises(ValueError):
                store.add_manual(MTS_GUILD_ID, 101, bad_pts, "valid reason")  # type: ignore[arg-type]

        for bad_reason in ("", "   ", None, 123):
            with pytest.raises(ValueError):
                store.add_manual(MTS_GUILD_ID, 101, 2, bad_reason)  # type: ignore[arg-type]
    finally:
        store.close()


def test_manual_points_affect_rank_reveal(tmp_path):
    store = NaughtyStore(tmp_path / "reveal.sqlite3")
    try:
        day = date(2026, 12, 20)
        for uid, prof in ((1, 5), (2, 4), (3, 3), (4, 1)):
            store.touch_active(MTS_GUILD_ID, uid, day)
            store.add_signal(MTS_GUILD_ID, uid, day, "profanity", prof)
        # User 5 is manual-only (never active) -> should not appear in rank_reveal.
        store.add_manual(MTS_GUILD_ID, 5, 25, "manual only")
        # Boost user 4 from 1 pt to 11 pts -> pushes into top 3 (#1).
        store.add_manual(MTS_GUILD_ID, 4, 10, "tip boost")
        # Drop user 1 from 5 pts to 1 pt -> drops out of top 3 into nicest.
        store.add_manual(MTS_GUILD_ID, 1, -4, "correction")

        eligible = {1, 2, 3, 4, 5}
        top3, nicest = rank_reveal(
            store.scores(MTS_GUILD_ID),
            reveal_day=date(2026, 12, 24),
            eligible_ids=eligible,
        )
        assert [item.user_id for item in top3] == [4, 2, 3]
        assert nicest is not None and nicest.user_id == 1
    finally:
        store.close()


def test_naughty_add_command_and_status(tmp_path):
    store = NaughtyStore(tmp_path / "cmd.sqlite3")
    try:
        m_eligible = FakeMember(401, name="Angel", roles=[FIRST_MENACE_ROLE])
        m_ineligible = FakeMember(402, name="Outsider", roles=[NON_MENACE_ROLE])
        guild = FakeGuild(members=[m_eligible, m_ineligible])
        bot = FakeBot(guild=guild)
        cog = NaughtyList(
            bot,
            store=store,
            now_fn=lambda: datetime(2026, 12, 10, 14, 0, tzinfo=LA),
        )
        _bind_cog_commands(cog)

        add_cmd = cog.naughty.get_command("add")
        assert add_cmd is not None

        async def run():
            # Non-owner gets no reply and adds nothing
            ctx_non_owner = _make_ctx(bot, cog, owner=False, command=add_cmd)
            await add_cmd.callback(cog, ctx_non_owner, "<@401>", "+3", reason="nope")
            ctx_non_owner.reply.assert_not_awaited()
            assert store.manual_entries(MTS_GUILD_ID) == []

            # Unknown member
            ctx_unknown = _make_ctx(bot, cog, owner=True, command=add_cmd)
            await add_cmd.callback(cog, ctx_unknown, "<@999>", "+3", reason="missing")
            assert "Couldn't find" in ctx_unknown.reply.await_args.args[0]
            assert store.manual_entries(MTS_GUILD_ID) == []

            # Non-eligible member
            ctx_inelig = _make_ctx(bot, cog, owner=True, command=add_cmd)
            await add_cmd.callback(cog, ctx_inelig, "402", "+3", reason="no role")
            assert "not an eligible" in ctx_inelig.reply.await_args.args[0].lower()
            assert store.manual_entries(MTS_GUILD_ID) == []

            # Bad, zero, too large points, missing reason
            for pts_arg in ("abc", "0", str(MANUAL_MAX_ABS_POINTS + 1), str(-(MANUAL_MAX_ABS_POINTS + 1))):
                ctx_bad_pts = _make_ctx(bot, cog, owner=True, command=add_cmd)
                await add_cmd.callback(cog, ctx_bad_pts, "<@!401>", pts_arg, reason="test")
                ctx_bad_pts.reply.assert_awaited_once()
                assert store.manual_entries(MTS_GUILD_ID) == []

            ctx_no_reason = _make_ctx(bot, cog, owner=True, command=add_cmd)
            await add_cmd.callback(cog, ctx_no_reason, "<@401>", "+3", reason="   ")
            assert "Usage:" in ctx_no_reason.reply.await_args.args[0]
            assert store.manual_entries(MTS_GUILD_ID) == []

            # Pause scoring; manual add must still work
            store.enable(MTS_GUILD_ID, datetime(2026, 12, 5, 10, 0, tzinfo=LA))
            store.disable(MTS_GUILD_ID)

            ctx_ok = _make_ctx(bot, cog, owner=True, command=add_cmd)
            await add_cmd.callback(cog, ctx_ok, "<@401>", "+3", reason="roasted Angel build")
            ctx_ok.reply.assert_awaited_once()
            reply_text = ctx_ok.reply.await_args.args[0]
            reply_kwargs = ctx_ok.reply.await_args.kwargs
            assert "+3" in reply_text
            assert "Angel" in reply_text
            assert "<@401>" not in reply_text
            assert "3 pts" in reply_text
            assert "until they have been active" in reply_text
            assert reply_kwargs["mention_author"] is False
            assert _mentions_none(reply_kwargs["allowed_mentions"])

            # Negative correction works too
            ctx_neg = _make_ctx(bot, cog, owner=True, command=add_cmd)
            await add_cmd.callback(cog, ctx_neg, "401", "-1", reason="typo fix")
            assert "-1" in ctx_neg.reply.await_args.args[0]
            assert "2 pts" in ctx_neg.reply.await_args.args[0]

            # Status output includes manual=
            status_text = cog._format_status()
            assert "manual=2, days=0" in status_text

            # Group help lists add
            help_ctx = _make_ctx(bot, cog, owner=True, command=cog.naughty)
            await cog.naughty.callback(cog, help_ctx)
            assert "add <member> <points> <reason>" in help_ctx.reply.await_args.args[0]

        asyncio.run(run())
    finally:
        store.close()


def test_apply_manual_batch_atomicity_and_concurrency(tmp_path):
    db_path = tmp_path / "batch.sqlite3"
    store = NaughtyStore(db_path)
    try:
        entries_a = [
            {"user_id": 101, "points": 4, "reason": "tip 1"},
            {"user_id": 102, "points": -2, "reason": "correction"},
        ]
        res1 = store.apply_manual_batch(MTS_GUILD_ID, "wk-2026-12-13", entries_a)
        assert res1.status == "applied"
        assert res1.inserted == 2
        assert res1.total_points == 2

        # Re-run same batch -> already_applied, totals unchanged
        res2 = store.apply_manual_batch(MTS_GUILD_ID, "wk-2026-12-13", entries_a)
        assert res2.status == "already_applied"
        assert res2.inserted == 0
        assert store.scores(MTS_GUILD_ID)[101].points == 4
        assert store.scores(MTS_GUILD_ID)[102].points == -2

        # Same batch id with different entries -> BatchConflictError, inserts nothing
        with pytest.raises(BatchConflictError):
            store.apply_manual_batch(
                MTS_GUILD_ID,
                "wk-2026-12-13",
                [{"user_id": 101, "points": 5, "reason": "tip 1"}],
            )
        assert len(store.manual_entries(MTS_GUILD_ID)) == 2

        # Invalid entry rolls back whole batch (no partial rows, no batch row)
        with pytest.raises(ValueError) as exc_info:
            store.apply_manual_batch(
                MTS_GUILD_ID,
                "wk-bad",
                [
                    {"user_id": 103, "points": 2, "reason": "ok"},
                    {"user_id": 104, "points": 0, "reason": "secret bad reason"},
                ],
            )
        assert "1" in str(exc_info.value)
        assert "secret bad reason" not in str(exc_info.value)
        assert 103 not in store.scores(MTS_GUILD_ID)

        # Second batch id applies alongside first
        res_b = store.apply_manual_batch(
            MTS_GUILD_ID,
            "wk-2026-12-20",
            [{"user_id": 101, "points": 3, "reason": "tip 2"}],
        )
        assert res_b.status == "applied"
        assert store.scores(MTS_GUILD_ID)[101].points == 7

        # WAL concurrent reader does not block apply
        reader = sqlite3.connect(db_path)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM naughty_manual").fetchone()
            res_c = store.apply_manual_batch(
                MTS_GUILD_ID,
                "wk-wal-read",
                [{"user_id": 105, "points": 1, "reason": "while reading"}],
            )
            assert res_c.status == "applied"
        finally:
            reader.rollback()
            reader.close()

        # Concurrent writer holding BEGIN IMMEDIATE causes OperationalError with no partial rows
        store._conn.execute("PRAGMA busy_timeout=100;")
        writer = sqlite3.connect(db_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError):
                store.apply_manual_batch(
                    MTS_GUILD_ID,
                    "wk-locked",
                    [{"user_id": 106, "points": 2, "reason": "blocked"}],
                )
            assert 106 not in store.scores(MTS_GUILD_ID)
        finally:
            writer.rollback()
            writer.close()
    finally:
        store.close()


def test_naughty_apply_points_script(tmp_path, capsys):
    mod = _load_apply_script()
    db_path = tmp_path / "script.sqlite3"
    json_path = tmp_path / "points.json"
    payload = [
        {"user_id": 501, "points": 5, "reason": "manual boost"},
        {"user_id": "502", "points": -2, "reason": "manual deduction"},
    ]
    json_path.write_text(json.dumps(payload), encoding="utf-8")

    # Dry run writes nothing
    rc_dry = mod.main(["--batch-id", "wk-1", "--file", str(json_path), "--db", str(db_path)])
    assert rc_dry == 0
    out_dry = capsys.readouterr().out
    assert "DRY RUN" in out_dry
    assert not db_path.exists()

    # Commit applies
    rc_commit = mod.main(["--batch-id", "wk-1", "--file", str(json_path), "--db", str(db_path), "--commit"])
    assert rc_commit == 0
    out_commit = capsys.readouterr().out
    assert "status=applied" in out_commit

    store = NaughtyStore(db_path)
    try:
        assert len(store.manual_entries(MTS_GUILD_ID)) == 2
        assert store.scores(MTS_GUILD_ID)[501].points == 5
        assert store.scores(MTS_GUILD_ID)[502].points == -2
    finally:
        store.close()

    # Second commit is a no-op exit 0
    rc_again = mod.main(["--batch-id", "wk-1", "--file", str(json_path), "--db", str(db_path), "--commit"])
    assert rc_again == 0
    out_again = capsys.readouterr().out
    assert "status=already_applied" in out_again

    # Conflict returns 3
    conflict_path = tmp_path / "conflict.json"
    conflict_path.write_text(json.dumps([{"user_id": 501, "points": 1, "reason": "different"}]), encoding="utf-8")
    rc_conflict = mod.main(["--batch-id", "wk-1", "--file", str(conflict_path), "--db", str(db_path), "--commit"])
    assert rc_conflict == 3
    capsys.readouterr()

    # Bad JSON returns 2
    bad_json_path = tmp_path / "bad.json"
    bad_json_path.write_text("{not json", encoding="utf-8")
    rc_bad_json = mod.main(["--batch-id", "wk-2", "--file", str(bad_json_path), "--db", str(db_path)])
    assert rc_bad_json == 2
    capsys.readouterr()

    # Invalid entry returns 2
    invalid_entry_path = tmp_path / "invalid.json"
    invalid_entry_path.write_text(json.dumps([{"user_id": 501, "points": 0, "reason": "zero"}]), encoding="utf-8")
    rc_invalid = mod.main(["--batch-id", "wk-2", "--file", str(invalid_entry_path), "--db", str(db_path)])
    assert rc_invalid == 2
    capsys.readouterr()
