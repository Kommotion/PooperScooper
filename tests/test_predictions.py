"""Unit tests for the MTS 2027 Predictions Time Capsule cog, store, and board renderer."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView
from PIL import Image
import pytest

from cogs.predictions import (
    MAX_PREDICTION_LENGTH,
    MTS_GENERAL_CHANNEL_ID,
    MTS_GUILD_ID,
    ROUNDUP_AT,
    ROUNDUP_SPEC,
    SUBMISSIONS_CUTOFF_AT,
    UNSEAL_AT,
    UNSEAL_SPEC,
    Predictions,
    _build_prediction_teaser,
    _is_continuation_content,
)
from cogs.utils.constants import DATA_DIR
from cogs.utils.predictions_board import (
    DEFAULT_MAX_PAGE_HEIGHT,
    GUILD_ICON_HEADER_EXTRA,
    BoardEntry,
    choose_columns,
    extract_initials,
    render_predictions_board,
)
from cogs.utils.predictions_store import (
    DEFAULT_DB_PATH,
    REVEAL_KEY_ROUNDUP,
    REVEAL_KEY_UNSEAL,
    PredictionsStore,
)
from cogs.utils.stats_schedule import LA
from PooperScooper import _HALLOWEEN_EXTENSIONS, initial_extensions


def _make_png_bytes(
    color: tuple[int, int, int] = (200, 120, 40),
    size: tuple[int, int] = (128, 128),
    mode: str = "RGB",
) -> bytes:
    fill = color + (180,) if mode == "RGBA" else color
    img = Image.new(mode, size, fill)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _mentions_none(allowed: discord.AllowedMentions | None) -> bool:
    assert allowed is not None
    return (
        allowed.everyone is False
        and allowed.roles is False
        and allowed.users is False
        and allowed.replied_user is False
    )


class FakeAvatar:
    def __init__(self, payload: bytes | None = None, *, fail: bool = False) -> None:
        self.payload = payload if payload is not None else _make_png_bytes()
        self.fail = fail

    def with_size(self, _size: int):
        return self

    def with_format(self, _fmt: str):
        return self

    async def read(self) -> bytes:
        if self.fail:
            raise RuntimeError("avatar fetch failed")
        return self.payload


class FakeMember:
    def __init__(
        self,
        user_id: int,
        *,
        name: str | None = None,
        display_name: str | None = None,
        avatar: FakeAvatar | None = None,
    ) -> None:
        self.id = user_id
        self.name = name or f"user_{user_id}"
        self.display_name = display_name or self.name
        self.global_name = self.display_name
        self.display_avatar = avatar
        self.guild_avatar = None
        self.avatar = avatar


class FakeMessage:
    def __init__(
        self,
        message_id: int,
        *,
        author: object = None,
        content: str = "",
        created_at: datetime | None = None,
    ) -> None:
        self.id = message_id
        self.author = author
        self.content = content
        self.created_at = created_at


class FakeTextChannel:
    def __init__(
        self,
        channel_id: int,
        name: str = "general",
        *,
        history_messages: list[FakeMessage] | None = None,
        history_fail: Exception | None = None,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.sent: list[dict] = []
        self._next_id = 8000
        self.fail: Exception | None = None
        self.history_messages: list[FakeMessage] = list(history_messages or [])
        self.history_fail: Exception | None = history_fail
        self.history_calls: list[int] = []

    async def send(self, content=None, **kwargs):
        if self.fail is not None:
            raise self.fail
        self._next_id += 1
        record = {"content": content, **kwargs}
        self.sent.append(record)
        return FakeMessage(self._next_id)

    async def history(self, *, limit: int = 50):
        self.history_calls.append(limit)
        if self.history_fail is not None:
            raise self.history_fail
        for msg in self.history_messages[:limit]:
            yield msg


class FakeGuild:
    def __init__(
        self,
        guild_id: int = MTS_GUILD_ID,
        *,
        members=None,
        text_channels=None,
        icon=None,
    ) -> None:
        self.id = guild_id
        self.members: dict[int, FakeMember] = {m.id: m for m in (members or [])}
        self.text_channels = list(text_channels or [])
        self._channels = {ch.id: ch for ch in self.text_channels}
        self.icon = icon

    def get_member(self, user_id: int):
        return self.members.get(int(user_id))

    def get_channel(self, channel_id: int):
        return self._channels.get(int(channel_id))


_UNSET = object()


class FakeBot:
    def __init__(
        self,
        *,
        guild: FakeGuild | None = None,
        channels=None,
        user: object = _UNSET,
        block_ready: bool = False,
    ) -> None:
        self.guild = guild
        self._guilds = {guild.id: guild} if guild is not None else {}
        self.channels = dict(channels or {})
        self.user = (
            SimpleNamespace(id=555555, name="PooperScooper", bot=True)
            if user is _UNSET
            else user
        )
        self.is_owner = AsyncMock(return_value=False)
        self._block_ready = block_ready
        self._ready_event: asyncio.Event | None = None

    async def wait_until_ready(self) -> None:
        if not self._block_ready:
            return
        if self._ready_event is None:
            self._ready_event = asyncio.Event()
        await self._ready_event.wait()

    def get_guild(self, guild_id: int):
        return self._guilds.get(int(guild_id))

    def get_channel(self, channel_id: int):
        return self.channels.get(int(channel_id))

    async def fetch_channel(self, channel_id: int):
        ch = self.channels.get(int(channel_id))
        if ch is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        return ch


class FakeInteractionResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.defer_kwargs: dict | None = None
        self.messages: list[dict] = []

    def is_done(self) -> bool:
        return self.deferred or bool(self.messages)

    async def defer(self, **kwargs) -> None:
        self.deferred = True
        self.defer_kwargs = kwargs

    async def send_message(self, content=None, **kwargs) -> None:
        self.messages.append({"content": content, **kwargs})


class FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send(self, content=None, **kwargs) -> None:
        self.messages.append({"content": content, **kwargs})


def _make_interaction(
    user: FakeMember,
    *,
    guild_id: int | None = MTS_GUILD_ID,
) -> SimpleNamespace:
    guild = None if guild_id is None else SimpleNamespace(id=guild_id)
    return SimpleNamespace(
        user=user,
        guild=guild,
        guild_id=guild_id,
        response=FakeInteractionResponse(),
        followup=FakeFollowup(),
    )


def _all_replies(interaction: SimpleNamespace) -> list[dict]:
    return [*interaction.response.messages, *interaction.followup.messages]


def _make_ctx(
    bot: FakeBot,
    cog: Predictions,
    *,
    owner: bool,
    command,
    author: FakeMember | None = None,
    channel: FakeTextChannel | None = None,
    subcommand_passed: str | None = None,
) -> SimpleNamespace:
    bot.is_owner = AsyncMock(return_value=owner)
    actor = author or FakeMember(42, name="Owner")
    invoked = channel or FakeTextChannel(777, "admin-chat")
    return SimpleNamespace(
        author=actor,
        guild=bot.guild,
        channel=invoked,
        bot=bot,
        cog=cog,
        reply=AsyncMock(),
        send=AsyncMock(),
        prefix="!",
        view=StringView(""),
        command=command,
        invoked_parents=[],
        invoked_with=command.name,
        subcommand_passed=subcommand_passed,
    )


def _read_png(file_obj: discord.File) -> Image.Image:
    file_obj.fp.seek(0)
    raw = file_obj.fp.read()
    img = Image.open(BytesIO(raw))
    img.load()
    return img


def test_registration_and_command_shape():
    assert DEFAULT_DB_PATH == DATA_DIR / "predictions_2027.sqlite3"
    assert "cogs.predictions" in initial_extensions
    assert "cogs.predictions" not in _HALLOWEEN_EXTENSIONS

    app_cmds = list(Predictions.__cog_app_commands__)
    assert [cmd.name for cmd in app_cmds] == ["predict"]
    params = app_cmds[0].parameters
    assert len(params) == 1
    assert params[0].name == "prediction"
    assert params[0].required is False
    assert params[0].max_value == MAX_PREDICTION_LENGTH == 280

    cog = Predictions(FakeBot(), store=None, db_path=None) if False else None
    assert cog is None
    assert UNSEAL_AT == datetime(2027, 12, 27, 18, 0, 0, tzinfo=LA)
    assert UNSEAL_AT.weekday() == 0  # Monday
    assert Predictions.predictadmin.hidden is True
    assert set(Predictions.predictadmin.all_commands.keys()) == {"status", "preview", "reveal"}


def test_submit_update_validation_and_cutoff_timezone(tmp_path):
    store = PredictionsStore(tmp_path / "submit.sqlite3")
    try:
        current = [datetime(2026, 12, 28, 15, 0, 0, tzinfo=LA)]
        cog = Predictions(FakeBot(), store=store, now_fn=lambda: current[0])
        alice = FakeMember(101, name="alice", display_name="Alice")

        async def run():
            # Non-MTS guild and DM rejected ephemerally
            for gid in (123456789, None):
                inter = _make_interaction(alice, guild_id=gid)
                await cog.predict.callback(cog, inter, "Will not save")
                replies = _all_replies(inter)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert _mentions_none(replies[0]["allowed_mentions"])
                assert "menaces to sobriety" in replies[0]["content"].lower()
            assert store.count_predictions(MTS_GUILD_ID) == 0

            # Empty and whitespace rejected
            for bad in ("", "   \n\t  "):
                inter = _make_interaction(alice)
                await cog.predict.callback(cog, inter, bad)
                replies = _all_replies(inter)
                assert len(replies) == 1
                assert replies[0]["ephemeral"] is True
                assert "empty" in replies[0]["content"].lower()

            # 281 chars rejected
            inter_281 = _make_interaction(alice)
            await cog.predict.callback(cog, inter_281, "x" * 281)
            replies = _all_replies(inter_281)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "280" in replies[0]["content"]
            assert store.count_predictions(MTS_GUILD_ID) == 0

            # Exactly 280 chars (with surrounding whitespace) accepted and locked in
            exact_280 = "a" * 280
            inter_280 = _make_interaction(alice)
            await cog.predict.callback(cog, inter_280, f"   {exact_280}  ")
            replies = _all_replies(inter_280)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert _mentions_none(replies[0]["allowed_mentions"])
            assert "locked in" in replies[0]["content"].lower()
            assert exact_280 in replies[0]["content"]
            assert "Jan 1, 2027 at 12:00 PM PT" in replies[0]["content"]
            assert "Dec 31, 2026 at 11:59 PM PT" in replies[0]["content"]

            saved = store.get_prediction(MTS_GUILD_ID, alice.id)
            assert saved is not None
            assert saved.prediction == exact_280
            assert saved.display_name == "Alice"
            first_created = saved.created_at

            # Update at 23:59:59 PT Dec 31 (expressed in UTC: 2027-01-01 07:59:59 UTC)
            current[0] = datetime(2027, 1, 1, 7, 59, 59, tzinfo=timezone.utc)
            alice.display_name = "Alice NewName"
            inter_upd = _make_interaction(alice)
            await cog.predict.callback(cog, inter_upd, "MTS wins every lobby in 2027")
            replies = _all_replies(inter_upd)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "updated" in replies[0]["content"].lower()
            assert "MTS wins every lobby in 2027" in replies[0]["content"]

            updated = store.get_prediction(MTS_GUILD_ID, alice.id)
            assert updated is not None
            assert updated.prediction == "MTS wins every lobby in 2027"
            assert updated.display_name == "Alice NewName"
            assert updated.created_at == first_created
            assert updated.updated_at > first_created

            # Cutoff at exact midnight PT (2027-01-01 08:00:00 UTC) -> sealed
            current[0] = datetime(2027, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
            bob = FakeMember(102, name="bob", display_name="Bob")
            inter_sealed = _make_interaction(bob)
            await cog.predict.callback(cog, inter_sealed, "Too late!")
            replies = _all_replies(inter_sealed)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "sealed" in replies[0]["content"].lower()
            assert store.get_prediction(MTS_GUILD_ID, bob.id) is None

            # Also sealed using explicit LA datetime
            current[0] = SUBMISSIONS_CUTOFF_AT
            inter_sealed2 = _make_interaction(alice)
            await cog.predict.callback(cog, inter_sealed2, "Trying to edit after midnight")
            assert "sealed" in _all_replies(inter_sealed2)[0]["content"].lower()
            assert store.get_prediction(MTS_GUILD_ID, alice.id).prediction == "MTS wins every lobby in 2027"

        asyncio.run(run())
    finally:
        store.close()


def test_predict_no_args_before_and_after_reveal(tmp_path):
    store = PredictionsStore(tmp_path / "view.sqlite3")
    try:
        current = [datetime(2026, 12, 30, 12, 0, 0, tzinfo=LA)]
        alice = FakeMember(201, display_name="Alice", avatar=FakeAvatar(_make_png_bytes((40, 140, 220))))
        bob = FakeMember(202, display_name="Bob")
        guild = FakeGuild(members=[alice, bob])
        cog = Predictions(FakeBot(guild=guild), store=store, now_fn=lambda: current[0])

        async def run():
            # Alice submits a secret prediction
            store.upsert_prediction(
                MTS_GUILD_ID,
                alice.id,
                "SECRET_ALICE_PREDICTION_XYZ",
                display_name="Alice",
                when=current[0],
            )

            # Before reveal: Bob (no prediction) does NOT see Alice's prediction
            inter_bob = _make_interaction(bob)
            await cog.predict.callback(cog, inter_bob, None)
            replies = _all_replies(inter_bob)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "SECRET_ALICE_PREDICTION_XYZ" not in replies[0]["content"]
            assert "/predict" in replies[0]["content"]
            assert "files" not in replies[0]

            # Before reveal: Alice sees only her own prediction
            inter_alice = _make_interaction(alice)
            await cog.predict.callback(cog, inter_alice, None)
            replies = _all_replies(inter_alice)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "SECRET_ALICE_PREDICTION_XYZ" in replies[0]["content"]
            assert "files" not in replies[0]

            # Between cutoff (midnight) and reveal (noon) on Jan 1: STILL pre-reveal!
            current[0] = datetime(2027, 1, 1, 11, 59, 59, tzinfo=LA)
            inter_bob_wait = _make_interaction(bob)
            await cog.predict.callback(cog, inter_bob_wait, None)
            replies = _all_replies(inter_bob_wait)
            assert len(replies) == 1
            assert "SECRET_ALICE_PREDICTION_XYZ" not in replies[0]["content"]
            assert "files" not in replies[0]

            # After reveal (Jan 1, 2027 12:00 PM PT): attaches board PNG ephemerally
            current[0] = ROUNDUP_AT
            inter_after = _make_interaction(bob)
            await cog.predict.callback(cog, inter_after, None)
            assert inter_after.response.deferred is True
            assert inter_after.response.defer_kwargs["ephemeral"] is True
            replies = _all_replies(inter_after)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert _mentions_none(replies[0]["allowed_mentions"])
            files = replies[0]["files"]
            assert len(files) == 1
            img = _read_png(files[0])
            assert img.format == "PNG"
            assert img.width > 0 and img.height > 0

        asyncio.run(run())
    finally:
        store.close()


def test_predict_no_args_zero_predictions_after_reveal(tmp_path):
    store = PredictionsStore(tmp_path / "empty_after.sqlite3")
    try:
        cog = Predictions(FakeBot(), store=store, now_fn=lambda: ROUNDUP_AT + timedelta(hours=1))
        user = FakeMember(301, display_name="Viewer")

        async def run():
            inter = _make_interaction(user)
            await cog.predict.callback(cog, inter, None)
            replies = _all_replies(inter)
            assert len(replies) == 1
            assert replies[0]["ephemeral"] is True
            assert "no 2027 predictions" in replies[0]["content"].lower()
            assert "files" not in replies[0]

        asyncio.run(run())
    finally:
        store.close()


def test_sqlite_persistence_wal_and_idempotent_claims(tmp_path):
    db_path = tmp_path / "nested_dir" / "predictions_2027.sqlite3"
    t1 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=LA)
    t2 = datetime(2026, 12, 27, 11, 0, 0, tzinfo=LA)

    store1 = PredictionsStore(db_path)
    try:
        assert db_path.is_file()
        conn = sqlite3.connect(db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            conn.close()

        # Insert out of user_id order to verify stable ordering by (created_at, user_id)
        store1.upsert_prediction(MTS_GUILD_ID, 50, "Second by time", display_name="Fifty", when=t2)
        store1.upsert_prediction(MTS_GUILD_ID, 20, "First tie B", display_name="Twenty", when=t1)
        store1.upsert_prediction(MTS_GUILD_ID, 10, "First tie A", display_name="Ten", when=t1)

        assert store1.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is True
        assert store1.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is False
        assert store1.release_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP) is True
        assert store1.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is True
        store1.mark_reveal_posted(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT, [1111, 2222])
        assert store1.release_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP) is False

        assert store1.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_UNSEAL, UNSEAL_AT) is True
        store1.mark_reveal_skipped(MTS_GUILD_ID, REVEAL_KEY_UNSEAL, UNSEAL_AT)
        assert store1.release_reveal(MTS_GUILD_ID, REVEAL_KEY_UNSEAL) is False
    finally:
        store1.close()

    # Reopen from disk and verify everything persisted cleanly
    store2 = PredictionsStore(db_path)
    try:
        entries = store2.list_predictions(MTS_GUILD_ID)
        assert [e.user_id for e in entries] == [10, 20, 50]
        assert [e.display_name for e in entries] == ["Ten", "Twenty", "Fifty"]

        roundup = store2.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
        assert roundup is not None
        assert roundup.posted_at == ROUNDUP_AT
        assert roundup.message_ids == (1111, 2222)
        assert roundup.skipped is False
        assert roundup.is_handled is True
        assert store2.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is False

        unseal = store2.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_UNSEAL)
        assert unseal is not None
        assert unseal.skipped is True
        assert unseal.posted_at is None
        assert unseal.is_handled is True
        assert store2.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_UNSEAL, UNSEAL_AT) is False
    finally:
        store2.close()


def test_board_renderer_columns_long_text_fallbacks_and_pagination():
    assert choose_columns(1) == 1
    assert choose_columns(2) == 2
    assert choose_columns(3) == 3
    assert choose_columns(8) == 3
    assert choose_columns(9) == 4
    assert choose_columns(40) == 4

    assert extract_initials("Nick Smith") == "NS"
    assert extract_initials("Kommotion") == "K"
    assert extract_initials("🎉🥂") == "?"

    # Short vs 280-char prediction: tile and canvas must grow to fit full 280-char text
    short_pages = render_predictions_board(
        [BoardEntry(user_id=1, display_name="Alice", prediction="Short take.")]
    )
    long_280 = (
        "This is a maximum-length 280-character prediction with emojis 🎉🥂, custom <:pog:999>, "
        "and a superlongunspacedwordthatmustwrapcleanlywithoutoverflowingthecardborder1234567890 "
        "plus extra text so we reach exactly two hundred and eighty characters in total for MTS in 2027! Happy New Year!!"
    )[:280]
    assert len(long_280) == 280
    long_pages = render_predictions_board(
        [BoardEntry(user_id=1, display_name="Alice 🚀", prediction=long_280)]
    )
    assert len(short_pages) == 1 and len(long_pages) == 1
    short_img = Image.open(BytesIO(short_pages[0]))
    long_img = Image.open(BytesIO(long_pages[0]))
    assert short_img.format == "PNG" and long_img.format == "PNG"
    assert long_img.height > short_img.height

    # Avatar handling: valid RGB, valid RGBA, None, and garbage bytes never crash
    mixed_entries = [
        BoardEntry(user_id=1, display_name="Valid RGB", prediction="Good avatar", avatar_bytes=_make_png_bytes((220, 50, 50))),
        BoardEntry(user_id=2, display_name="Valid RGBA", prediction="Transparent avatar", avatar_bytes=_make_png_bytes((50, 220, 120), mode="RGBA")),
        BoardEntry(user_id=3, display_name="No Avatar", prediction="Initials fallback", avatar_bytes=None),
        BoardEntry(user_id=4, display_name="Corrupt Bytes", prediction="Corrupt avatar fallback", avatar_bytes=b"\x00\xffnot-a-png-at-all"),
    ]
    mixed_pages = render_predictions_board(mixed_entries, subtitle="One Year Later: Who Called It?", is_sample=True)
    assert len(mixed_pages) == 1
    mixed_img = Image.open(BytesIO(mixed_pages[0]))
    assert mixed_img.format == "PNG"

    # Pagination with 40 predictions (varied lengths up to 280 chars)
    many_entries = [
        BoardEntry(
            user_id=1000 + i,
            display_name=f"Menace Member {i}",
            prediction=(
                f"Prediction #{i}: "
                + ("Bold call for 2027 with plenty of detail so the board wraps across several lines. " * 3)
            )[:260],
            avatar_bytes=None if i % 3 == 0 else (b"garbage" if i % 3 == 1 else _make_png_bytes((40 + i * 4, 80, 160))),
        )
        for i in range(40)
    ]
    pages = render_predictions_board(many_entries, subtitle="New Year's Day Roundup")
    assert len(pages) >= 2
    for png in pages:
        assert len(png) < 8_000_000
        img = Image.open(BytesIO(png))
        assert img.format == "PNG"
        assert img.height <= DEFAULT_MAX_PAGE_HEIGHT


def test_scheduled_reveals_roundup_unseal_retry_and_catchup(tmp_path):
    db_path = tmp_path / "sched.sqlite3"
    store1 = PredictionsStore(db_path)
    store2 = None
    try:
        alice = FakeMember(1, display_name="Alice", avatar=FakeAvatar(_make_png_bytes((200, 100, 50))))
        # Member 2 left the guild — display_name snapshot in SQLite should still work
        store1.upsert_prediction(MTS_GUILD_ID, 1, "Alice's 2027 prediction", display_name="Alice", when=datetime(2026, 12, 28, 12, 0, tzinfo=LA))
        store1.upsert_prediction(MTS_GUILD_ID, 2, "Departed member prediction", display_name="FormerMenace", when=datetime(2026, 12, 29, 12, 0, tzinfo=LA))

        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(members=[alice], text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog1 = Predictions(bot, store=store1)

        async def run():
            # 1 second before New Year's Day Roundup (Jan 1 11:59:59 PT) -> nothing fires
            assert await cog1.run_scheduler_tick(ROUNDUP_AT - timedelta(seconds=1)) == []
            assert general.sent == []

            # Failed send releases claim so a later tick retries
            general.fail = RuntimeError("temporary discord error")
            assert await cog1.run_scheduler_tick(ROUNDUP_AT) == []
            assert general.sent == []
            r_state = store1.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
            assert r_state is not None and r_state.claimed_at is None and r_state.posted_at is None

            # Retry succeeds at ROUNDUP_AT + 1 minute
            general.fail = None
            assert await cog1.run_scheduler_tick(ROUNDUP_AT + timedelta(minutes=1)) == [REVEAL_KEY_ROUNDUP]
            assert len(general.sent) == 1
            msg = general.sent[0]
            assert _mentions_none(msg["allowed_mentions"])
            assert "Dec 27, 2027" in msg["content"]
            assert len(msg["files"]) == 1
            assert _read_png(msg["files"][0]).format == "PNG"

            # Subsequent tick and fresh cog instance after restart never double-post roundup
            assert await cog1.run_scheduler_tick(ROUNDUP_AT + timedelta(hours=2)) == []
            nonlocal store2
            store2 = PredictionsStore(db_path)
            cog2 = Predictions(bot, store=store2)
            assert await cog2.run_scheduler_tick(ROUNDUP_AT + timedelta(days=3)) == []
            assert len(general.sent) == 1

            # 1 second before One-Year Unseal (Dec 27 2027 17:59:59 PT) -> nothing fires
            assert await cog2.run_scheduler_tick(UNSEAL_AT - timedelta(seconds=1)) == []
            assert len(general.sent) == 1

            # Catch-up after downtime (e.g. Jan 1 2028 03:00 PT) fires unseal once
            assert await cog2.run_scheduler_tick(UNSEAL_AT + timedelta(hours=9)) == [REVEAL_KEY_UNSEAL]
            assert len(general.sent) == 2
            unseal_msg = general.sent[1]
            assert _mentions_none(unseal_msg["allowed_mentions"])
            assert "grade" in unseal_msg["content"].lower() or "who called it" in unseal_msg["content"].lower()
            assert len(unseal_msg["files"]) == 1
            assert _read_png(unseal_msg["files"][0]).format == "PNG"

            # No double-post on further ticks
            assert await cog2.run_scheduler_tick(UNSEAL_AT + timedelta(days=5)) == []
            assert len(general.sent) == 2

        asyncio.run(run())
    finally:
        store1.close()
        if store2 is not None:
            store2.close()


def test_scheduled_reveal_catchup_after_roundup_downtime(tmp_path):
    store = PredictionsStore(tmp_path / "catchup.sqlite3")
    try:
        store.upsert_prediction(
            MTS_GUILD_ID,
            10,
            "Catchup test prediction",
            display_name="Sleepy",
            when=datetime(2026, 12, 31, 20, 0, tzinfo=LA),
        )
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        cog = Predictions(FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}), store=store)

        async def run():
            # Bot wakes up 2 days late -> roundup still fires once
            late_wake = datetime(2027, 1, 3, 14, 30, tzinfo=LA)
            assert await cog.run_scheduler_tick(late_wake) == [REVEAL_KEY_ROUNDUP]
            assert len(general.sent) == 1
            assert await cog.run_scheduler_tick(late_wake + timedelta(minutes=1)) == []
            assert len(general.sent) == 1

        asyncio.run(run())
    finally:
        store.close()


def test_scheduled_reveal_skips_cleanly_when_zero_predictions(tmp_path):
    store = PredictionsStore(tmp_path / "zero_skip.sqlite3")
    try:
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        cog = Predictions(FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}), store=store)

        async def run():
            assert await cog.run_scheduler_tick(ROUNDUP_AT) == [REVEAL_KEY_ROUNDUP]
            assert general.sent == []
            r_state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
            assert r_state is not None and r_state.skipped is True and r_state.posted_at is None
            # Second tick is a no-op
            assert await cog.run_scheduler_tick(ROUNDUP_AT + timedelta(minutes=5)) == []

            assert await cog.run_scheduler_tick(UNSEAL_AT) == [REVEAL_KEY_UNSEAL]
            assert general.sent == []
            u_state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_UNSEAL)
            assert u_state is not None and u_state.skipped is True
            assert await cog.run_scheduler_tick(UNSEAL_AT + timedelta(minutes=5)) == []

        asyncio.run(run())
    finally:
        store.close()


def test_predictadmin_commands_and_owner_permissions(tmp_path):
    store = PredictionsStore(tmp_path / "admin.sqlite3")
    try:
        current = [datetime(2026, 12, 29, 18, 0, tzinfo=LA)]
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
        admin_chan = FakeTextChannel(999999, "bot-testing")
        guild = FakeGuild(text_channels=[general, admin_chan])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general, admin_chan.id: admin_chan})
        cog = Predictions(bot, store=store, now_fn=lambda: current[0])

        async def run():
            # Non-owner receives no response on every predictadmin command
            for cmd, args in (
                (cog.predictadmin, ()),
                (cog.predictadmin_status, ()),
                (cog.predictadmin_preview, ("roundup",)),
                (cog.predictadmin_reveal, ("roundup",)),
            ):
                ctx = _make_ctx(bot, cog, owner=False, command=cmd, channel=admin_chan)
                await cmd.callback(cog, ctx, *args)
                assert ctx.reply.await_count == 0
                assert admin_chan.sent == []
                assert general.sent == []

            # cog_command_error silently ignores CheckFailure for predictadmin
            check_ctx = _make_ctx(bot, cog, owner=False, command=cog.predictadmin)
            await cog.cog_command_error(check_ctx, commands.NotOwner("not owner"))
            assert check_ctx.reply.await_count == 0

            # Owner: !predictadmin (no args) -> status
            ctx_root = _make_ctx(bot, cog, owner=True, command=cog.predictadmin, channel=admin_chan)
            await cog.predictadmin.callback(cog, ctx_root)
            status_text = ctx_root.reply.await_args.args[0]
            assert "0" in status_text
            assert "OPEN" in status_text
            assert "pending" in status_text
            assert "Jan 1, 2027 at 12:00 PM PT" in status_text
            assert "Dec 27, 2027 at 6:00 PM PT" in status_text
            assert _mentions_none(ctx_root.reply.await_args.kwargs["allowed_mentions"])

            # Owner: invalid subcommand -> short usage help
            ctx_bad = _make_ctx(
                bot,
                cog,
                owner=True,
                command=cog.predictadmin,
                channel=admin_chan,
                subcommand_passed="bogus",
            )
            await cog.predictadmin.callback(cog, ctx_bad, rest="bogus")
            assert "Usage:" in ctx_bad.reply.await_args.args[0]

            # Owner: preview with 0 real predictions -> SAMPLE entries posted to CURRENT channel, no state change
            ctx_prev_sample = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_preview, channel=admin_chan)
            await cog.predictadmin_preview.callback(cog, ctx_prev_sample)
            assert len(admin_chan.sent) == 1
            assert general.sent == []
            assert "SAMPLE PREVIEW" in admin_chan.sent[0]["content"]
            assert _mentions_none(admin_chan.sent[0]["allowed_mentions"])
            assert _read_png(admin_chan.sent[0]["files"][0]).format == "PNG"
            assert store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP) is None

            # Owner: reveal with 0 predictions refuses cleanly
            ctx_rev_empty = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_reveal, channel=admin_chan)
            await cog.predictadmin_reveal.callback(cog, ctx_rev_empty, "roundup")
            assert "0 predictions" in ctx_rev_empty.reply.await_args.args[0].lower()
            assert general.sent == []

            # Add real predictions, then preview uses real entries (not SAMPLE) and leaves reveal_state untouched
            store.upsert_prediction(MTS_GUILD_ID, 11, "Real prediction one", display_name="Player1", when=current[0])
            ctx_prev_real = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_preview, channel=admin_chan)
            await cog.predictadmin_preview.callback(cog, ctx_prev_real, "unseal")
            assert len(admin_chan.sent) == 2
            assert "SAMPLE" not in admin_chan.sent[1]["content"]
            assert "PREVIEW" in admin_chan.sent[1]["content"]
            assert store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_UNSEAL) is None

            # Bad preview & reveal arguments show usage
            ctx_prev_bad = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_preview, channel=admin_chan)
            await cog.predictadmin_preview.callback(cog, ctx_prev_bad, "invalid")
            assert "Usage:" in ctx_prev_bad.reply.await_args.args[0]

            ctx_rev_bad = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_reveal, channel=admin_chan)
            await cog.predictadmin_reveal.callback(cog, ctx_rev_bad, "roundup", "notforce")
            assert "Usage:" in ctx_rev_bad.reply.await_args.args[0]

            # Manual reveal posts to MTS #general and records posted state
            ctx_rev1 = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_reveal, channel=admin_chan)
            await cog.predictadmin_reveal.callback(cog, ctx_rev1, "roundup")
            assert len(general.sent) == 1
            assert _mentions_none(general.sent[0]["allowed_mentions"])
            assert "Posted `roundup` reveal" in ctx_rev1.reply.await_args.args[0]
            r_state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
            assert r_state is not None and r_state.posted_at is not None and len(r_state.message_ids) == 1

            # Refuses second reveal without force
            ctx_rev_dup = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_reveal, channel=admin_chan)
            await cog.predictadmin_reveal.callback(cog, ctx_rev_dup, "roundup")
            assert "already posted" in ctx_rev_dup.reply.await_args.args[0].lower()
            assert "force" in ctx_rev_dup.reply.await_args.args[0].lower()
            assert len(general.sent) == 1

            # Force reposts to MTS #general
            ctx_rev_force = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_reveal, channel=admin_chan)
            await cog.predictadmin_reveal.callback(cog, ctx_rev_force, "roundup", "force")
            assert len(general.sent) == 2

            # Status now reflects SEALED after cutoff and posted roundup
            current[0] = ROUNDUP_AT + timedelta(hours=1)
            ctx_status2 = _make_ctx(bot, cog, owner=True, command=cog.predictadmin_status, channel=admin_chan)
            await cog.predictadmin_status.callback(cog, ctx_status2)
            st2 = ctx_status2.reply.await_args.args[0]
            assert "SEALED" in st2
            assert "posted at" in st2

        asyncio.run(run())
    finally:
        store.close()


def test_cog_lifecycle_owns_and_closes_store(tmp_path):
    db_path = tmp_path / "lifecycle.sqlite3"
    cog = Predictions(FakeBot(), db_path=db_path)
    assert cog._owns_store is True
    cog.cog_unload()
    with pytest.raises(sqlite3.ProgrammingError):
        cog.store.count_predictions(MTS_GUILD_ID)

    shared_store = PredictionsStore(tmp_path / "shared.sqlite3")
    try:
        cog2 = Predictions(FakeBot(), store=shared_store)
        assert cog2._owns_store is False
        cog2.cog_unload()
        assert shared_store.count_predictions(MTS_GUILD_ID) == 0
    finally:
        shared_store.close()


def test_stale_claim_no_matching_message_releases_and_posts_once_when_due(tmp_path):
    store = PredictionsStore(tmp_path / "stale_release.sqlite3")
    try:
        store.upsert_prediction(
            MTS_GUILD_ID,
            101,
            "Interrupted before Discord accepted it",
            display_name="Alice",
            when=datetime(2026, 12, 29, 12, 0, tzinfo=LA),
        )
        assert store.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is True

        bot_author = SimpleNamespace(id=555555, name="PooperScooper")
        human_author = FakeMember(101, display_name="Alice")
        # History has distractors: a human copying the caption and a bot preview/unrelated msg.
        history = [
            FakeMessage(
                4003,
                author=bot_author,
                content="**[PREVIEW — New Year's Day Roundup]** Rendering 1 saved prediction(s).",
                created_at=ROUNDUP_AT + timedelta(seconds=20),
            ),
            FakeMessage(
                4002,
                author=human_author,
                content=ROUNDUP_SPEC.caption,
                created_at=ROUNDUP_AT + timedelta(seconds=10),
            ),
            FakeMessage(
                4001,
                author=bot_author,
                content="Unrelated bot message",
                created_at=ROUNDUP_AT,
            ),
        ]
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general", history_messages=history)
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(
            guild=guild,
            channels={MTS_GENERAL_CHANNEL_ID: general},
            user=bot_author,
            block_ready=True,
        )
        cog = Predictions(bot, store=store, now_fn=lambda: ROUNDUP_AT + timedelta(minutes=2))

        async def run():
            try:
                await cog.cog_load()
                # Recovery must never post by itself
                assert general.sent == []
                assert general.history_calls == [50]

                state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
                assert state is not None
                assert state.claimed_at is None
                assert state.posted_at is None
                assert state.skipped is False

                # Before due time: still does not post early
                assert await cog.run_scheduler_tick(ROUNDUP_AT - timedelta(seconds=1)) == []
                assert general.sent == []

                # On the next due tick: posts once
                assert await cog.run_scheduler_tick(ROUNDUP_AT + timedelta(minutes=2)) == [
                    REVEAL_KEY_ROUNDUP
                ]
                assert len(general.sent) == 1
                assert general.sent[0]["content"].startswith(ROUNDUP_SPEC.caption)

                # Subsequent tick does not repost
                assert await cog.run_scheduler_tick(ROUNDUP_AT + timedelta(minutes=5)) == []
                assert len(general.sent) == 1
            finally:
                cog.cog_unload()

        asyncio.run(run())
    finally:
        store.close()


def test_stale_claim_matching_bot_message_in_history_marks_posted_and_no_repost(tmp_path):
    store = PredictionsStore(tmp_path / "stale_found.sqlite3")
    try:
        store.upsert_prediction(
            MTS_GUILD_ID,
            201,
            "Crash happened right after Discord sent the board",
            display_name="Bob",
            when=datetime(2026, 12, 30, 12, 0, tzinfo=LA),
        )
        assert store.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is True
        assert store.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_UNSEAL, UNSEAL_AT) is True

        bot_author = SimpleNamespace(id=555555, name="PooperScooper")
        human_author = FakeMember(201, display_name="Bob")
        roundup_posted_at = datetime(2027, 1, 1, 20, 0, 5, tzinfo=timezone.utc)
        unseal_posted_at = datetime(2028, 1, 1, 2, 0, 3, tzinfo=timezone.utc)

        # Newest-first, matching discord.py's default channel.history order.
        history = [
            FakeMessage(
                6002,
                author=bot_author,
                content="*(continued — pages 11–12 of 12)*",
                created_at=unseal_posted_at + timedelta(seconds=2),
            ),
            FakeMessage(
                6001,
                author=bot_author,
                content=UNSEAL_SPEC.caption,
                created_at=unseal_posted_at,
            ),
            FakeMessage(
                5005,
                author=bot_author,
                content="*(continued — unrelated later message)*",
                created_at=roundup_posted_at + timedelta(seconds=30),
            ),
            FakeMessage(
                5004,
                author=bot_author,
                content="Some other bot reply",
                created_at=roundup_posted_at + timedelta(seconds=20),
            ),
            FakeMessage(
                5003,
                author=bot_author,
                content="*(continued — pages 11–14 of 14)*",
                created_at=roundup_posted_at + timedelta(seconds=3),
            ),
            FakeMessage(
                5002,
                author=human_author,
                content="Hype!!",
                created_at=roundup_posted_at + timedelta(seconds=1),
            ),
            FakeMessage(
                5001,
                author=bot_author,
                content=ROUNDUP_SPEC.caption,
                created_at=roundup_posted_at,
            ),
        ]
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general", history_messages=history)
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(
            guild=guild,
            channels={MTS_GENERAL_CHANNEL_ID: general},
            user=bot_author,
            block_ready=True,
        )
        cog = Predictions(bot, store=store, now_fn=lambda: UNSEAL_AT + timedelta(minutes=10))

        async def run():
            try:
                await cog.cog_load()
                assert general.sent == []
                assert general.history_calls == [50]

                r_state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
                assert r_state is not None
                assert r_state.is_handled is True
                assert r_state.posted_at == roundup_posted_at.astimezone(LA)
                assert r_state.message_ids == (5001, 5003)

                u_state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_UNSEAL)
                assert u_state is not None
                assert u_state.is_handled is True
                assert u_state.posted_at == unseal_posted_at.astimezone(LA)
                assert u_state.message_ids == (6001, 6002)

                # Scheduler must not repost either reveal
                assert await cog.run_scheduler_tick(UNSEAL_AT + timedelta(minutes=10)) == []
                assert general.sent == []
            finally:
                cog.cog_unload()

        asyncio.run(run())
    finally:
        store.close()


def test_stale_claim_unreadable_history_leaves_claim_and_status_reports_it(tmp_path, caplog):
    store = PredictionsStore(tmp_path / "stale_unreadable.sqlite3")
    try:
        store.upsert_prediction(
            MTS_GUILD_ID,
            301,
            "History permission missing during recovery",
            display_name="Charlie",
            when=datetime(2026, 12, 30, 18, 0, tzinfo=LA),
        )
        assert store.claim_reveal(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP, ROUNDUP_AT) is True

        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general", history_fail=forbidden)
        admin_chan = FakeTextChannel(999999, "bot-testing")
        guild = FakeGuild(text_channels=[general, admin_chan])
        bot = FakeBot(
            guild=guild,
            channels={MTS_GENERAL_CHANNEL_ID: general, admin_chan.id: admin_chan},
            block_ready=True,
        )
        cog = Predictions(bot, store=store, now_fn=lambda: ROUNDUP_AT + timedelta(minutes=5))

        async def run():
            try:
                with caplog.at_level(logging.WARNING, logger="cogs.predictions"):
                    await cog.cog_load()

                assert general.sent == []
                assert any("leaving claim" in rec.message.lower() for rec in caplog.records)

                # Claim remains set, not posted, not skipped
                state = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
                assert state is not None
                assert state.claimed_at == ROUNDUP_AT
                assert state.posted_at is None
                assert state.skipped is False
                assert state.is_claimed_unconfirmed is True

                # Scheduler must not auto-repost while claim is unconfirmed
                assert await cog.run_scheduler_tick(ROUNDUP_AT + timedelta(minutes=5)) == []
                assert general.sent == []

                # !predictadmin status clearly reports "claimed but not confirmed posted"
                ctx_status = _make_ctx(
                    bot,
                    cog,
                    owner=True,
                    command=cog.predictadmin_status,
                    channel=admin_chan,
                )
                await cog.predictadmin_status.callback(cog, ctx_status)
                status_text = ctx_status.reply.await_args.args[0]
                assert "claimed but not confirmed posted" in status_text.lower()
                assert "!predictadmin reveal roundup force" in status_text

                # Owner can still manually force-reveal
                ctx_force = _make_ctx(
                    bot,
                    cog,
                    owner=True,
                    command=cog.predictadmin_reveal,
                    channel=admin_chan,
                )
                await cog.predictadmin_reveal.callback(cog, ctx_force, "roundup", "force")
                assert len(general.sent) == 1
                after_force = store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
                assert after_force is not None and after_force.posted_at is not None
            finally:
                cog.cog_unload()

        asyncio.run(run())
    finally:
        store.close()


def test_board_renderer_guild_icon_and_fallback():
    entries = [
        BoardEntry(user_id=1, display_name="Alice", prediction="Good call for 2027."),
        BoardEntry(user_id=2, display_name="Bob", prediction="Another bold prediction."),
        BoardEntry(user_id=3, display_name="Charlie", prediction="Third prediction."),
    ]
    icon_rgb = _make_png_bytes((220, 60, 80), size=(256, 256), mode="RGB")
    icon_rgba = _make_png_bytes((60, 180, 220), size=(256, 256), mode="RGBA")

    pages_none = render_predictions_board(entries, subtitle="New Year's Day Roundup", guild_icon_bytes=None)
    pages_corrupt = render_predictions_board(
        entries,
        subtitle="New Year's Day Roundup",
        guild_icon_bytes=b"\x89NOTAPNG\x00\xffcorrupt",
    )
    pages_icon = render_predictions_board(
        entries,
        subtitle="New Year's Day Roundup",
        guild_icon_bytes=icon_rgb,
    )
    pages_rgba = render_predictions_board(
        entries,
        subtitle="New Year's Day Roundup",
        guild_icon_bytes=icon_rgba,
        is_sample=True,
    )

    assert len(pages_none) == len(pages_corrupt) == len(pages_icon) == len(pages_rgba) == 1
    assert pages_none[0] == pages_corrupt[0]
    assert pages_icon[0] != pages_none[0]

    img_none = Image.open(BytesIO(pages_none[0]))
    img_corrupt = Image.open(BytesIO(pages_corrupt[0]))
    img_icon = Image.open(BytesIO(pages_icon[0]))
    img_rgba = Image.open(BytesIO(pages_rgba[0]))
    for img in (img_none, img_corrupt, img_icon, img_rgba):
        assert img.format == "PNG"

    assert img_none.size == img_corrupt.size
    assert img_icon.width == img_none.width
    assert img_icon.height == img_none.height + GUILD_ICON_HEADER_EXTRA

    # Paginated board with a guild icon still respects DEFAULT_MAX_PAGE_HEIGHT
    many_entries = [
        BoardEntry(
            user_id=2000 + i,
            display_name=f"Member {i}",
            prediction=("Long prediction line for pagination check with guild icon. " * 4)[:260],
        )
        for i in range(40)
    ]
    paginated = render_predictions_board(many_entries, guild_icon_bytes=icon_rgb)
    assert len(paginated) >= 2
    for png in paginated:
        page_img = Image.open(BytesIO(png))
        assert page_img.format == "PNG"
        assert page_img.height <= DEFAULT_MAX_PAGE_HEIGHT


def test_fetch_guild_icon_bytes_and_render_board_pages_wiring(tmp_path):
    class TrackingIcon:
        def __init__(self, payload: bytes, *, fail: bool = False) -> None:
            self.payload = payload
            self.fail = fail
            self.formats: list[str] = []
            self.sizes: list[int] = []

        def with_format(self, fmt: str):
            self.formats.append(fmt)
            return self

        def with_size(self, size: int):
            self.sizes.append(size)
            return self

        async def read(self) -> bytes:
            if self.fail:
                raise RuntimeError("icon download failed")
            return self.payload

    icon_bytes = _make_png_bytes((20, 180, 140), size=(256, 256))
    store = PredictionsStore(tmp_path / "icon_fetch.sqlite3")
    try:
        async def run():
            # Missing guild -> None
            cog_missing = Predictions(FakeBot(guild=None), store=store)
            assert await cog_missing._fetch_guild_icon_bytes() is None

            # Guild with no icon -> None
            cog_no_icon = Predictions(FakeBot(guild=FakeGuild(icon=None)), store=store)
            assert await cog_no_icon._fetch_guild_icon_bytes() is None

            # Icon read() raises -> None (never raises)
            failing_icon = TrackingIcon(icon_bytes, fail=True)
            cog_fail = Predictions(FakeBot(guild=FakeGuild(icon=failing_icon)), store=store)
            assert await cog_fail._fetch_guild_icon_bytes() is None
            assert failing_icon.formats == ["png"]
            assert failing_icon.sizes == [256]

            # Valid icon -> returns bytes, requests png & 256, and feeds _render_board_pages
            good_icon = TrackingIcon(icon_bytes)
            cog_good = Predictions(FakeBot(guild=FakeGuild(icon=good_icon)), store=store)
            assert await cog_good._fetch_guild_icon_bytes() == icon_bytes
            assert good_icon.formats == ["png"]
            assert good_icon.sizes == [256]

            pages_with_icon, is_sample_icon = await cog_good._render_board_pages(
                [],
                ROUNDUP_SPEC,
                allow_sample=True,
            )
            pages_no_icon, is_sample_none = await cog_no_icon._render_board_pages(
                [],
                ROUNDUP_SPEC,
                allow_sample=True,
            )
            assert is_sample_icon is True and is_sample_none is True
            assert len(pages_with_icon) == 1 and len(pages_no_icon) == 1
            assert pages_with_icon[0] != pages_no_icon[0]
            assert (
                Image.open(BytesIO(pages_with_icon[0])).height
                == Image.open(BytesIO(pages_no_icon[0])).height + GUILD_ICON_HEADER_EXTRA
            )

        asyncio.run(run())
    finally:
        store.close()


def test_predict_teaser_order_counts_escaping_and_edits(tmp_path):
    store = PredictionsStore(tmp_path / "teaser.sqlite3")
    try:
        current = [datetime(2026, 12, 29, 15, 0, 0, tzinfo=LA)]
        events: list[str] = []

        class RecordingChannel(FakeTextChannel):
            async def send(self, content=None, **kwargs):
                events.append("teaser")
                return await super().send(content=content, **kwargs)

        class RecordingResponse(FakeInteractionResponse):
            async def send_message(self, content=None, **kwargs) -> None:
                events.append("confirm")
                await super().send_message(content=content, **kwargs)

        general = RecordingChannel(MTS_GENERAL_CHANNEL_ID, "general")
        guild = FakeGuild(text_channels=[general])
        bot = FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general})
        cog = Predictions(bot, store=store, now_fn=lambda: current[0])

        def make_recording_interaction(user: FakeMember, *, guild_id: int | None = MTS_GUILD_ID):
            inter = _make_interaction(user, guild_id=guild_id)
            inter.response = RecordingResponse()
            return inter

        async def run():
            secret_one = "ULTRA_SECRET_ONE_999"
            secret_two = "ULTRA_SECRET_TWO_888"
            alice = FakeMember(
                1001,
                display_name="**Alice** _@everyone_ <@123456789012345678> ~test~ `x` ||hide||",
            )
            bob = FakeMember(1002, display_name="Bob")

            # Other server, DM, invalid input, and viewing post no teasers
            for gid in (999999999, None):
                await cog.predict.callback(cog, _make_interaction(bob, guild_id=gid), "Nope")
            for bad in ("", "   ", "x" * 281):
                await cog.predict.callback(cog, _make_interaction(bob), bad)
            await cog.predict.callback(cog, _make_interaction(bob), None)
            assert general.sent == []

            # First submission: confirmation sent first, then one teaser with singular count
            inter_alice = make_recording_interaction(alice)
            await cog.predict.callback(cog, inter_alice, secret_one)
            assert events == ["confirm", "teaser"]
            confirm_msg = _all_replies(inter_alice)[0]
            assert confirm_msg["ephemeral"] is True
            assert _mentions_none(confirm_msg["allowed_mentions"])
            assert "locked in" in confirm_msg["content"].lower()
            assert secret_one in confirm_msg["content"]

            assert len(general.sent) == 1
            teaser_one = general.sent[0]
            assert _mentions_none(teaser_one["allowed_mentions"])
            t1 = teaser_one["content"]
            assert secret_one not in t1
            assert "1 person" in t1
            assert "1 people" not in t1
            assert "/predict" in t1
            assert "11:59 PM PT" in t1
            assert "Dec 31" in t1
            assert r"\*\*Alice\*\*" in t1
            assert "\\_@\u200beveryone\\_" in t1
            assert "<@\u200b123456789012345678>" in t1
            assert "@everyone" not in t1
            assert "<@123456789012345678>" not in t1
            assert r"\~test\~" in t1
            assert r"\`x\`" in t1
            assert r"\|\|hide\|\|" in t1

            # Editing an existing prediction posts no teaser
            events.clear()
            inter_edit = make_recording_interaction(alice)
            await cog.predict.callback(cog, inter_edit, "Updated secret prediction")
            assert events == ["confirm"]
            assert len(general.sent) == 1
            assert "updated" in _all_replies(inter_edit)[0]["content"].lower()

            # Viewing own prediction posts no teaser
            await cog.predict.callback(cog, _make_interaction(alice), None)
            assert len(general.sent) == 1

            # Second member's first submission uses plural count and hides prediction text
            events.clear()
            inter_bob = make_recording_interaction(bob)
            await cog.predict.callback(cog, inter_bob, secret_two)
            assert events == ["confirm", "teaser"]
            assert len(general.sent) == 2
            teaser_two = general.sent[1]
            assert _mentions_none(teaser_two["allowed_mentions"])
            t2 = teaser_two["content"]
            assert secret_two not in t2
            assert "2 people" in t2
            assert "2 person" not in t2
            assert "Bob" in t2
            assert "/predict" in t2
            assert "11:59 PM PT" in t2
            assert "Dec 31" in t2

        asyncio.run(run())
    finally:
        store.close()


def test_predict_teaser_failures_do_not_affect_save_or_confirmation(tmp_path, caplog):
    store = PredictionsStore(tmp_path / "teaser_fail.sqlite3")
    try:
        current = [datetime(2026, 12, 29, 16, 0, 0, tzinfo=LA)]
        alice = FakeMember(2001, display_name="Alice")
        bob = FakeMember(2002, display_name="Bob")
        charlie = FakeMember(2003, display_name="Charlie")
        secret_a = "SECRET_MISSING_CHANNEL_111"
        secret_b = "SECRET_SEND_FAIL_222"
        secret_c = "SECRET_COUNT_FAIL_333"

        async def run():
            with caplog.at_level(logging.WARNING, logger="cogs.predictions"):
                # Missing MTS #general channel
                cog_missing = Predictions(FakeBot(), store=store, now_fn=lambda: current[0])
                inter_a = _make_interaction(alice)
                await cog_missing.predict.callback(cog_missing, inter_a, secret_a)
                saved_a = store.get_prediction(MTS_GUILD_ID, alice.id)
                assert saved_a is not None and saved_a.prediction == secret_a
                assert "locked in" in _all_replies(inter_a)[0]["content"].lower()

                # Failing channel.send()
                general = FakeTextChannel(MTS_GENERAL_CHANNEL_ID, "general")
                general.fail = RuntimeError("discord unavailable")
                guild = FakeGuild(text_channels=[general])
                cog_fail = Predictions(
                    FakeBot(guild=guild, channels={MTS_GENERAL_CHANNEL_ID: general}),
                    store=store,
                    now_fn=lambda: current[0],
                )
                inter_b = _make_interaction(bob)
                await cog_fail.predict.callback(cog_fail, inter_b, secret_b)
                saved_b = store.get_prediction(MTS_GUILD_ID, bob.id)
                assert saved_b is not None and saved_b.prediction == secret_b
                assert "locked in" in _all_replies(inter_b)[0]["content"].lower()

                # Failing count_predictions()
                general.fail = None
                orig_count = store.count_predictions

                def boom_count(_guild_id: int) -> int:
                    raise RuntimeError("count exploded")

                store.count_predictions = boom_count  # type: ignore[method-assign]
                try:
                    inter_c = _make_interaction(charlie)
                    await cog_fail.predict.callback(cog_fail, inter_c, secret_c)
                finally:
                    store.count_predictions = orig_count  # type: ignore[method-assign]
                saved_c = store.get_prediction(MTS_GUILD_ID, charlie.id)
                assert saved_c is not None and saved_c.prediction == secret_c
                assert "locked in" in _all_replies(inter_c)[0]["content"].lower()
                assert general.sent == []

            # Prediction text must never appear in logs
            logged = "\n".join(rec.getMessage() for rec in caplog.records)
            assert secret_a not in logged
            assert secret_b not in logged
            assert secret_c not in logged
            assert "teaser" in logged.lower()

        asyncio.run(run())
    finally:
        store.close()


def test_predict_teaser_not_detected_as_reveal_or_continuation():
    bot_author = SimpleNamespace(id=555555, name="PooperScooper")
    base_time = ROUNDUP_AT
    hostile_names = [
        ROUNDUP_SPEC.caption,
        UNSEAL_SPEC.caption,
        "(continued — pages 2–3 of 3)",
        "*(continued — spoofed)*",
    ]
    teasers = [_build_prediction_teaser(name, idx) for idx, name in enumerate(hostile_names, start=1)]

    # None of the teasers can look like a continuation or start with a reveal caption
    for teaser in teasers:
        assert _is_continuation_content(teaser) is False
        assert not teaser.startswith(ROUNDUP_SPEC.caption)
        assert not teaser.startswith(UNSEAL_SPEC.caption)

    # _find_posted_reveal_in_history must not mistake any teaser for either reveal
    messages_only_teasers = [
        FakeMessage(
            7000 + idx,
            author=bot_author,
            content=teaser,
            created_at=base_time + timedelta(seconds=idx),
        )
        for idx, teaser in enumerate(teasers)
    ]
    assert Predictions._find_posted_reveal_in_history(messages_only_teasers, ROUNDUP_SPEC, 555555) is None
    assert Predictions._find_posted_reveal_in_history(messages_only_teasers, UNSEAL_SPEC, 555555) is None

    # A teaser posted right after a real reveal must not be pulled in as a continuation
    messages_after_reveal = [
        FakeMessage(
            7100,
            author=bot_author,
            content=ROUNDUP_SPEC.caption,
            created_at=base_time,
        ),
        FakeMessage(
            7101,
            author=bot_author,
            content=_build_prediction_teaser("*(continued — spoofed)*", 3),
            created_at=base_time + timedelta(seconds=5),
        ),
    ]
    found = Predictions._find_posted_reveal_in_history(messages_after_reveal, ROUNDUP_SPEC, 555555)
    assert found == ([7100], base_time)
