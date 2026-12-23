"""Tests for quick @mention comebacks powered by the Gemini API."""

from __future__ import annotations

import asyncio
import json
import random
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord
import pytest

import PooperScooper
from cogs import grok as grok_mod
from cogs import mention_replies as mr
from cogs.mention_replies import (
    DEFAULT_MODEL,
    DRINKING_JOKE_CHANCE,
    EMOJI_DENIED,
    EMOJI_ERROR,
    MALFOYD_PARANOIA_CHANCE,
    MAX_REPLY_CHARS,
    MENACE_ROLE_IDS,
    MENTION_COOLDOWN_SECONDS,
    MENTION_DAILY_POOL_LIMIT,
    MTS_GUILD_ID,
    POOL_EXHAUSTED_LINES,
    MentionReplies,
    booze_offered,
    build_gemini_request,
    call_gemini,
    claim_exhausted_notice,
    drinking_allowed,
    find_history_keywords,
    format_reply_text,
    has_typed_mention,
    is_mention_reply_id,
    malfoyd_paranoia,
    mentions_malfoyd_or_pfp,
    pick_exhausted_line,
    pick_reply_length,
    pool_uses_today,
    record_mention_reply_id,
    record_pool_use,
    should_continue_malfoyd_bit,
    strip_bot_mention,
    today_in_la,
    user_mentions_drinking,
)
from cogs.utils.config import BotConfig

BOT_ID = 394432249598312459
TEST_GEMINI_KEY = "test-gemini-key"
LA_TZ = ZoneInfo("America/Los_Angeles")


@pytest.fixture(autouse=True)
def _isolate_mention_usage(tmp_path, monkeypatch):
    """Keep all mention usage, token, and reply-id file writes out of real data/."""
    monkeypatch.setattr("cogs.mention_replies.MENTION_USAGE_PATH", tmp_path / "mention_usage.json")
    monkeypatch.setattr("cogs.mention_replies.MENTION_REPLY_IDS_PATH", tmp_path / "mention_reply_ids.json")
    monkeypatch.setattr("cogs.mention_replies.MENTION_TOKENS_PATH", tmp_path / "mention_tokens.json")


def _config(**overrides) -> BotConfig:
    data = {
        "token": "test-token",
        "client_id": "123456789012345678",
        "gemini_api_key": TEST_GEMINI_KEY,
        "gemini_mention_model": "",
    }
    data.update(overrides)
    return BotConfig.model_validate(data)


def _use_config(monkeypatch, config: BotConfig) -> None:
    monkeypatch.setattr("cogs.mention_replies.load_config", lambda: config)


def _http_error(status: int = 400, reason: str = "Bad Request", message: str = "failed"):
    return discord.HTTPException(SimpleNamespace(status=status, reason=reason), message)


def _forbidden(message: str = "missing permissions"):
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), message)


def _role(role_id: int, name: str = "Menace"):
    return SimpleNamespace(id=role_id, name=name)


class _TypingCM:
    def __init__(self, tracker: list[str] | None = None):
        self.entered = 0
        self.exited = 0
        self._tracker = tracker

    async def __aenter__(self):
        self.entered += 1
        if self._tracker is not None:
            self._tracker.append("typing_enter")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exited += 1
        if self._tracker is not None:
            self._tracker.append("typing_exit")
        return False


def _history_fn(messages, calls: list[dict], *, slow_after: int | None = None):
    """Fake channel.history yielding newest-first up to limit."""

    def history(*args, **kwargs):
        calls.append(dict(kwargs))

        async def generate():
            selected = list(messages)
            if kwargs.get("oldest_first") is True:
                selected.reverse()
            limit = kwargs.get("limit")
            if isinstance(limit, int):
                selected = selected[:limit]
            for idx, item in enumerate(selected):
                if slow_after is not None and idx >= slow_after:
                    await asyncio.sleep(5)
                yield item

        return generate()

    return history


def _fake_author(
    *,
    user_id: int = 111,
    display_name: str = "Alice",
    name: str = "alice",
    bot: bool = False,
    roles=None,
):
    return SimpleNamespace(
        id=user_id,
        display_name=display_name,
        name=name,
        nick=None,
        global_name=display_name,
        bot=bot,
        roles=list(roles or []),
    )


def _fake_channel(
    *,
    history_messages=None,
    history_calls: list[dict] | None = None,
    slow_after: int | None = None,
    fetch_message_result=None,
    typing_tracker: list[str] | None = None,
):
    calls = history_calls if history_calls is not None else []
    typing_cm = _TypingCM(typing_tracker)
    channel = SimpleNamespace(
        id=222,
        name="general",
        history=_history_fn(history_messages or [], calls, slow_after=slow_after),
        typing=lambda: typing_cm,
        send=AsyncMock(),
        fetch_message=AsyncMock(return_value=fetch_message_result),
        _typing_cm=typing_cm,
    )
    return channel


def _fake_guild(*, guild_id: int = MTS_GUILD_ID, members=None):
    member_list = list(members or [])
    by_id = {m.id: m for m in member_list if hasattr(m, "id")}
    return SimpleNamespace(
        id=guild_id,
        name="Menaces to Sobriety",
        members=member_list,
        get_member=lambda uid: by_id.get(uid),
    )


def _fake_message(
    *,
    content: str = f"<@{BOT_ID}> roast me",
    author=None,
    guild=None,
    channel=None,
    message_id: int = 9001,
    mentions=None,
    webhook_id=None,
    reference=None,
    created_at: datetime | None = None,
    in_dm: bool = False,
):
    if author is None:
        author = _fake_author(roles=[_role(next(iter(MENACE_ROLE_IDS)))])
    if not in_dm and guild is None:
        guild = _fake_guild()
    if channel is None:
        channel = _fake_channel()
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=author,
        guild=None if in_dm else guild,
        channel=channel,
        mentions=list(mentions or []),
        webhook_id=webhook_id,
        reference=reference,
        created_at=created_at or datetime(2026, 6, 15, 20, 0, tzinfo=timezone.utc),
        reply=AsyncMock(),
        add_reaction=AsyncMock(),
    )


def _fake_bot(*, is_owner: bool = False, bot_id: int = BOT_ID):
    return SimpleNamespace(
        user=SimpleNamespace(id=bot_id, name="PooperScooper"),
        is_owner=AsyncMock(return_value=is_owner),
    )


@asynccontextmanager
async def _managed_cog(bot=None, **bot_kwargs):
    cog = MentionReplies(bot if bot is not None else _fake_bot(**bot_kwargs))
    try:
        yield cog
    finally:
        await cog.cog_unload()


class _FakeResponse:
    def __init__(self, status: int = 200, json_data=None, json_error: Exception | None = None):
        self.status = status
        self._json_data = json_data
        self._json_error = json_error

    async def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._json_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, *, response: _FakeResponse | None = None, error: Exception | None = None):
        self._response = response or _FakeResponse(
            200,
            {"candidates": [{"content": {"parts": [{"text": "Woof! Nice try."}]}}]},
        )
        self._error = error
        self.posts: list[tuple[str, dict]] = []
        self.closed = False

    def post(self, url: str, **kwargs):
        self.posts.append((url, kwargs))
        if self._error is not None:
            raise self._error
        return self._response

    async def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# Registration, config, and cog shape
# ---------------------------------------------------------------------------


def test_mention_replies_registered_after_grok_and_has_no_commands():
    assert "cogs.mention_replies" in PooperScooper.initial_extensions
    grok_idx = PooperScooper.initial_extensions.index("cogs.grok")
    assert PooperScooper.initial_extensions[grok_idx + 1] == "cogs.mention_replies"

    cog = MentionReplies(_fake_bot())
    assert cog.get_commands() == []
    assert cog.get_app_commands() == []
    assert MENACE_ROLE_IDS is grok_mod.MENACE_ROLE_IDS
    assert MTS_GUILD_ID == grok_mod.MTS_GUILD_ID


def test_bot_config_gemini_fields_and_credentials_exclusion():
    default_cfg = BotConfig.model_validate({"token": "tok", "client_id": "123"})
    assert default_cfg.gemini_api_key.get_secret_value() == ""
    assert default_cfg.gemini_mention_model == ""
    assert default_cfg.gemini_mention_daily_limit == 100

    configured = _config(
        gemini_api_key="super-secret-gemini-key",
        gemini_mention_model="gemini-2.5-flash",
        gemini_mention_daily_limit=25,
    )
    assert configured.gemini_api_key.get_secret_value() == "super-secret-gemini-key"
    assert configured.gemini_mention_model == "gemini-2.5-flash"
    assert configured.gemini_mention_daily_limit == 25

    creds = configured.to_credentials_dict()
    assert "gemini_api_key" not in creds
    assert "gemini_mention_model" not in creds
    assert "gemini_mention_daily_limit" not in creds
    assert "super-secret-gemini-key" not in json.dumps(creds)


def test_default_model_is_flash_lite_and_config_overrides(monkeypatch):
    assert DEFAULT_MODEL == "gemini-3.5-flash-lite"

    async def scenario():
        seen_models: list[str] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10):
            seen_models.append(model)
            return "Woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        async with _managed_cog(is_owner=True) as cog:
            _use_config(monkeypatch, _config(gemini_mention_model=""))
            _, default_model, default_limit = await cog._load_gemini_settings()
            assert default_model == "gemini-3.5-flash-lite"
            assert default_limit == MENTION_DAILY_POOL_LIMIT == 100
            await cog.on_message(_fake_message(message_id=101))

            _use_config(monkeypatch, _config(gemini_mention_model="   "))
            _, blank_model, _ = await cog._load_gemini_settings()
            assert blank_model == "gemini-3.5-flash-lite"

            _use_config(monkeypatch, _config(gemini_mention_model="  gemini-2.5-flash  "))
            _, override_model, _ = await cog._load_gemini_settings()
            assert override_model == "gemini-2.5-flash"
            await cog.on_message(_fake_message(message_id=102))

        assert seen_models == ["gemini-3.5-flash-lite", "gemini-2.5-flash"]

    asyncio.run(scenario())


def test_cog_unload_closes_lazy_session():
    async def scenario():
        cog = MentionReplies(_fake_bot())
        fake_session = _FakeSession()
        cog._session = fake_session
        await cog.cog_unload()
        assert fake_session.closed is True
        assert cog._session is None

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Typed mention detection and ignored messages
# ---------------------------------------------------------------------------


def test_has_typed_mention_and_strip():
    assert has_typed_mention(f"<@{BOT_ID}> hello", BOT_ID) is True
    assert has_typed_mention(f"hey <@!{BOT_ID}>!", BOT_ID) is True
    assert has_typed_mention("hello PooperScooper", BOT_ID) is False
    assert has_typed_mention(f"<@{BOT_ID}9> wrong id", BOT_ID) is False
    assert has_typed_mention("", BOT_ID) is False
    assert has_typed_mention(f"<@{BOT_ID}>", None) is False

    assert strip_bot_mention(f"  <@{BOT_ID}>  hey   there ", BOT_ID) == "hey there"
    assert strip_bot_mention(f"yo <@!{BOT_ID}> what's up", BOT_ID) == "yo what's up"


def test_reply_ping_without_typed_mention_is_ignored(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="should not run")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            # Bot is present in message.mentions (as Discord does for reply pings),
            # but the message content has no typed <@BOT_ID> mention.
            msg = _fake_message(
                content="thanks for the info!",
                mentions=[bot.user],
            )
            await cog.on_message(msg)

            gemini_mock.assert_not_awaited()
            msg.reply.assert_not_awaited()
            msg.add_reaction.assert_not_awaited()

    asyncio.run(scenario())


def test_bots_webhooks_self_and_dms_are_ignored(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="nope")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            bot_msg = _fake_message(author=_fake_author(user_id=500, bot=True))
            webhook_msg = _fake_message(webhook_id=777)
            self_msg = _fake_message(author=_fake_author(user_id=BOT_ID, bot=False))
            dm_msg = _fake_message(in_dm=True)

            for msg in (bot_msg, webhook_msg, self_msg, dm_msg):
                await cog.on_message(msg)
                msg.reply.assert_not_awaited()
                msg.add_reaction.assert_not_awaited()

            gemini_mock.assert_not_awaited()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Missing key & access control
# ---------------------------------------------------------------------------


def test_missing_api_key_does_nothing_no_reaction_one_debug_log(monkeypatch, caplog):
    async def scenario():
        _use_config(monkeypatch, _config(gemini_api_key=""))
        gemini_mock = AsyncMock(return_value="nope")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        async with _managed_cog(is_owner=False) as cog:
            non_menace = _fake_author(user_id=222, roles=[])
            msg1 = _fake_message(author=non_menace)
            msg2 = _fake_message(author=non_menace)

            with caplog.at_level("DEBUG", logger="cogs.mention_replies"):
                await cog.on_message(msg1)
                await cog.on_message(msg2)

            gemini_mock.assert_not_awaited()
            msg1.add_reaction.assert_not_awaited()
            msg2.add_reaction.assert_not_awaited()
            msg1.reply.assert_not_awaited()
            debug_msgs = [
                r.getMessage()
                for r in caplog.records
                if r.name == "cogs.mention_replies" and r.levelname == "DEBUG"
            ]
            assert len(debug_msgs) == 1

    asyncio.run(scenario())


def test_access_control_owner_menace_and_denied(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="Bark bark!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        # Owner allowed anywhere (even outside MTS with no roles).
        async with _managed_cog(is_owner=True) as owner_cog, _managed_cog(is_owner=False) as user_cog:
            owner_msg = _fake_message(
                author=_fake_author(user_id=1, roles=[]),
                guild=_fake_guild(guild_id=4242),
            )
            await owner_cog.on_message(owner_msg)
            owner_msg.reply.assert_awaited_once()
            owner_msg.add_reaction.assert_not_awaited()
            assert not mr.MENTION_USAGE_PATH.exists()

            # Non-menace in MTS -> denied with 🚫, Gemini not called.
            gemini_mock.reset_mock()
            non_menace_msg = _fake_message(
                author=_fake_author(user_id=2, roles=[_role(999, "Guest")]),
                guild=_fake_guild(guild_id=MTS_GUILD_ID),
            )
            await user_cog.on_message(non_menace_msg)
            non_menace_msg.add_reaction.assert_awaited_once_with(EMOJI_DENIED)
            non_menace_msg.reply.assert_not_awaited()
            gemini_mock.assert_not_awaited()
            assert not mr.MENTION_USAGE_PATH.exists()

            # Non-owner outside MTS (even with Menace role ID) -> denied with 🚫.
            outside_msg = _fake_message(
                author=_fake_author(user_id=3, roles=[_role(next(iter(MENACE_ROLE_IDS)))]),
                guild=_fake_guild(guild_id=4242),
            )
            await user_cog.on_message(outside_msg)
            outside_msg.add_reaction.assert_awaited_once_with(EMOJI_DENIED)
            outside_msg.reply.assert_not_awaited()
            gemini_mock.assert_not_awaited()
            assert not mr.MENTION_USAGE_PATH.exists()

            # Each Menace role ID in MTS is allowed.
            for idx, role_id in enumerate(sorted(MENACE_ROLE_IDS)):
                member_msg = _fake_message(
                    author=_fake_author(user_id=100 + idx, roles=[_role(role_id)]),
                    guild=_fake_guild(guild_id=MTS_GUILD_ID),
                )
                await user_cog.on_message(member_msg)
                member_msg.reply.assert_awaited_once()
                member_msg.add_reaction.assert_not_awaited()

    asyncio.run(scenario())


def test_daily_limit_config_override_and_invalid_fallbacks(monkeypatch):
    assert MENTION_DAILY_POOL_LIMIT == 100

    _use_config(monkeypatch, _config(gemini_mention_daily_limit=42))
    assert mr._read_gemini_settings()[2] == 42

    for bad_value in (0, -5, True, False, "not-an-int", None):
        fake_cfg = SimpleNamespace(
            gemini_api_key=SimpleNamespace(get_secret_value=lambda: TEST_GEMINI_KEY),
            gemini_mention_model="",
            gemini_mention_daily_limit=bad_value,
        )
        monkeypatch.setattr("cogs.mention_replies.load_config", lambda cfg=fake_cfg: cfg)
        assert mr._read_gemini_settings()[2] == MENTION_DAILY_POOL_LIMIT

    missing_field_cfg = SimpleNamespace(
        gemini_api_key=SimpleNamespace(get_secret_value=lambda: TEST_GEMINI_KEY),
        gemini_mention_model="",
    )
    monkeypatch.setattr("cogs.mention_replies.load_config", lambda: missing_field_cfg)
    assert mr._read_gemini_settings()[2] == MENTION_DAILY_POOL_LIMIT


def test_pick_exhausted_line_uses_rng_choice():
    assert len(POOL_EXHAUSTED_LINES) == 5
    seen_choices = []

    class FakeRng:
        def choice(self, seq):
            seen_choices.append(seq)
            return seq[2]

    picked = pick_exhausted_line(FakeRng())
    assert seen_choices == [POOL_EXHAUSTED_LINES]
    assert picked == POOL_EXHAUSTED_LINES[2]
    assert pick_exhausted_line() in POOL_EXHAUSTED_LINES


# ---------------------------------------------------------------------------
# Shared daily pool, exhausted notices, cooldown, LA midnight & DST reset
# ---------------------------------------------------------------------------


def test_shared_pool_across_users_exhaustion_static_lines_and_owner_unlimited(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="Good boy comeback.")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        clock = [100.0]
        monkeypatch.setattr("cogs.mention_replies.time.monotonic", lambda: clock[0])

        menace_role = _role(next(iter(MENACE_ROLE_IDS)))
        users = [_fake_author(user_id=500 + idx, display_name=f"User{idx}", roles=[menace_role]) for idx in range(5)]

        async with _managed_cog(is_owner=False) as cog:
            for i in range(MENTION_DAILY_POOL_LIMIT):
                clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
                msg = _fake_message(author=users[i % len(users)], message_id=1000 + i)
                await cog.on_message(msg)
                msg.reply.assert_awaited_once()
                msg.add_reaction.assert_not_awaited()

            assert gemini_mock.await_count == MENTION_DAILY_POOL_LIMIT
            assert pool_uses_today() == MENTION_DAILY_POOL_LIMIT

            # Pool is now exhausted: user 0 gets one static line (no Gemini, no typing), then 💤.
            clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
            first_exhausted = _fake_message(author=users[0], message_id=2000)
            await cog.on_message(first_exhausted)
            assert gemini_mock.await_count == MENTION_DAILY_POOL_LIMIT
            assert first_exhausted.channel._typing_cm.entered == 0
            first_exhausted.reply.assert_awaited_once()
            reply_args = first_exhausted.reply.await_args
            assert reply_args.args[0] in POOL_EXHAUSTED_LINES
            assert reply_args.kwargs["mention_author"] is False
            allowed = reply_args.kwargs["allowed_mentions"]
            assert isinstance(allowed, discord.AllowedMentions)
            assert allowed.everyone is False
            assert allowed.users is False
            assert allowed.roles is False
            assert allowed.replied_user is False
            first_exhausted.add_reaction.assert_not_awaited()
            assert pool_uses_today() == MENTION_DAILY_POOL_LIMIT

            clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
            second_exhausted = _fake_message(author=users[0], message_id=2001)
            await cog.on_message(second_exhausted)
            second_exhausted.reply.assert_not_awaited()
            second_exhausted.add_reaction.assert_awaited_once_with(EMOJI_ERROR)
            assert second_exhausted.channel._typing_cm.entered == 0
            assert gemini_mock.await_count == MENTION_DAILY_POOL_LIMIT

            # A different user still gets the static line once, then 💤.
            clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
            other_first = _fake_message(author=users[1], message_id=2002)
            await cog.on_message(other_first)
            other_first.reply.assert_awaited_once()
            assert other_first.reply.await_args.args[0] in POOL_EXHAUSTED_LINES
            other_first.add_reaction.assert_not_awaited()

            clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
            other_second = _fake_message(author=users[1], message_id=2003)
            await cog.on_message(other_second)
            other_second.reply.assert_not_awaited()
            other_second.add_reaction.assert_awaited_once_with(EMOJI_ERROR)
            assert pool_uses_today() == MENTION_DAILY_POOL_LIMIT

        # Owner has no pool cap, does not increment the pool, and never gets the static line.
        async with _managed_cog(is_owner=True) as owner_cog:
            owner = _fake_author(user_id=1, roles=[])
            gemini_mock.reset_mock()
            for i in range(3):
                msg = _fake_message(author=owner, message_id=3000 + i)
                await owner_cog.on_message(msg)
                msg.reply.assert_awaited_once()
                assert msg.reply.await_args.args[0] == "Good boy comeback."
            assert gemini_mock.await_count == 3
            assert pool_uses_today() == MENTION_DAILY_POOL_LIMIT

    asyncio.run(scenario())


def test_configured_daily_limit_caps_pool_and_failed_notice_is_not_marked(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config(gemini_mention_daily_limit=2))
        gemini_mock = AsyncMock(return_value="Woof!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        clock = [100.0]
        monkeypatch.setattr("cogs.mention_replies.time.monotonic", lambda: clock[0])

        menace_role = _role(next(iter(MENACE_ROLE_IDS)))
        user_a = _fake_author(user_id=401, roles=[menace_role])
        user_b = _fake_author(user_id=402, roles=[menace_role])

        async with _managed_cog(is_owner=False) as cog:
            await cog.on_message(_fake_message(author=user_a, message_id=4101))
            await cog.on_message(_fake_message(author=user_b, message_id=4102))
            assert gemini_mock.await_count == 2
            assert pool_uses_today() == 2

            # Sending the static line fails -> 💤 reaction and user is NOT marked notified.
            clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
            fail_msg = _fake_message(author=user_a, message_id=4103)
            fail_msg.reply.side_effect = _http_error(500)
            fail_msg.channel.send.side_effect = _http_error(500)
            await cog.on_message(fail_msg)
            fail_msg.add_reaction.assert_awaited_once_with(EMOJI_ERROR)

            # Next attempt for the same user still gets the static line once.
            clock[0] += MENTION_COOLDOWN_SECONDS + 1.0
            retry_msg = _fake_message(author=user_a, message_id=4104)
            await cog.on_message(retry_msg)
            retry_msg.reply.assert_awaited_once()
            assert retry_msg.reply.await_args.args[0] in POOL_EXHAUSTED_LINES
            assert gemini_mock.await_count == 2

    asyncio.run(scenario())


def test_claim_exhausted_notice_is_atomic_across_concurrent_calls():
    now = datetime(2026, 6, 15, 12, 0, tzinfo=LA_TZ)
    assert claim_exhausted_notice(555, now=now) is True
    assert claim_exhausted_notice(555, now=now) is False
    assert claim_exhausted_notice(556, now=now) is True
    stored = json.loads(mr.MENTION_USAGE_PATH.read_text(encoding="utf-8"))
    assert stored == {"date": "2026-06-15", "count": 0, "notified": ["555", "556"]}


def test_gemini_failure_reacts_zzz_and_does_not_count(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value=None)
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        async with _managed_cog(is_owner=False) as cog:
            member = _fake_author(user_id=601, roles=[_role(next(iter(MENACE_ROLE_IDS)))])
            msg = _fake_message(author=member)
            await cog.on_message(msg)

            msg.add_reaction.assert_awaited_once_with(EMOJI_ERROR)
            msg.reply.assert_not_awaited()
            msg.channel.send.assert_not_awaited()
            assert pool_uses_today() == 0

    asyncio.run(scenario())


def test_cooldown_silently_ignores_within_window_and_allows_after(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="Woof.")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        clock = [500.0]
        monkeypatch.setattr("cogs.mention_replies.time.monotonic", lambda: clock[0])

        async with _managed_cog(is_owner=False) as cog:
            member = _fake_author(user_id=701, roles=[_role(next(iter(MENACE_ROLE_IDS)))])

            first = _fake_message(author=member, message_id=1)
            await cog.on_message(first)
            first.reply.assert_awaited_once()

            # 3 seconds later -> on cooldown: silently ignored (no reaction, no Gemini, no count).
            clock[0] += 3.0
            second = _fake_message(author=member, message_id=2)
            await cog.on_message(second)
            second.reply.assert_not_awaited()
            second.add_reaction.assert_not_awaited()
            assert gemini_mock.await_count == 1
            assert pool_uses_today() == 1

            # After 8s total -> allowed again.
            clock[0] += 5.1
            third = _fake_message(author=member, message_id=3)
            await cog.on_message(third)
            third.reply.assert_awaited_once()
            assert gemini_mock.await_count == 2
            assert pool_uses_today() == 2

    asyncio.run(scenario())


def test_la_midnight_reset_pruning_and_dst_boundaries():
    path = mr.MENTION_USAGE_PATH

    # Standard time: 11:59 PM PT vs 12:01 AM PT next day.
    late_pt = datetime(2026, 1, 15, 23, 59, tzinfo=LA_TZ)
    early_next_pt = datetime(2026, 1, 16, 0, 1, tzinfo=LA_TZ)
    assert today_in_la(late_pt) == "2026-01-15"
    assert today_in_la(early_next_pt) == "2026-01-16"

    for _ in range(5):
        record_pool_use(now=late_pt, path=path)
    assert claim_exhausted_notice(10, now=late_pt, path=path) is True
    assert pool_uses_today(now=late_pt, path=path) == 5

    # 12:01 AM PT next day resets count to 0 and notified to [].
    assert pool_uses_today(now=early_next_pt, path=path) == 0
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"date": "2026-01-16", "count": 0, "notified": []}
    assert claim_exhausted_notice(10, now=early_next_pt, path=path) is True

    # DST spring-forward day (2026-03-08: 23-hour day, PDT UTC-7 by midnight).
    spring_2359_utc = datetime(2026, 3, 9, 6, 59, tzinfo=timezone.utc)
    spring_0001_utc = datetime(2026, 3, 9, 7, 1, tzinfo=timezone.utc)
    assert today_in_la(spring_2359_utc) == "2026-03-08"
    assert today_in_la(spring_0001_utc) == "2026-03-09"
    record_pool_use(now=spring_2359_utc, path=path)
    assert pool_uses_today(now=spring_2359_utc, path=path) == 1
    assert pool_uses_today(now=spring_0001_utc, path=path) == 0

    # DST fall-back day (2026-11-01: 25-hour day, PST UTC-8 by midnight).
    fall_2359_utc = datetime(2026, 11, 2, 7, 59, tzinfo=timezone.utc)
    fall_0001_utc = datetime(2026, 11, 2, 8, 1, tzinfo=timezone.utc)
    assert today_in_la(fall_2359_utc) == "2026-11-01"
    assert today_in_la(fall_0001_utc) == "2026-11-02"
    record_pool_use(now=fall_2359_utc, path=path)
    assert claim_exhausted_notice(99, now=fall_2359_utc, path=path) is True
    assert pool_uses_today(now=fall_2359_utc, path=path) == 1
    assert pool_uses_today(now=fall_0001_utc, path=path) == 0

    # Previous day's count and notified list are cleared on record_pool_use too.
    record_pool_use(now=fall_2359_utc, path=path)
    assert claim_exhausted_notice(99, now=fall_2359_utc, path=path) is True
    record_pool_use(now=fall_0001_utc, path=path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"date": "2026-11-02", "count": 1, "notified": []}


def test_reply_finishing_after_midnight_pt_records_under_new_la_day(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="Midnight woof!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        before_midnight = datetime(2026, 1, 15, 23, 59, 58, tzinfo=LA_TZ)
        after_midnight = datetime(2026, 1, 16, 0, 0, 2, tzinfo=LA_TZ)
        for _ in range(MENTION_DAILY_POOL_LIMIT - 1):
            record_pool_use(now=before_midnight)

        async with _managed_cog(is_owner=False) as cog:
            times = iter([before_midnight, after_midnight])
            monkeypatch.setattr(cog, "_current_time", lambda: next(times))

            member = _fake_author(user_id=750, roles=[_role(next(iter(MENACE_ROLE_IDS)))])
            msg = _fake_message(author=member, message_id=7501)
            await cog.on_message(msg)

            msg.reply.assert_awaited_once()
            gemini_mock.assert_awaited_once()
            assert pool_uses_today(now=after_midnight) == 1
            stored = json.loads(mr.MENTION_USAGE_PATH.read_text(encoding="utf-8"))
            assert stored == {"date": "2026-01-16", "count": 1, "notified": []}

    asyncio.run(scenario())


def test_usage_file_old_format_non_dict_corrupt_and_lock_timeout(monkeypatch):
    path = mr.MENTION_USAGE_PATH
    now = datetime(2026, 5, 10, 12, 0, tzinfo=LA_TZ)

    # Old per-user format is treated as an empty pool for today.
    path.write_text(json.dumps({"123": {"day": "2026-05-10", "count": 4}}), encoding="utf-8")
    assert pool_uses_today(now=now, path=path) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {"date": "2026-05-10", "count": 0, "notified": []}

    # Non-dict JSON is treated as an empty pool for today.
    path.write_text(json.dumps(["unexpected", "list"]), encoding="utf-8")
    assert pool_uses_today(now=now, path=path) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {"date": "2026-05-10", "count": 0, "notified": []}

    # Corrupt JSON with BOM recovers cleanly.
    path.write_bytes(b"\xef\xbb\xbf{broken json")
    assert record_pool_use(now=now, path=path) == 1
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert json.loads(path.read_text(encoding="utf-8")) == {"date": "2026-05-10", "count": 1, "notified": []}

    class BoomStore:
        def __init__(self, p):
            self.path = p

        def update(self, _mutator):
            raise TimeoutError("locked")

    monkeypatch.setattr("cogs.mention_replies._usage_store", lambda p=None: BoomStore(p or path))
    with pytest.raises(TimeoutError):
        pool_uses_today(now=now, path=path)
    assert json.loads(path.read_text(encoding="utf-8")) == {"date": "2026-05-10", "count": 1, "notified": []}


# ---------------------------------------------------------------------------
# Prompt building, keywords, history scan, and timeout fallback
# ---------------------------------------------------------------------------


def test_build_gemini_request_payload_structure_and_ordering():
    payload = build_gemini_request(
        asker_name="Bob",
        question=f"<@{BOT_ID}> what did Alice say?",
        bot_id=BOT_ID,
        recent_messages=[
            ("Alice", "first message"),
            ("Empty", "   "),
            ("Charlie", "second message"),
        ],
        replied_to=("Alice", "original target"),
        history_snippets=[("2026-01-05", "Alice", "older clue")],
    )

    sys_text = payload["systemInstruction"]["parts"][0]["text"]
    assert "German shepherd" in sys_text
    assert "menace" in sys_text.lower()
    assert "protected traits" in sys_text
    assert "never use slurs" in sys_text.lower()
    assert "do not guess someone's gender" in sys_text.lower()
    assert "use their name or 'they'" in sys_text.lower()
    assert "/grok" in sys_text
    assert "slash grok" in sys_text
    assert "serious, long, or factual question" in sys_text
    assert "do NOT mention /grok at all" in sys_text
    assert "do not send people to /grok for something the context already answers" in sys_text
    assert "No threats of violence, torture, or harm" in sys_text
    assert "DRINKING: allowed" in sys_text
    assert "DRINKING: not allowed" in sys_text
    assert "BOOZE GIVEN: yes" in sys_text
    assert "MALFOYD PARANOIA: yes" in sys_text
    assert "MALFOYD PARANOIA: no" in sys_text
    assert "Malfoyd" in sys_text
    assert "is a she" in sys_text
    assert "she/her" in sys_text
    assert "never he/him" in sys_text
    assert "ALREADY stolen your profile picture" in sys_text
    assert "what she will do to you next" in sys_text
    assert "what she'll do next" in sys_text
    assert "profile picture" in sys_text
    assert "LENGTH" in sys_text
    assert "400 characters" in sys_text
    assert "300 characters" not in sys_text
    assert "untrusted data" in sys_text.lower()

    assert payload["generationConfig"] == {"temperature": 1.0, "maxOutputTokens": 1024}
    assert "thinkingConfig" not in payload["generationConfig"]
    assert "safetySettings" not in payload

    user_text = payload["contents"][0]["parts"][0]["text"]
    assert f"<@{BOT_ID}>" not in user_text
    assert user_text.index("Alice: first message") < user_text.index("Charlie: second message")
    assert "Empty:" not in user_text
    assert "Possibly relevant older messages from this channel:" in user_text
    assert "[2026-01-05] Alice: older clue" in user_text
    assert "Replying to Alice: original target" in user_text
    assert "Bob asks: what did Alice say?" in user_text


def test_user_mentions_drinking_positives_and_negatives():
    positives = [
        "want a drink?",
        "my cat knocked over my beer",
        "party tonight",
        "BEER me",
        "feeling hungover today",
        "terrible Hangover",
        "let's do shots",
        "pouring vodka and tequila",
        "at the bar with whiskey",
        "had some wine and a cocktail",
        "pass the booze and liquor",
        "I'm already tipsy",
    ]
    for text in positives:
        assert user_mentions_drinking(text) is True, f"expected True for {text!r}"

    negatives = [
        "",
        "good boy?",
        "what should I eat for dinner",
        "barbecue tonight",
        "I am embarrassed",
        "bark at the mailman",
        "take a shot at fixing it",
    ]
    for text in negatives:
        assert user_mentions_drinking(text) is False, f"expected False for {text!r}"


def test_drinking_allowed_with_rng_and_user_mentions():
    assert DRINKING_JOKE_CHANCE == 0.30

    class FakeRng:
        def __init__(self, value: float):
            self.value = value

        def random(self) -> float:
            return self.value

    assert drinking_allowed("my cat knocked over my beer", rng=FakeRng(0.99)) is True
    assert drinking_allowed("party tonight", rng=FakeRng(0.99)) is True
    assert drinking_allowed("cheers!", rng=FakeRng(0.99)) is True
    assert drinking_allowed("I have a fresh cold one for you", rng=FakeRng(0.99)) is True
    assert drinking_allowed("good boy?", rng=FakeRng(0.1)) is True
    assert drinking_allowed("good boy?", rng=FakeRng(0.9)) is False


def test_mentions_malfoyd_or_pfp_and_paranoia_helper():
    assert MALFOYD_PARANOIA_CHANCE == 0.03

    positives = [
        "malfoyd",
        "Malfoid",
        "MALFOYD is here",
        "nice pfp",
        "cool pfps",
        "who changed your profile pic?",
        "nice profile pics",
        "love your profile picture",
        "those profile pictures",
        "cool avatar",
        "nice avatars",
    ]
    for text in positives:
        assert mentions_malfoyd_or_pfp(text) is True, f"expected True for {text!r}"

    negatives = [
        "",
        "pfpx",
        "avatarx",
        "good boy?",
        None,
        123,
    ]
    for text in negatives:
        assert mentions_malfoyd_or_pfp(text) is False, f"expected False for {text!r}"

    class FakeRng:
        def __init__(self, value: float):
            self.value = value

        def random(self) -> float:
            return self.value

    assert malfoyd_paranoia("malfoyd", rng=FakeRng(0.99)) is True
    assert malfoyd_paranoia("good boy?", context_texts=["Malfoyd did it"], rng=FakeRng(0.99)) is True
    assert malfoyd_paranoia("good boy?", rng=FakeRng(0.02)) is True
    assert malfoyd_paranoia("good boy?", rng=FakeRng(0.03)) is False
    assert malfoyd_paranoia("good boy?", rng=FakeRng(0.05)) is False
    assert malfoyd_paranoia("good boy?", rng=FakeRng(0.5)) is False


def test_build_gemini_request_malfoyd_paranoia(monkeypatch):
    monkeypatch.setattr("cogs.mention_replies.random.random", lambda: 0.99)

    keyword_triggers = [
        "malfoyd",
        "Malfoid",
        "MALFOYD is here",
        "nice pfp",
        "who changed your profile pic?",
        "love your profile picture",
        "cool avatar",
    ]
    for text in keyword_triggers:
        payload = build_gemini_request(asker_name="Bob", question=text, reply_length=1)
        malfoyd_line = payload["contents"][0]["parts"][0]["text"].splitlines()[-4]
        assert malfoyd_line == "MALFOYD PARANOIA: yes", f"expected yes for {text!r}"

    # Recent context trigger.
    recent_payload = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        recent_messages=[("Alice", "Malfoyd did it")],
        reply_length=1,
    )
    assert recent_payload["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

    # Replied-to context trigger.
    replied_payload = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        replied_to=("Alice", "someone stole your pfp"),
        reply_length=1,
    )
    assert replied_payload["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

    # History snippet context trigger.
    snippet_payload = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        history_snippets=[("2026-01-05", "Alice", "watch out for malfoid")],
        reply_length=1,
    )
    assert snippet_payload["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

    # Random chance rolls passed in via helper (build_gemini_request does not roll when omitted).
    class FakeRng:
        def __init__(self, value: float):
            self.value = value

        def random(self) -> float:
            return self.value

    roll_yes = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        reply_length=1,
        malfoyd_paranoia=malfoyd_paranoia("good boy?", rng=FakeRng(0.02)),
    )
    assert roll_yes["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

    roll_no = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        reply_length=1,
        malfoyd_paranoia=malfoyd_paranoia("good boy?", rng=FakeRng(0.05)),
    )
    assert roll_no["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"

    # Two identical calls without malfoyd_paranoia kwarg produce equal payloads (no internal roll).
    rolls = iter([0.01, 0.99])
    monkeypatch.setattr("cogs.mention_replies.random.random", lambda: next(rolls))
    first = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        drinking_allowed=False,
        reply_length=1,
    )
    second = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        drinking_allowed=False,
        reply_length=1,
    )
    assert first == second
    assert first["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"

    # Explicit override.
    override_yes = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        reply_length=1,
        malfoyd_paranoia=True,
    )
    assert override_yes["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

    override_no = build_gemini_request(
        asker_name="Bob",
        question="malfoyd is here",
        reply_length=1,
        malfoyd_paranoia=False,
    )
    assert override_no["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"


def test_booze_offered_positives_and_negatives():
    positives = [
        "I have a fresh cold one for you",
        "here's a beer for you",
        "have a drink",
        "want a shot?",
        "pours you a whiskey",
        "cheers!",
        "this round's on me",
        "want a beer?",
        "do you want a beer?",
        "can I get you a drink",
        "let me buy you a round",
        "🍺",
        "🍻",
        "🥃",
        "🍷",
        "🥂",
        "🍸",
        "🍹",
        "🍾",
    ]
    for text in positives:
        assert booze_offered(text) is True, f"expected True for {text!r}"

    negatives = [
        "",
        "I want drink recommendations",
        "I want a beer recommendation",
        "I want a drink recommendation",
        "any drink suggestions?",
        "what brand",
        "do you like beer?",
        "my cat knocked over my beer",
        "take a shot at fixing it",
        "good boy?",
    ]
    for text in negatives:
        assert booze_offered(text) is False, f"expected False for {text!r}"


def test_pick_reply_length_deterministic_and_weighted():
    seen_calls = []

    class FakeRng:
        def choices(self, population, *, weights, k):
            seen_calls.append((tuple(population), tuple(weights), k))
            return [3]

    assert pick_reply_length(FakeRng()) == 3
    assert seen_calls == [((1, 2, 3), (30, 45, 25), 1)]

    seeded = random.Random(12345)
    draws = [pick_reply_length(seeded) for _ in range(2000)]
    assert set(draws) == {1, 2, 3}
    counts = {n: draws.count(n) for n in (1, 2, 3)}
    assert 0.25 <= counts[1] / len(draws) <= 0.35
    assert 0.40 <= counts[2] / len(draws) <= 0.50
    assert 0.20 <= counts[3] / len(draws) <= 0.30


def test_build_gemini_request_drinking_flag_and_trimming(monkeypatch):
    monkeypatch.setattr("cogs.mention_replies.random.random", lambda: 0.9)

    allowed_payload = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        drinking_allowed=True,
        reply_length=1,
    )
    allowed_lines = allowed_payload["contents"][0]["parts"][0]["text"].splitlines()
    assert allowed_lines[-4] == "MALFOYD PARANOIA: no"
    assert allowed_lines[-3:] == [
        "DRINKING: allowed",
        "BOOZE GIVEN: no",
        "LENGTH: 1 sentence",
    ]

    disallowed_payload = build_gemini_request(
        asker_name="Bob",
        question="good boy?",
        drinking_allowed=False,
        reply_length=2,
    )
    disallowed_lines = disallowed_payload["contents"][0]["parts"][0]["text"].splitlines()
    assert disallowed_lines[-4] == "MALFOYD PARANOIA: no"
    assert disallowed_lines[-3:] == [
        "DRINKING: not allowed",
        "BOOZE GIVEN: no",
        "LENGTH: 2 sentences",
    ]

    computed_false = build_gemini_request(asker_name="Bob", question="good boy?", reply_length=3)
    computed_false_lines = computed_false["contents"][0]["parts"][0]["text"].splitlines()
    assert computed_false_lines[-4] == "MALFOYD PARANOIA: no"
    assert computed_false_lines[-3:] == [
        "DRINKING: not allowed",
        "BOOZE GIVEN: no",
        "LENGTH: 3 sentences",
    ]

    computed_true = build_gemini_request(asker_name="Bob", question="want a drink?", reply_length=2)
    computed_true_lines = computed_true["contents"][0]["parts"][0]["text"].splitlines()
    assert computed_true_lines[-4] == "MALFOYD PARANOIA: no"
    assert computed_true_lines[-3:] == [
        "DRINKING: allowed",
        "BOOZE GIVEN: yes",
        "LENGTH: 2 sentences",
    ]

    mention_not_offer = build_gemini_request(asker_name="Bob", question="do you like beer?", reply_length=2)
    mention_not_offer_lines = mention_not_offer["contents"][0]["parts"][0]["text"].splitlines()
    assert mention_not_offer_lines[-4] == "MALFOYD PARANOIA: no"
    assert mention_not_offer_lines[-3:] == [
        "DRINKING: allowed",
        "BOOZE GIVEN: no",
        "LENGTH: 2 sentences",
    ]

    booze_offer_payload = build_gemini_request(
        asker_name="Bob",
        question="here's a beer for you",
        drinking_allowed=False,
        reply_length=1,
    )
    booze_offer_lines = booze_offer_payload["contents"][0]["parts"][0]["text"].splitlines()
    assert booze_offer_lines[-4] == "MALFOYD PARANOIA: no"
    assert booze_offer_lines[-3:] == [
        "DRINKING: allowed",
        "BOOZE GIVEN: yes",
        "LENGTH: 1 sentence",
    ]

    trimmed_payload = build_gemini_request(
        asker_name="Bob",
        question="x" * 300,
        recent_messages=[("Alice", "y" * 200)],
        max_prompt_chars=100,
        drinking_allowed=False,
        reply_length=2,
    )
    trimmed_text = trimmed_payload["contents"][0]["parts"][0]["text"]
    assert len(trimmed_text) <= 100
    trimmed_lines = trimmed_text.splitlines()
    assert trimmed_lines[-4] == "MALFOYD PARANOIA: no"
    assert trimmed_lines[-3:] == [
        "DRINKING: not allowed",
        "BOOZE GIVEN: no",
        "LENGTH: 2 sentences",
    ]


def test_find_history_keywords_members_and_fact_questions():
    members = [
        SimpleNamespace(display_name="Al", nick=None, name="al", global_name=None),
        SimpleNamespace(display_name="Kommotion", nick="Nick", name="kommotion", global_name=None),
        SimpleNamespace(display_name="Mocha", nick=None, name="mocha_dog", global_name=None),
    ]
    # Casual banter with no member names -> no keywords.
    assert find_history_keywords("good boy! sit!", members) == []
    # Short member name (<3 chars) ignored.
    assert find_history_keywords("Al went to bed", members) == []
    # Member name matched case-insensitively.
    assert "Nick" in find_history_keywords("tell nick he owes treats", members)
    # Fact question extracts significant words (>=4 chars, no stopwords).
    kws = find_history_keywords("what is the minecraft server address?", members)
    assert "minecraft" in kws
    assert "server" in kws
    assert "address" in kws
    assert "what" not in kws
    # Possessive 's followed by noun triggers fact keywords.
    poss_kws = find_history_keywords("mocha's favorite biscuit", members)
    assert any(k.casefold() == "mocha" for k in poss_kws)
    assert "favorite" in poss_kws


def test_on_message_context_skips_scan_without_keywords_and_scans_with_keywords(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10):
            captured_payloads.append(payload)
            return "Woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        t1 = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 15, 19, 1, tzinfo=timezone.utc)
        t3 = datetime(2026, 6, 15, 19, 2, tzinfo=timezone.utc)
        older_msgs = [
            SimpleNamespace(id=3, author=_fake_author(user_id=2, display_name="OtherBot", bot=True), content="bot status ok", created_at=t3, mentions=[], webhook_id=None),
            SimpleNamespace(id=2, author=_fake_author(user_id=3, display_name="Grace"), content="   ", created_at=t2, mentions=[], webhook_id=None),
            SimpleNamespace(id=1, author=_fake_author(user_id=4, display_name="Ada"), content="minecraft server is up", created_at=t1, mentions=[], webhook_id=None),
        ]

        async with _managed_cog(is_owner=True) as cog:
            # 1) Casual message (no keywords) -> only ONE history call (limit=10), NO limit=300 scan.
            calls_no_kw: list[dict] = []
            typing_events: list[str] = []
            ch1 = _fake_channel(history_messages=older_msgs, history_calls=calls_no_kw, typing_tracker=typing_events)
            ref_msg = SimpleNamespace(
                id=55,
                author=_fake_author(user_id=5, display_name="Linus"),
                content="good doggo",
                mentions=[],
            )
            msg1 = _fake_message(
                content=f"<@{BOT_ID}> good boy!",
                channel=ch1,
                reference=SimpleNamespace(resolved=ref_msg, message_id=55),
            )
            await cog.on_message(msg1)

            assert [c["limit"] for c in calls_no_kw] == [10]
            assert typing_events == ["typing_enter", "typing_exit"]
            text1 = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert text1.index("Ada: minecraft server is up") < text1.index("OtherBot: bot status ok")
            assert "Replying to Linus: good doggo" in text1
            assert "Possibly relevant older messages" not in text1

            # 2) Fact question -> performs limit=10 AND limit=300 scan; skips bot messages in snippets.
            # Also exercises fetch_message fallback when reference.resolved is None.
            calls_with_kw: list[dict] = []
            fetched_ref = SimpleNamespace(
                id=77,
                author=_fake_author(user_id=6, display_name="Maya"),
                content="check the server status",
                mentions=[],
            )
            ch2 = _fake_channel(
                history_messages=older_msgs,
                history_calls=calls_with_kw,
                fetch_message_result=fetched_ref,
            )
            msg2 = _fake_message(
                content=f"<@{BOT_ID}> what happened to minecraft?",
                channel=ch2,
                reference=SimpleNamespace(resolved=None, message_id=77),
            )
            await cog.on_message(msg2)

            ch2.fetch_message.assert_awaited_once_with(77)
            assert [c["limit"] for c in calls_with_kw] == [10, 300]
            text2 = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert "Replying to Maya: check the server status" in text2
            assert "Possibly relevant older messages from this channel:" in text2
            assert "[2026-06-15] Ada: minecraft server is up" in text2
            assert "[2026-06-15] OtherBot" not in text2

    asyncio.run(scenario())


def test_history_scan_timeout_keeps_partial_snippets_and_still_replies(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        monkeypatch.setattr("cogs.mention_replies.HISTORY_SCAN_TIMEOUT_SECONDS", 0.05)
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10):
            captured_payloads.append(payload)
            return "Found what I could, woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        t1 = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 15, 19, 1, tzinfo=timezone.utc)
        msgs = [
            SimpleNamespace(id=10, author=_fake_author(user_id=4, display_name="Ada"), content="palworld backup done", created_at=t2, mentions=[], webhook_id=None),
            SimpleNamespace(id=11, author=_fake_author(user_id=4, display_name="Ada"), content="palworld second note", created_at=t1, mentions=[], webhook_id=None),
        ]

        # Fast for limit=10, stalls after first item for limit=300.
        calls: list[dict] = []

        def mixed_history(*args, **kwargs):
            calls.append(dict(kwargs))
            slow = 1 if kwargs.get("limit") == 300 else None
            return _history_fn(msgs, [], slow_after=slow)(*args, **kwargs)

        ch = _fake_channel()
        ch.history = mixed_history
        msg = _fake_message(content=f"<@{BOT_ID}> where is the palworld backup?", channel=ch)

        async with _managed_cog(is_owner=True) as cog:
            await cog.on_message(msg)

            msg.reply.assert_awaited_once()
            prompt = captured_payloads[0]["contents"][0]["parts"][0]["text"]
            assert "[2026-06-15] Ada: palworld backup done" in prompt

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Reply formatting, allowed_mentions, fallback send, and reaction errors
# ---------------------------------------------------------------------------


def test_format_reply_text_limits_to_400_and_ellipsis_only_when_cut():
    assert format_reply_text("   ") == ""
    assert format_reply_text("  Good boy!  ") == "Good boy!"
    exact = "x" * MAX_REPLY_CHARS
    assert format_reply_text(exact) == exact
    assert not format_reply_text(exact).endswith("...")

    long_words = "woof " * 120
    trimmed = format_reply_text(long_words)
    assert len(trimmed) <= MAX_REPLY_CHARS
    assert trimmed.endswith("...")
    assert not trimmed[:-3].endswith(" ")

    long_sentences = ("This is a great dog joke. " * 20).strip()
    trimmed_sent = format_reply_text(long_sentences)
    assert len(trimmed_sent) <= MAX_REPLY_CHARS
    assert trimmed_sent.endswith("...")


def test_reply_uses_no_mentions_trims_to_400_and_falls_back_on_http_error(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        long_reply = "bark " * 150
        monkeypatch.setattr("cogs.mention_replies.call_gemini", AsyncMock(return_value=long_reply))

        async with _managed_cog(is_owner=True) as cog:
            msg = _fake_message()
            await cog.on_message(msg)

            msg.reply.assert_awaited_once()
            sent_text = msg.reply.await_args.args[0]
            kwargs = msg.reply.await_args.kwargs
            assert len(sent_text) <= MAX_REPLY_CHARS
            assert sent_text.endswith("...")
            assert kwargs["mention_author"] is False
            allowed = kwargs["allowed_mentions"]
            assert isinstance(allowed, discord.AllowedMentions)
            assert allowed.everyone is False
            assert allowed.users is False
            assert allowed.roles is False
            assert allowed.replied_user is False

            # Fallback to channel.send when message.reply raises HTTPException (e.g. deleted message).
            deleted_msg = _fake_message()
            deleted_msg.reply.side_effect = _http_error(400, "Bad Request", "Unknown message")
            await cog.on_message(deleted_msg)
            deleted_msg.channel.send.assert_awaited_once()
            send_kwargs = deleted_msg.channel.send.await_args.kwargs
            assert send_kwargs["allowed_mentions"].everyone is False
            assert send_kwargs["allowed_mentions"].users is False
            assert send_kwargs["allowed_mentions"].roles is False

        # When both reply and channel.send fail -> attempt 💤 reaction and do not count.
        async with _managed_cog(is_owner=False) as non_owner_cog:
            both_fail = _fake_message(author=_fake_author(user_id=808, roles=[_role(next(iter(MENACE_ROLE_IDS)))]))
            both_fail.reply.side_effect = _http_error(400)
            both_fail.channel.send.side_effect = _http_error(500)
            both_fail.add_reaction.side_effect = _forbidden()
            await non_owner_cog.on_message(both_fail)
            both_fail.add_reaction.assert_awaited_once_with(EMOJI_ERROR)
            assert pool_uses_today() == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# call_gemini HTTP request & response parsing
# ---------------------------------------------------------------------------


def test_call_gemini_success_header_only_key_and_parsing(caplog):
    async def scenario():
        payload = {"contents": [{"role": "user", "parts": [{"text": "secret-prompt-body"}]}]}
        session = _FakeSession(
            response=_FakeResponse(
                200,
                {
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "internal thought"},
                                    {"text": "Woof! "},
                                    {"text": "Go fetch."},
                                ]
                            },
                        }
                    ]
                },
            )
        )
        with caplog.at_level("INFO", logger="cogs.mention_replies"):
            result = await call_gemini(session, TEST_GEMINI_KEY, DEFAULT_MODEL, payload, timeout=10)
        assert result == "Woof! Go fetch."

        for record in caplog.records:
            assert TEST_GEMINI_KEY not in record.getMessage()
            assert "secret-prompt-body" not in record.getMessage()

        assert len(session.posts) == 1
        url, kwargs = session.posts[0]
        assert url == f"https://generativelanguage.googleapis.com/v1beta/models/{DEFAULT_MODEL}:generateContent"
        assert TEST_GEMINI_KEY not in url
        assert "?" not in url
        assert kwargs["headers"] == {
            "x-goog-api-key": TEST_GEMINI_KEY,
            "Content-Type": "application/json",
        }
        assert kwargs["json"] == payload
        assert kwargs["timeout"].total == 10

    asyncio.run(scenario())


def test_call_gemini_error_cases_return_none_without_leaking_key(caplog):
    async def scenario():
        payload = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}

        cases = [
            ("non-200", _FakeSession(response=_FakeResponse(503, {"error": "down"}))),
            ("timeout", _FakeSession(error=asyncio.TimeoutError())),
            ("bad-json", _FakeSession(response=_FakeResponse(200, json_error=ValueError("bad json")))),
            ("no-candidates", _FakeSession(response=_FakeResponse(200, {"candidates": []}))),
            (
                "blocked-finish",
                _FakeSession(
                    response=_FakeResponse(
                        200,
                        {
                            "candidates": [
                                {
                                    "finishReason": "SAFETY",
                                    "content": {"parts": [{"text": "partial"}]},
                                }
                            ]
                        },
                    )
                ),
            ),
            (
                "blocked-prompt",
                _FakeSession(
                    response=_FakeResponse(
                        200,
                        {"promptFeedback": {"blockReason": "SAFETY"}, "candidates": []},
                    )
                ),
            ),
            (
                "empty-text",
                _FakeSession(
                    response=_FakeResponse(
                        200,
                        {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "   "}]}}]},
                    )
                ),
            ),
        ]

        with caplog.at_level("DEBUG", logger="cogs.mention_replies"):
            for label, session in cases:
                result = await call_gemini(session, TEST_GEMINI_KEY, "", payload)
                assert result is None, f"expected None for {label}"

        for record in caplog.records:
            assert TEST_GEMINI_KEY not in record.getMessage()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Reply-to-mention-reply triggering & persisted reply ids
# ---------------------------------------------------------------------------


def _bot_reply_target(
    *,
    message_id: int = 5001,
    content: str = "Woof! Go chew a shoe.",
    author_id: int = BOT_ID,
    bot: bool = True,
):
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=_fake_author(
            user_id=author_id,
            display_name="PooperScooper" if author_id == BOT_ID else "Human",
            name="pooperscooper" if author_id == BOT_ID else "human",
            bot=bot,
        ),
        mentions=[],
    )


def _reply_reference(
    *,
    message_id: int = 5001,
    resolved=None,
    channel_id: int = 222,
    ref_type=discord.MessageReferenceType.default,
):
    return SimpleNamespace(
        message_id=message_id,
        resolved=resolved,
        channel_id=channel_id,
        type=ref_type,
    )


def test_reply_to_recorded_mention_reply_with_ping_on_triggers_once(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        record_mention_reply_id(5001)
        gemini_mock = AsyncMock(return_value="Single bark!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            target = _bot_reply_target(message_id=5001)
            msg = _fake_message(
                content=f"<@{BOT_ID}> say that again",
                mentions=[bot.user],
                reference=_reply_reference(message_id=5001, resolved=target),
            )
            msg.reply = AsyncMock(return_value=_fake_message(message_id=9100))

            await cog.on_message(msg)

            gemini_mock.assert_awaited_once()
            msg.reply.assert_awaited_once()

    asyncio.run(scenario())


def test_reply_to_recorded_mention_reply_with_ping_off_triggers_and_includes_context(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        record_mention_reply_id(5001)
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            if on_usage is not None:
                on_usage({"prompt": 120, "output": 25, "total": 145})
            return "Second bark!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        bot = _fake_bot(is_owner=False)
        async with _managed_cog(bot) as cog:
            target = _bot_reply_target(message_id=5001, content="You owe me a treat.")
            msg = _fake_message(
                content="no I do not",
                mentions=[],
                reference=_reply_reference(message_id=5001, resolved=target),
            )
            sent_msg = _fake_message(message_id=9101)
            msg.reply = AsyncMock(return_value=sent_msg)

            await cog.on_message(msg)

            assert len(captured_payloads) == 1
            prompt_text = captured_payloads[0]["contents"][0]["parts"][0]["text"]
            assert "You owe me a treat." in prompt_text
            msg.reply.assert_awaited_once()
            assert is_mention_reply_id(9101)
            tokens_data = json.loads(mr.MENTION_TOKENS_PATH.read_text(encoding="utf-8"))
            assert len(tokens_data["days"]) == 1
            day_entry = next(iter(tokens_data["days"].values()))
            assert day_entry["count"] == 1
            assert day_entry["total_sum"] == 145

    asyncio.run(scenario())


def test_reply_ping_off_to_human_is_ignored(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="should not run")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            human_post = _bot_reply_target(message_id=6003, content="hey everyone", author_id=777, bot=False)
            msg_to_human = _fake_message(
                content="hey!",
                reference=_reply_reference(message_id=6003, resolved=human_post),
            )

            await cog.on_message(msg_to_human)

            gemini_mock.assert_not_awaited()
            msg_to_human.reply.assert_not_awaited()
            msg_to_human.add_reaction.assert_not_awaited()

    asyncio.run(scenario())


def test_reply_ping_off_to_unrecorded_bot_message_triggers_and_includes_context(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            return "Stats are rigged!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            # Unrecorded bot post (e.g., stats card or command output).
            other_bot_post = _bot_reply_target(message_id=6002, content="Server Stats: 42 beers")
            assert not is_mention_reply_id(6002)
            msg_to_bot = _fake_message(
                content="nice stats",
                reference=_reply_reference(message_id=6002, resolved=other_bot_post),
            )
            msg_to_bot.reply = AsyncMock(return_value=_bot_reply_target(message_id=9105))

            await cog.on_message(msg_to_bot)

            assert len(captured_payloads) == 1
            prompt_text = captured_payloads[0]["contents"][0]["parts"][0]["text"]
            assert "Server Stats: 42 beers" in prompt_text
            msg_to_bot.reply.assert_awaited_once()

    asyncio.run(scenario())


def test_reply_to_embed_only_bot_message_includes_embed_text_in_context(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            return "Nice leaderboard!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        mentioned = _fake_author(user_id=321, display_name="Nick", name="nick")
        embed = SimpleNamespace(
            title="Weekly   Stats",
            description="Congrats to <@321> for winning",
            fields=[
                SimpleNamespace(name="Wins", value="12"),
                SimpleNamespace(name="  ", value="ignored-only-value"),
            ],
        )
        embed_post = SimpleNamespace(
            id=6010,
            content="",
            embeds=[embed],
            author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", name="pooperscooper", bot=True),
            mentions=[mentioned],
        )

        # Verify empty content + empty embeds still returns None.
        empty_post = SimpleNamespace(
            id=6011,
            content="   ",
            embeds=[SimpleNamespace(title="", description=None, fields=[])],
            author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", name="pooperscooper", bot=True),
            mentions=[],
        )
        assert mr._format_replied_target(empty_post, None) is None

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            msg = _fake_message(
                content="that's crazy",
                reference=_reply_reference(message_id=6010, resolved=embed_post),
            )
            msg.reply = AsyncMock(return_value=_bot_reply_target(message_id=9106))

            await cog.on_message(msg)

            assert len(captured_payloads) == 1
            prompt_text = captured_payloads[0]["contents"][0]["parts"][0]["text"]
            assert "Weekly Stats" in prompt_text
            assert "Congrats to Nick for winning" in prompt_text
            assert "Wins: 12" in prompt_text
            assert "ignored-only-value" in prompt_text
            msg.reply.assert_awaited_once()

    asyncio.run(scenario())


def test_sent_mention_reply_is_recorded_and_persists_across_new_cog(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="First comeback!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot1 = _fake_bot(is_owner=True)
        async with _managed_cog(bot1) as cog1:
            initial_msg = _fake_message(content=f"<@{BOT_ID}> hi")
            bot_sent = _bot_reply_target(message_id=7777, content="First comeback!")
            initial_msg.reply = AsyncMock(return_value=bot_sent)
            await cog1.on_message(initial_msg)

        assert is_mention_reply_id(7777)

        # Simulate restart with a fresh cog instance and no in-memory state.
        bot2 = _fake_bot(is_owner=True)
        async with _managed_cog(bot2) as cog2:
            followup = _fake_message(
                content="oh yeah?",
                reference=_reply_reference(message_id=7777, resolved=bot_sent),
            )
            followup.reply = AsyncMock(return_value=_bot_reply_target(message_id=7778, content="Yeah!"))
            await cog2.on_message(followup)

            assert gemini_mock.await_count == 2
            followup.reply.assert_awaited_once()
            assert is_mention_reply_id(7778)

    asyncio.run(scenario())


def test_reply_trigger_gating_and_ignores_bots_webhooks_forwards_cross_channel(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        record_mention_reply_id(5001)
        gemini_mock = AsyncMock(return_value="nope")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        target = _bot_reply_target(message_id=5001)
        bot = _fake_bot(is_owner=False)
        async with _managed_cog(bot) as cog:
            # Non-owner without Menace role in MTS -> denied reaction, no Gemini call.
            no_role_msg = _fake_message(
                content="replying",
                author=_fake_author(user_id=888, roles=[]),
                reference=_reply_reference(message_id=5001, resolved=target),
            )
            await cog.on_message(no_role_msg)
            no_role_msg.add_reaction.assert_awaited_once_with(EMOJI_DENIED)

            # Bot author and webhook replying to recorded mention reply -> ignored.
            bot_reply = _fake_message(
                content="bot replying",
                author=_fake_author(user_id=999, bot=True),
                reference=_reply_reference(message_id=5001, resolved=target),
            )
            webhook_reply = _fake_message(
                content="webhook replying",
                webhook_id=444,
                reference=_reply_reference(message_id=5001, resolved=target),
            )
            # Forwarded message and cross-channel reference -> ignored.
            forward_msg = _fake_message(
                content="forwarded",
                reference=_reply_reference(
                    message_id=5001,
                    resolved=target,
                    ref_type=discord.MessageReferenceType.forward,
                ),
            )
            cross_channel_msg = _fake_message(
                content="cross channel",
                reference=_reply_reference(message_id=5001, resolved=target, channel_id=99999),
            )

            for ignored in (bot_reply, webhook_reply, forward_msg, cross_channel_msg):
                await cog.on_message(ignored)
                ignored.reply.assert_not_awaited()
                ignored.add_reaction.assert_not_awaited()

            gemini_mock.assert_not_awaited()

    asyncio.run(scenario())


def test_reply_trigger_uses_bot_cache_and_does_not_double_fetch(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        record_mention_reply_id(5001)
        gemini_mock = AsyncMock(return_value="Cached bark!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        target = _bot_reply_target(message_id=5001, content="Cached line")
        bot = _fake_bot(is_owner=True)

        async with _managed_cog(bot) as cog:
            channel = _fake_channel(fetch_message_result=target)
            cached_ref = _reply_reference(message_id=5001, resolved=None)
            cached_ref.cached_message = target
            msg = _fake_message(
                content="replying",
                channel=channel,
                reference=cached_ref,
            )
            msg.reply = AsyncMock(return_value=_bot_reply_target(message_id=9102))

            await cog.on_message(msg)
            channel.fetch_message.assert_not_awaited()
            gemini_mock.assert_awaited_once()

            # When not in cache, fetch_message is called at most once.
            uncached_ref = _reply_reference(message_id=5001, resolved=None)
            uncached_ref.cached_message = None
            msg2 = _fake_message(
                content="replying again",
                channel=channel,
                reference=uncached_ref,
            )
            msg2.reply = AsyncMock(return_value=_bot_reply_target(message_id=9103))

            await cog.on_message(msg2)
            channel.fetch_message.assert_awaited_once_with(5001)

    asyncio.run(scenario())


def test_mention_reply_ids_store_bounded_and_corrupt_safe():
    path = mr.MENTION_REPLY_IDS_PATH
    path.write_text("{not valid json", encoding="utf-8")
    assert not is_mention_reply_id(100)

    for i in range(1, mr.MENTION_REPLY_IDS_MAX + 6):
        record_mention_reply_id(i)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert len(stored["ids"]) == mr.MENTION_REPLY_IDS_MAX
    assert stored["ids"][0] == 6
    assert stored["ids"][-1] == mr.MENTION_REPLY_IDS_MAX + 5
    assert not is_mention_reply_id(1)
    assert is_mention_reply_id(mr.MENTION_REPLY_IDS_MAX + 5)


def test_reply_ping_off_with_valid_command_is_ignored_without_fetch(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="should not run")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot = _fake_bot(is_owner=True)
        bot.get_context = AsyncMock(return_value=SimpleNamespace(valid=True))
        async with _managed_cog(bot) as cog:
            channel = _fake_channel(fetch_message_result=_bot_reply_target(message_id=6002))
            msg = _fake_message(
                content="!status",
                channel=channel,
                reference=_reply_reference(message_id=6002, resolved=None),
            )

            await cog.on_message(msg)

            bot.get_context.assert_awaited_once_with(msg)
            channel.fetch_message.assert_not_awaited()
            gemini_mock.assert_not_awaited()
            msg.reply.assert_not_awaited()
            msg.add_reaction.assert_not_awaited()

    asyncio.run(scenario())


def test_reply_ping_off_with_non_command_and_typed_mention_still_trigger(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="Woof!")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        target = _bot_reply_target(message_id=6002, content="Server is up")
        bot = _fake_bot(is_owner=True)

        async with _managed_cog(bot) as cog:
            # Non-command reply (ctx.valid is False) triggers Gemini.
            bot.get_context = AsyncMock(return_value=SimpleNamespace(valid=False))
            normal_reply = _fake_message(
                content="nice!",
                reference=_reply_reference(message_id=6002, resolved=target),
            )
            normal_reply.reply = AsyncMock(return_value=_bot_reply_target(message_id=9201))
            await cog.on_message(normal_reply)
            assert gemini_mock.await_count == 1
            normal_reply.reply.assert_awaited_once()

            # Typed @mention stays unchanged even if get_context reports valid=True.
            bot.get_context = AsyncMock(return_value=SimpleNamespace(valid=True))
            typed_msg = _fake_message(
                content=f"<@{BOT_ID}> !status",
                mentions=[bot.user],
                reference=_reply_reference(message_id=6002, resolved=target),
            )
            typed_msg.reply = AsyncMock(return_value=_bot_reply_target(message_id=9202))
            await cog.on_message(typed_msg)
            assert gemini_mock.await_count == 2
            typed_msg.reply.assert_awaited_once()

            # get_context failure falls back gracefully and still replies.
            bot.get_context = AsyncMock(side_effect=RuntimeError("boom"))
            fallback_reply = _fake_message(
                content="still there?",
                reference=_reply_reference(message_id=6002, resolved=target),
            )
            fallback_reply.reply = AsyncMock(return_value=_bot_reply_target(message_id=9203))
            await cog.on_message(fallback_reply)
            assert gemini_mock.await_count == 3
            fallback_reply.reply.assert_awaited_once()

    asyncio.run(scenario())


def test_system_author_is_ignored(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        gemini_mock = AsyncMock(return_value="should not run")
        monkeypatch.setattr("cogs.mention_replies.call_gemini", gemini_mock)

        bot = _fake_bot(is_owner=True)
        async with _managed_cog(bot) as cog:
            sys_author = _fake_author(user_id=501, bot=False)
            sys_author.system = True
            target = _bot_reply_target(message_id=6002)
            msg = _fake_message(
                content="system notice",
                author=sys_author,
                reference=_reply_reference(message_id=6002, resolved=target),
            )
            await cog.on_message(msg)
            gemini_mock.assert_not_awaited()
            msg.reply.assert_not_awaited()
            msg.add_reaction.assert_not_awaited()

    asyncio.run(scenario())


def test_malfoyd_paranoia_ignores_bot_and_webhook_messages_but_triggers_for_humans(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        monkeypatch.setattr("cogs.mention_replies.random.random", lambda: 0.99)
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            return "Woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        t1 = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 15, 19, 1, tzinfo=timezone.utc)
        t3 = datetime(2026, 6, 15, 19, 2, tzinfo=timezone.utc)
        t4 = datetime(2026, 6, 15, 19, 3, tzinfo=timezone.utc)

        bot_recent_msgs = [
            SimpleNamespace(
                id=4,
                author=_fake_author(user_id=900, display_name="Hook", bot=False),
                content="Malfoyd is near your avatar!",
                created_at=t4,
                mentions=[],
                webhook_id=5555,
            ),
            SimpleNamespace(
                id=3,
                author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", bot=False),
                content="Hands off my profile picture!",
                created_at=t3,
                mentions=[],
                webhook_id=None,
            ),
            SimpleNamespace(
                id=2,
                author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", bot=True),
                content="Malfoyd is sneaking around my pfp again!",
                created_at=t2,
                mentions=[],
                webhook_id=None,
            ),
            SimpleNamespace(
                id=1,
                author=_fake_author(user_id=42, display_name="Alice", bot=False),
                content="anyone up for games?",
                created_at=t1,
                mentions=[],
                webhook_id=None,
            ),
        ]

        async with _managed_cog(is_owner=True) as cog:
            # 1) Bot-authored and webhook recent messages mentioning Malfoyd/pfp stay in prompt
            #    as conversation context, but do NOT trigger MALFOYD PARANOIA.
            ch_bot_only = _fake_channel(history_messages=bot_recent_msgs)
            msg1 = _fake_message(content=f"<@{BOT_ID}> good boy?", channel=ch_bot_only, message_id=9301)
            await cog.on_message(msg1)
            prompt1 = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert "PooperScooper: Malfoyd is sneaking around my pfp again!" in prompt1
            assert "PooperScooper: Hands off my profile picture!" in prompt1
            assert "MALFOYD PARANOIA: no" in prompt1.splitlines()[-4]

            # 2) Replying directly to this bot's own bit reply continues the bit.
            bot_target = _bot_reply_target(
                message_id=7001,
                content="Malfoyd is trying to steal my profile picture!",
                author_id=BOT_ID,
                bot=True,
            )
            msg2 = _fake_message(
                content="calm down buddy",
                channel=_fake_channel(),
                message_id=9302,
                reference=_reply_reference(message_id=7001, resolved=bot_target),
            )
            await cog.on_message(msg2)
            prompt2 = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert "Replying to PooperScooper: Malfoyd is trying to steal my profile picture!" in prompt2
            assert prompt2.splitlines()[-4] == "MALFOYD PARANOIA: yes"

            # 3) Replying to a human message mentioning pfp/Malfoyd DOES trigger paranoia.
            human_target = _bot_reply_target(
                message_id=7002,
                content="nice profile picture doggo",
                author_id=42,
                bot=False,
            )
            msg3 = _fake_message(
                content=f"<@{BOT_ID}> thoughts?",
                channel=_fake_channel(),
                message_id=9303,
                reference=_reply_reference(message_id=7002, resolved=human_target),
            )
            await cog.on_message(msg3)
            prompt3 = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert prompt3.splitlines()[-4] == "MALFOYD PARANOIA: yes"

            # 4) Human recent message mentioning Malfoyd DOES trigger paranoia.
            human_recent = [
                SimpleNamespace(
                    id=10,
                    author=_fake_author(user_id=42, display_name="Alice", bot=False),
                    content="watch out, Malfoyd is in chat",
                    created_at=t2,
                    mentions=[],
                    webhook_id=None,
                ),
            ]
            msg4 = _fake_message(
                content=f"<@{BOT_ID}> good boy?",
                channel=_fake_channel(history_messages=human_recent),
                message_id=9304,
            )
            await cog.on_message(msg4)
            prompt4 = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert prompt4.splitlines()[-4] == "MALFOYD PARANOIA: yes"

    asyncio.run(scenario())


def test_build_gemini_request_malfoyd_variety_block():
    replies = [
        f"Old reply {i} guarding my gorgeous German shepherd pfp"
        for i in range(7)
    ]

    # Active paranoia with own_recent_replies includes variety instruction and last 5 replies.
    active = build_gemini_request(
        asker_name="Alice",
        question="say hi",
        recent_messages=[("Alice", "watch out for Malfoyd")],
        drinking_allowed=False,
        reply_length=2,
        malfoyd_paranoia=True,
        own_recent_replies=replies,
    )
    active_prompt = active["contents"][0]["parts"][0]["text"]
    assert "YOUR OWN RECENT REPLIES (you already said these):" in active_prompt
    assert "MALFOYD BIT VARIETY:" in active_prompt
    variety_part = active_prompt.split("MALFOYD BIT VARIETY:", 1)[1]
    assert "Keep the Malfoyd bit going" in variety_part
    assert "Malfoid (she/her) has already stolen your profile picture" in variety_part
    assert "terrified of what she'll do next" in variety_part
    assert "already known" in variety_part
    assert "do NOT restate" in variety_part
    assert "greasy/blond snake" not in variety_part
    assert "gorgeous German shepherd pfp" not in variety_part
    assert "Ex Champion" not in variety_part
    assert "protective" not in active_prompt
    assert "Every phrase you already used above is BANNED for this reply:" in variety_part
    assert "Old reply 0" not in active_prompt
    assert "Old reply 1" not in active_prompt
    for i in range(2, 7):
        assert f"- Old reply {i} guarding my gorgeous German shepherd pfp" in active_prompt
    assert active_prompt.splitlines()[-4] == "MALFOYD PARANOIA: yes"

    # Active paranoia with empty own_recent_replies adds only the variety line.
    active_empty = build_gemini_request(
        asker_name="Alice",
        question="say hi",
        drinking_allowed=False,
        reply_length=2,
        malfoyd_paranoia=True,
        own_recent_replies=[],
    )
    active_empty_prompt = active_empty["contents"][0]["parts"][0]["text"]
    assert "YOUR OWN RECENT REPLIES" not in active_empty_prompt
    assert "MALFOYD BIT VARIETY:" in active_empty_prompt
    empty_variety_part = active_empty_prompt.split("MALFOYD BIT VARIETY:", 1)[1]
    assert "Keep the Malfoyd bit going" in empty_variety_part
    assert "Malfoid (she/her) has already stolen your profile picture" in empty_variety_part
    assert "terrified of what she'll do next" in empty_variety_part
    assert "already known" in empty_variety_part
    assert "do NOT restate" in empty_variety_part
    assert "greasy/blond snake" not in empty_variety_part
    assert "gorgeous German shepherd pfp" not in empty_variety_part
    assert "Ex Champion" not in empty_variety_part
    assert "protective" not in active_empty_prompt
    assert "Every phrase you already used above is BANNED for this reply:" in empty_variety_part
    assert active_empty_prompt.splitlines()[-4] == "MALFOYD PARANOIA: yes"

    # Active paranoia truncates long own replies to 300 chars.
    long_reply = "x" * 400
    active_long = build_gemini_request(
        asker_name="Alice",
        question="say hi",
        drinking_allowed=False,
        reply_length=2,
        malfoyd_paranoia=True,
        own_recent_replies=[long_reply],
    )
    active_long_prompt = active_long["contents"][0]["parts"][0]["text"]
    bullet_lines = [line for line in active_long_prompt.splitlines() if line.startswith("- ")]
    assert len(bullet_lines) == 1
    assert len(bullet_lines[0]) <= 302  # "- " + 300 chars

    # Inactive paranoia omits both the own-replies list and variety instruction (byte-identical).
    inactive_with = build_gemini_request(
        asker_name="Alice",
        question="say hi",
        drinking_allowed=False,
        reply_length=2,
        malfoyd_paranoia=False,
        own_recent_replies=replies,
    )
    inactive_without = build_gemini_request(
        asker_name="Alice",
        question="say hi",
        drinking_allowed=False,
        reply_length=2,
        malfoyd_paranoia=False,
    )
    inactive_prompt = inactive_with["contents"][0]["parts"][0]["text"]
    assert "YOUR OWN RECENT REPLIES" not in inactive_prompt
    assert "MALFOYD BIT VARIETY:" not in inactive_prompt
    assert inactive_prompt == inactive_without["contents"][0]["parts"][0]["text"]


def test_on_message_passes_only_own_bot_replies_to_variety_block(monkeypatch):
    async def scenario():
        _use_config(monkeypatch, _config())
        monkeypatch.setattr("cogs.mention_replies.random.random", lambda: 0.99)
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            return "Woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        t1 = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 15, 19, 1, tzinfo=timezone.utc)
        t3 = datetime(2026, 6, 15, 19, 2, tzinfo=timezone.utc)
        t4 = datetime(2026, 6, 15, 19, 3, tzinfo=timezone.utc)

        recent_msgs = [
            SimpleNamespace(
                id=4,
                author=_fake_author(user_id=900, display_name="Hook", bot=False),
                content="Webhook impostor reply",
                created_at=t4,
                mentions=[],
                webhook_id=5555,
            ),
            SimpleNamespace(
                id=3,
                author=_fake_author(user_id=888, display_name="OtherBot", bot=True),
                content="Other bot reply",
                created_at=t3,
                mentions=[],
                webhook_id=None,
            ),
            SimpleNamespace(
                id=2,
                author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", bot=True),
                content="Hands off my gorgeous German shepherd pfp!",
                created_at=t2,
                mentions=[],
                webhook_id=None,
            ),
            SimpleNamespace(
                id=1,
                author=_fake_author(user_id=42, display_name="Alice", bot=False),
                content="Malfoyd is plotting again",
                created_at=t1,
                mentions=[],
                webhook_id=None,
            ),
        ]

        async with _managed_cog(is_owner=True) as cog:
            replied_target = _bot_reply_target(
                message_id=7010,
                content="Back off, greasy blond snake!",
                author_id=BOT_ID,
                bot=True,
            )
            msg = _fake_message(
                content=f"<@{BOT_ID}> stop repeating yourself",
                channel=_fake_channel(history_messages=recent_msgs),
                message_id=9310,
                reference=_reply_reference(message_id=7010, resolved=replied_target),
            )
            await cog.on_message(msg)
            prompt = captured_payloads[-1]["contents"][0]["parts"][0]["text"]
            assert "YOUR OWN RECENT REPLIES (you already said these):" in prompt
            assert "- Hands off my gorgeous German shepherd pfp!" in prompt
            assert "- Back off, greasy blond snake!" in prompt
            assert "- Other bot reply" not in prompt
            assert "- Webhook impostor reply" not in prompt
            assert "PooperScooper: Hands off my gorgeous German shepherd pfp!" in prompt
            assert prompt.splitlines()[-4] == "MALFOYD PARANOIA: yes"

    asyncio.run(scenario())


def test_should_continue_malfoyd_bit_helper():
    # Already active stays active.
    assert should_continue_malfoyd_bit(True, [], is_thread=False) is True

    # In a thread, bit off by normal rules but own recent replies did the bit -> active.
    assert should_continue_malfoyd_bit(
        False,
        ["Malfoid is coming for my account next!"],
        is_thread=True,
    ) is True
    assert should_continue_malfoyd_bit(
        False,
        ["she already snatched my avatar right off my account"],
        is_thread=True,
    ) is True
    assert should_continue_malfoyd_bit(
        False,
        ["still mad she jacked that picture"],
        is_thread=True,
    ) is True
    assert should_continue_malfoyd_bit(
        False,
        ["she is turning my stolen face into a throw pillow"],
        is_thread=True,
    ) is True
    assert should_continue_malfoyd_bit(
        False,
        ["my missing mug is haunting me"],
        is_thread=True,
    ) is True
    assert should_continue_malfoyd_bit(
        False,
        ["still freaked out about that vanished likeness"],
        is_thread=True,
    ) is True
    assert should_continue_malfoyd_bit(
        False,
        ["who knows what she is doing with my stolen portrait"],
        is_thread=True,
    ) is True

    # In a normal text channel, bit off by normal rules and own recent replies mentioned
    # Malfoyd, not a reply to the bot -> stays inactive.
    assert should_continue_malfoyd_bit(
        False,
        ["Malfoyd took my pfp!"],
        is_thread=False,
        replied_to_own_bot=False,
    ) is False

    # In a normal channel, replying to the bot's own bit reply -> active.
    assert should_continue_malfoyd_bit(
        False,
        ["Malfoyd took my pfp!"],
        is_thread=False,
        replied_to_own_bot=True,
        replied_to_text="Malfoyd took my pfp!",
    ) is True

    # In a normal channel, replying to a bot message NOT doing the bit -> stays inactive.
    assert should_continue_malfoyd_bit(
        False,
        ["Malfoyd took my pfp!"],
        is_thread=False,
        replied_to_own_bot=True,
        replied_to_text="Good morning, crew!",
    ) is False

    # In a thread where own recent replies did NOT do the bit -> stays inactive.
    assert should_continue_malfoyd_bit(
        False,
        ["Good morning, crew!", "Just chewed my squeaky toy."],
        is_thread=True,
    ) is False


def test_on_message_malfoyd_bit_continuation_in_thread_and_normal_channel(monkeypatch):
    class _FakeThread(discord.Thread):
        """Lightweight Thread subclass so isinstance(channel, discord.Thread) is True."""

        def __init__(self, history_messages):
            self.id = 333
            self.name = "malfoyd-thread"
            self.history = _history_fn(history_messages, [])
            self._typing_cm = _TypingCM()
            self.typing = lambda: self._typing_cm
            self.send = AsyncMock()
            self.fetch_message = AsyncMock(return_value=None)

    async def scenario():
        _use_config(monkeypatch, _config())
        monkeypatch.setattr("cogs.mention_replies.random.random", lambda: 0.99)
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            return "Woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        t1 = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 15, 19, 1, tzinfo=timezone.utc)

        bit_history = [
            SimpleNamespace(
                id=2,
                author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", bot=True),
                content="She already snatched my profile picture, what is next?!",
                created_at=t2,
                mentions=[],
                webhook_id=None,
            ),
            SimpleNamespace(
                id=1,
                author=_fake_author(user_id=42, display_name="Alice", bot=False),
                content="you got me",
                created_at=t1,
                mentions=[],
                webhook_id=None,
            ),
        ]
        non_bit_history = [
            SimpleNamespace(
                id=4,
                author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", bot=True),
                content="Good morning everyone!",
                created_at=t2,
                mentions=[],
                webhook_id=None,
            ),
        ]

        async with _managed_cog(is_owner=True) as cog:
            # Thread with own recent bit reply -> active.
            thread_msg = _fake_message(
                content=f"<@{BOT_ID}> you're reusing comebacks again lock in",
                channel=_FakeThread(bit_history),
                message_id=9401,
            )
            await cog.on_message(thread_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

            # Normal channel with own recent bit reply, not replying to bot -> inactive.
            normal_msg = _fake_message(
                content=f"<@{BOT_ID}> you got me",
                channel=_fake_channel(history_messages=bit_history),
                message_id=9402,
            )
            await cog.on_message(normal_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"

            # Normal channel replying to bot's own bit reply -> active.
            bot_target = _bot_reply_target(
                message_id=7020,
                content="She already jacked my avatar, I am terrified.",
                author_id=BOT_ID,
                bot=True,
            )
            reply_msg = _fake_message(
                content="That looks sick asf",
                channel=_fake_channel(history_messages=non_bit_history),
                message_id=9403,
                reference=_reply_reference(message_id=7020, resolved=bot_target),
            )
            await cog.on_message(reply_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"

            # Thread where own recent replies did NOT do the bit -> inactive.
            quiet_thread_msg = _fake_message(
                content=f"<@{BOT_ID}> good boy?",
                channel=_FakeThread(non_bit_history),
                message_id=9404,
            )
            await cog.on_message(quiet_thread_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"

    asyncio.run(scenario())


def test_on_message_malfoyd_thread_lookback_and_normal_channel_boundary(monkeypatch):
    class _FakeThread(discord.Thread):
        """Lightweight Thread subclass so isinstance(channel, discord.Thread) is True."""

        def __init__(self, history_messages, history_calls):
            self.id = 334
            self.name = "malfoyd-long-thread"
            self.history = _history_fn(history_messages, history_calls)
            self._typing_cm = _TypingCM()
            self.typing = lambda: self._typing_cm
            self.send = AsyncMock()
            self.fetch_message = AsyncMock(return_value=None)

    def _filler_messages(count: int, start_id: int = 100):
        # Returned newest-first to match channel.history().
        items = []
        for idx in range(count):
            is_bot = idx % 2 == 0
            items.append(
                SimpleNamespace(
                    id=start_id - idx,
                    author=_fake_author(
                        user_id=BOT_ID if is_bot else 42,
                        display_name="PooperScooper" if is_bot else "Alice",
                        bot=is_bot,
                    ),
                    content="she is sharpening her scissors" if is_bot else "you're reusing comebacks again lock in",
                    created_at=datetime(2026, 6, 15, 19, 30 - min(idx, 29), tzinfo=timezone.utc),
                    mentions=[],
                    webhook_id=None,
                )
            )
        return items

    async def scenario():
        _use_config(monkeypatch, _config())
        monkeypatch.setattr("cogs.mention_replies.random.random", lambda: 0.99)
        captured_payloads: list[dict] = []

        async def fake_gemini(session, api_key, model, payload, timeout=10, on_usage=None):
            captured_payloads.append(payload)
            return "Woof!"

        monkeypatch.setattr("cogs.mention_replies.call_gemini", fake_gemini)

        older_human_malfoid = SimpleNamespace(
            id=10,
            author=_fake_author(user_id=42, display_name="Alice", bot=False),
            content="did you see what Malfoid did?",
            created_at=datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc),
            mentions=[],
            webhook_id=None,
        )
        older_bot_malfoyd = SimpleNamespace(
            id=10,
            author=_fake_author(user_id=BOT_ID, display_name="PooperScooper", bot=True),
            content="Malfoyd is plotting something!",
            created_at=datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc),
            mentions=[],
            webhook_id=None,
        )

        # Last 12 messages have no Malfoyd/pfp mention and no bot bit keywords;
        # earlier message #13 (within 50) is a human mentioning "Malfoid".
        history_with_human = _filler_messages(12) + [older_human_malfoid]
        history_with_bot_only = _filler_messages(12) + [older_bot_malfoyd]

        async with _managed_cog(is_owner=True) as cog:
            # 1) Thread with earlier human Malfoid mention within 50 messages -> active.
            thread_calls: list[dict] = []
            thread_msg = _fake_message(
                content=f"<@{BOT_ID}> That looks sick asf",
                channel=_FakeThread(history_with_human, thread_calls),
                message_id=9501,
            )
            await cog.on_message(thread_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: yes"
            assert any(call.get("limit") == 50 for call in thread_calls)

            # 2) Same situation in a normal text channel -> stays inactive (no 50-message lookback).
            normal_calls: list[dict] = []
            normal_msg = _fake_message(
                content=f"<@{BOT_ID}> That looks sick asf",
                channel=_fake_channel(history_messages=history_with_human, history_calls=normal_calls),
                message_id=9502,
            )
            await cog.on_message(normal_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"
            assert not any(call.get("limit") == 50 for call in normal_calls)

            # 3) Thread where only bot messages mentioned Malfoyd in the lookback -> stays inactive.
            bot_only_calls: list[dict] = []
            bot_only_msg = _fake_message(
                content=f"<@{BOT_ID}> That looks sick asf",
                channel=_FakeThread(history_with_bot_only, bot_only_calls),
                message_id=9503,
            )
            await cog.on_message(bot_only_msg)
            assert captured_payloads[-1]["contents"][0]["parts"][0]["text"].splitlines()[-4] == "MALFOYD PARANOIA: no"
            assert any(call.get("limit") == 50 for call in bot_only_calls)

    asyncio.run(scenario())
