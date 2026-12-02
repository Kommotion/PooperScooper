"""Tests for out-of-band error alerts, redaction, rate limits, and bot hooks."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest
from discord import app_commands
from discord.ext import commands
from pydantic import BaseModel, SecretStr

from PooperScooper import PooperScooper, initial_extensions
from cogs.utils import error_alerts
from cogs.utils.config import BotConfig
from cogs.utils.constants import VERSION
from cogs.utils.error_alerts import (
    ASYNC_POST_TIMEOUT_SECONDS,
    DEDUPE_WINDOW_SECONDS,
    HOURLY_CAP,
    HOURLY_WINDOW_SECONDS,
    IGNORED_LOOP_EXCEPTIONS,
    MAX_MESSAGE_CHARS,
    MAX_TRACEBACK_CHARS,
    MAX_TRACEBACK_LINES,
    RECONNECT_LOOP_THRESHOLD,
    RECONNECT_LOOP_WINDOW_SECONDS,
    SYNC_POST_TIMEOUT_SECONDS,
    ErrorAlertReporter,
    ReconnectTracker,
    _auth_headers,
    _post_webhook,
    _post_webhook_sync,
    build_signature,
    install_excepthook,
    install_loop_exception_handler,
    uninstall_excepthook,
    uninstall_loop_exception_handler,
)

ROOT = Path(__file__).resolve().parents[1]

DISCORD_TOKEN = ".".join(["MTIzNDU2Nzg5MDEyMzQ1Njc4", "AbCdEf", "0123456789abcdef0123456789abcdef012"])
ERROR_URL = "https://alerts.internal.example/hooks/pooper-errors"
ERROR_KEY = "err-super-secret-key-98765"
GROK_URL = "https://grok.internal.example/v1/grok-hook"
GROK_KEY = "grok-super-secret-key-54321"
SPOTIFY_SECRET = "spotify-super-secret-value"


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _restore_excepthook_after_test():
    original = sys.excepthook
    try:
        yield
    finally:
        uninstall_excepthook()
        sys.excepthook = original


def _make_config(**overrides) -> BotConfig:
    data = {
        "token": DISCORD_TOKEN,
        "client_id": "123456789012345678",
        "spotify_secret": SPOTIFY_SECRET,
        "grok_webhook_url": GROK_URL,
        "grok_webhook_key": GROK_KEY,
        "error_webhook_url": ERROR_URL,
        "error_webhook_key": ERROR_KEY,
        "error_webhook_key_header": "",
    }
    data.update(overrides)
    return BotConfig.model_validate(data)


def _use_config(monkeypatch, cfg: object) -> None:
    monkeypatch.setattr("cogs.utils.error_alerts.load_config", lambda: cfg)


def _capture_async_posts(monkeypatch, *, error: BaseException | None = None):
    posts: list[tuple[str, dict[str, str], dict]] = []

    async def fake_post(url: str, headers: dict[str, str], payload: dict) -> None:
        posts.append((url, headers, payload))
        if error is not None:
            raise error

    monkeypatch.setattr("cogs.utils.error_alerts._post_webhook", fake_post)
    return posts


def _capture_sync_posts(monkeypatch, *, error: BaseException | None = None):
    posts: list[tuple[str, dict[str, str], dict]] = []

    def fake_post(url: str, headers: dict[str, str], payload: dict) -> None:
        posts.append((url, headers, payload))
        if error is not None:
            raise error

    monkeypatch.setattr("cogs.utils.error_alerts._post_webhook_sync", fake_post)
    return posts


def _fake_bot(*, closed: bool = False, ready: bool = True, latency: float = 0.0427, guilds: int = 3):
    return SimpleNamespace(
        is_closed=lambda: closed,
        is_ready=lambda: ready,
        latency=latency,
        guilds=[object() for _ in range(guilds)],
    )


def _make_raised_error(message: str, exc_cls=RuntimeError) -> BaseException:
    try:
        raise exc_cls(message)
    except BaseException as exc:
        return exc


# ---------------------------------------------------------------------------
# 1. Config & headers
# ---------------------------------------------------------------------------


def test_bot_config_error_webhook_defaults_exclusion_and_example():
    cfg = BotConfig.model_validate({"token": "tok", "client_id": "123"})
    assert cfg.error_webhook_url == ""
    assert cfg.error_webhook_key.get_secret_value() == ""
    assert cfg.error_webhook_key_header == ""

    configured = _make_config(error_webhook_key_header="X-Error-Key")
    creds = configured.to_credentials_dict()
    assert "error_webhook_url" not in creds
    assert "error_webhook_key" not in creds
    assert "error_webhook_key_header" not in creds
    assert ERROR_KEY not in json.dumps(creds)
    assert ERROR_URL not in json.dumps(creds)

    example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert example["error_webhook_url"] == ""
    assert example["error_webhook_key"] == ""
    assert example["error_webhook_key_header"] == ""


def test_auth_headers_match_grok_convention():
    assert _auth_headers("my-key", "") == {"Authorization": "Bearer my-key"}
    assert _auth_headers("my-key", "Authorization") == {"Authorization": "Bearer my-key"}
    assert _auth_headers("my-key", "authorization") == {"Authorization": "Bearer my-key"}
    assert _auth_headers("my-key", "X-Alert-Secret") == {"X-Alert-Secret": "my-key"}


# ---------------------------------------------------------------------------
# 2. No-op when unconfigured
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"error_webhook_url": "", "error_webhook_key": ""},
        {"error_webhook_url": "   ", "error_webhook_key": ERROR_KEY},
        {"error_webhook_url": ERROR_URL, "error_webhook_key": ""},
        {"error_webhook_url": ERROR_URL, "error_webhook_key": "   "},
    ],
)
def test_unconfigured_reporter_is_silent_noop(monkeypatch, overrides):
    async def run():
        _use_config(monkeypatch, _make_config(**overrides))
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())

        dispatched = reporter.report(kind="event_error", exc=_make_raised_error("boom"))
        await reporter.drain()

        assert dispatched is False
        assert posts == []

    asyncio.run(run())


def test_config_load_failure_is_silent_noop(monkeypatch):
    async def run():
        def broken_config():
            raise FileNotFoundError("no config.json")

        monkeypatch.setattr("cogs.utils.error_alerts.load_config", broken_config)
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())

        dispatched = reporter.report(kind="event_error", exc=_make_raised_error("boom"))
        await reporter.drain()

        assert dispatched is False
        assert posts == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Redaction & payload shape
# ---------------------------------------------------------------------------


def test_redaction_strips_all_secrets_urls_nested_secretstr_and_patterns(monkeypatch):
    class NestedExtras(BaseModel):
        civitai_api_key: SecretStr = SecretStr("civitai-future-secret-key-xyz")
        tiny_secret: SecretStr = SecretStr("ab")  # < 4 chars, should not redact every "ab"

    class ExtendedConfig(BotConfig):
        extras: NestedExtras = NestedExtras()

    other_discord_token = ".".join(["OTg3NjU0MzIxMDk4NzY1NDMy", "ZyXwVu", "abcdefghijklmnopqrstuvwxyz0123456789"])
    bearer_secret = "ephemeral-bearer-token-value"
    basic_auth_value = "dXNlcjpzdXBlcnNlY3JldHBhc3M="
    dict_auth_value = "dict-auth-header-secret"

    cfg = ExtendedConfig.model_validate(
        {
            "token": DISCORD_TOKEN,
            "client_id": "123456789012345678",
            "spotify_secret": SPOTIFY_SECRET,
            "grok_webhook_url": GROK_URL,
            "grok_webhook_key": GROK_KEY,
            "error_webhook_url": ERROR_URL,
            "error_webhook_key": ERROR_KEY,
        }
    )

    async def run():
        _use_config(monkeypatch, cfg)
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())

        leaky_message = (
            f"table tok={DISCORD_TOKEN} spot={SPOTIFY_SECRET} "
            f"grok_key={GROK_KEY} err_key={ERROR_KEY} "
            f"civitai=civitai-future-secret-key-xyz "
            f"gurl={GROK_URL} eurl={ERROR_URL} "
            f"gnet=grok.internal.example epath=/hooks/pooper-errors "
            f"other_tok={other_discord_token} "
            f"Bearer {bearer_secret} "
            f"Authorization: Basic {basic_auth_value} "
            f"{{'Authorization': '{dict_auth_value}'}}"
        )
        exc = _make_raised_error(leaky_message)
        bot = _fake_bot(latency=0.0427, guilds=4)

        dispatched = reporter.report(
            kind="command_error",
            exc=exc,
            bot=bot,
            command=f"secret_{ERROR_KEY}",
            cog="General",
        )
        await reporter.drain()

        assert dispatched is True
        assert len(posts) == 1
        url, headers, payload = posts[0]
        assert url == ERROR_URL
        assert headers == {"Authorization": f"Bearer {ERROR_KEY}"}

        # Verify payload structure
        assert payload["kind"] == "command_error"
        assert payload["signature"].startswith("command_error:RuntimeError:test_error_alerts.py:")
        assert payload["version"] == VERSION
        assert isinstance(payload["pid"], int)
        assert payload["connected"] is True
        assert payload["latency_s"] == 0.043
        assert payload["guild_count"] == 4
        assert payload["cog"] == "General"
        assert len(payload["message"]) <= MAX_MESSAGE_CHARS
        assert len(payload["traceback_tail"]) <= MAX_TRACEBACK_CHARS
        assert len(payload["traceback_tail"].splitlines()) <= MAX_TRACEBACK_LINES
        # ISO 8601 UTC timestamp
        assert payload["when"].endswith("+00:00")

        # Short secret "ab" must not mangle normal words like "table"
        assert "table" in payload["message"]

        # None of the secrets, URLs, URL parts, or token-shaped values may appear anywhere
        serialized = json.dumps(payload)
        forbidden = [
            DISCORD_TOKEN,
            SPOTIFY_SECRET,
            GROK_KEY,
            ERROR_KEY,
            "civitai-future-secret-key-xyz",
            GROK_URL,
            ERROR_URL,
            "grok.internal.example",
            "alerts.internal.example",
            "/v1/grok-hook",
            "/hooks/pooper-errors",
            other_discord_token,
            bearer_secret,
            basic_auth_value,
            dict_auth_value,
        ]
        for secret in forbidden:
            assert secret not in serialized, f"Leaked secret in payload: {secret!r}"
        assert "***" in serialized

    asyncio.run(run())


def test_redaction_runs_before_truncation_and_nan_latency_becomes_none(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())

        # Place secret straddling the 500-char boundary
        msg = ("x" * 490) + ERROR_KEY + ("y" * 50)
        bot = _fake_bot(latency=float("nan"), ready=False)
        reporter.report(kind="event_error", message=msg, bot=bot)
        await reporter.drain()

        assert len(posts) == 1
        payload = posts[0][2]
        assert len(payload["message"]) <= MAX_MESSAGE_CHARS
        assert ERROR_KEY[:8] not in payload["message"]
        assert payload["latency_s"] is None
        assert payload["connected"] is False

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Dedupe window (15 min) & hourly cap (8 / 3600s)
# ---------------------------------------------------------------------------


def test_signature_dedupe_within_window_and_refire_after(monkeypatch):
    assert DEDUPE_WINDOW_SECONDS == 15 * 60

    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        clock = _FakeClock(1000.0)
        reporter = ErrorAlertReporter(clock=clock)

        assert reporter.report(kind="cog_load_failed", cog="cogs.alpha", message="boom") is True
        # Duplicate immediately suppressed
        clock.advance(60)
        assert reporter.report(kind="cog_load_failed", cog="cogs.alpha", message="boom") is False
        # Still suppressed 1 second before expiry
        clock.advance(DEDUPE_WINDOW_SECONDS - 61)
        assert reporter.report(kind="cog_load_failed", cog="cogs.alpha", message="boom") is False
        # Re-fires once window elapses
        clock.advance(1)
        assert reporter.report(kind="cog_load_failed", cog="cogs.alpha", message="boom") is True

        await reporter.drain()
        assert len(posts) == 2

    asyncio.run(run())


def test_suppressed_duplicate_does_not_consume_hourly_cap(monkeypatch):
    assert HOURLY_CAP == 8

    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        clock = _FakeClock(2000.0)
        reporter = ErrorAlertReporter(clock=clock)

        # First alert uses slot 1
        assert reporter.report(kind="cog_load_failed", cog="cogs.c0") is True
        # Repeat the same signature 20 times -> all suppressed, must NOT eat cap slots
        for _ in range(20):
            assert reporter.report(kind="cog_load_failed", cog="cogs.c0") is False

        # Remaining 7 distinct signatures must all succeed (total 8)
        for i in range(1, HOURLY_CAP):
            assert reporter.report(kind="cog_load_failed", cog=f"cogs.c{i}") is True

        # 9th distinct signature hits hourly cap
        assert reporter.report(kind="cog_load_failed", cog="cogs.c_over") is False

        # Advance past rolling 3600s window -> cap frees up
        clock.advance(HOURLY_WINDOW_SECONDS)
        assert reporter.report(kind="cog_load_failed", cog="cogs.c_after_hour") is True

        await reporter.drain()
        assert len(posts) == HOURLY_CAP + 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Prefix command errors: expected vs unexpected
# ---------------------------------------------------------------------------


def test_prefix_command_expected_errors_do_not_fire_and_invoke_error_fires(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        bot = PooperScooper(client_id="123456789012345678", error_alerts=reporter)

        super_calls: list[tuple[object, object]] = []

        async def fake_super(self, ctx, error):
            super_calls.append((ctx, error))

        monkeypatch.setattr(commands.AutoShardedBot, "on_command_error", fake_super)

        param = commands.Parameter("arg", commands.Parameter.POSITIONAL_OR_KEYWORD)
        cooldown = commands.Cooldown(1, 30.0)
        forbidden_resp = SimpleNamespace(status=403, reason="Forbidden")
        not_found_resp = SimpleNamespace(status=404, reason="Not Found")

        ctx = SimpleNamespace(
            command=SimpleNamespace(qualified_name="stats card", name="card"),
            cog=SimpleNamespace(qualified_name="WeeklyStats"),
        )

        expected_errors = [
            commands.CheckFailure("denied"),
            commands.NotOwner("owner only"),
            commands.MissingRequiredArgument(param),
            commands.BadArgument("bad int"),
            commands.CommandNotFound("no such command"),
            commands.CommandOnCooldown(cooldown, 12.0, commands.BucketType.user),
            commands.MaxConcurrencyReached(1, commands.BucketType.default),
            commands.DisabledCommand("disabled"),
            commands.CommandInvokeError(discord.Forbidden(forbidden_resp, "missing perms")),
            commands.CommandInvokeError(discord.NotFound(not_found_resp, "unknown msg")),
        ]

        for err in expected_errors:
            await bot.on_command_error(ctx, err)

        await reporter.drain()
        assert posts == []
        assert len(super_calls) == len(expected_errors)

        # Unexpected CommandInvokeError must unwrap .original and fire
        orig = _make_raised_error("db blew up", ValueError)
        invoke_err = commands.CommandInvokeError(orig)
        await bot.on_command_error(ctx, invoke_err)
        await reporter.drain()

        assert len(posts) == 1
        payload = posts[0][2]
        assert payload["kind"] == "command_error"
        assert payload["command"] == "stats card"
        assert payload["cog"] == "WeeklyStats"
        assert payload["signature"].startswith("command_error:ValueError:test_error_alerts.py:")
        assert "ValueError: db blew up" in payload["message"]
        assert len(super_calls) == len(expected_errors) + 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. App command errors: expected vs unexpected
# ---------------------------------------------------------------------------


def test_app_command_expected_vs_unexpected_and_calls_original_handler(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        monkeypatch.setattr(
            "PooperScooper.load_config",
            lambda *a, **kw: SimpleNamespace(halloween_enabled=False),
        )
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        bot = PooperScooper(client_id="123456789012345678", error_alerts=reporter)
        bot.application_info = AsyncMock(
            return_value=SimpleNamespace(team=None, owner=SimpleNamespace(id=42))
        )
        bot.load_extension = AsyncMock()

        orig_calls: list[tuple[object, object]] = []

        async def orig_tree_on_error(interaction, error):
            orig_calls.append((interaction, error))

        bot.tree.on_error = orig_tree_on_error
        await bot.setup_hook()
        # Calling setup_hook again must remain idempotent (no double wrapping)
        await bot.setup_hook()

        cmd = SimpleNamespace(qualified_name="imagegen generate", name="generate")
        interaction = SimpleNamespace(command=cmd)
        cooldown = app_commands.Cooldown(1, 10.0)
        forbidden_resp = SimpleNamespace(status=403, reason="Forbidden")

        transformer_stub = SimpleNamespace(
            _error_display_name="integer",
            name="integer",
            qualified_name="integer",
        )
        expected_errors = [
            app_commands.CheckFailure("denied"),
            app_commands.CommandOnCooldown(cooldown, 5.0),
            app_commands.TransformerError("bad", discord.AppCommandOptionType.integer, transformer_stub),
            app_commands.CommandNotFound("nope", []),
            app_commands.CommandInvokeError(cmd, discord.Forbidden(forbidden_resp, "no access")),
        ]
        for err in expected_errors:
            await bot.tree.on_error(interaction, err)

        await reporter.drain()
        assert posts == []
        assert len(orig_calls) == len(expected_errors)

        # Unexpected CommandInvokeError fires and still delegates to original handler
        orig_exc = _make_raised_error("render crash", RuntimeError)
        invoke_err = app_commands.CommandInvokeError(cmd, orig_exc)
        await bot.tree.on_error(interaction, invoke_err)
        await reporter.drain()

        assert len(posts) == 1
        payload = posts[0][2]
        assert payload["kind"] == "app_command_error"
        assert payload["command"] == "imagegen generate"
        assert payload["signature"].startswith("app_command_error:RuntimeError:test_error_alerts.py:")
        assert "render crash" in payload["message"]
        assert len(orig_calls) == len(expected_errors) + 1

        uninstall_loop_exception_handler(asyncio.get_running_loop())

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. Cog load failure in setup_hook
# ---------------------------------------------------------------------------


def test_setup_hook_cog_load_failure_reports_and_loads_remaining_cogs(monkeypatch, caplog):
    async def run():
        _use_config(monkeypatch, _make_config())
        monkeypatch.setattr(
            "PooperScooper.load_config",
            lambda *a, **kw: SimpleNamespace(halloween_enabled=True),
        )
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        bot = PooperScooper(client_id="123456789012345678", error_alerts=reporter)
        bot.application_info = AsyncMock(
            return_value=SimpleNamespace(team=None, owner=SimpleNamespace(id=42))
        )

        attempted: list[str] = []

        async def fake_load_extension(name: str) -> None:
            attempted.append(name)
            if name == "cogs.bingo":
                raise RuntimeError(f"broken cog {ERROR_KEY}")

        bot.load_extension = fake_load_extension

        with caplog.at_level(logging.ERROR, logger="PooperScooper"):
            await bot.setup_hook()
        await reporter.drain()

        assert attempted == initial_extensions
        assert any("Failed to load extension cogs.bingo" in rec.message for rec in caplog.records)
        assert len(posts) == 1
        payload = posts[0][2]
        assert payload["kind"] == "cog_load_failed"
        assert payload["cog"] == "cogs.bingo"
        assert payload["signature"] == "cog_load_failed:cogs.bingo"
        assert ERROR_KEY not in json.dumps(payload)

        uninstall_loop_exception_handler(asyncio.get_running_loop())

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. Uncaught event_error & loop exception handler
# ---------------------------------------------------------------------------


def test_on_error_reports_event_error_and_calls_super(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        bot = PooperScooper(client_id="123456789012345678", error_alerts=reporter)

        super_events: list[str] = []

        async def fake_super_on_error(self, event_method, *args, **kwargs):
            super_events.append(event_method)

        monkeypatch.setattr(commands.AutoShardedBot, "on_error", fake_super_on_error)

        try:
            raise KeyError("missing-field")
        except KeyError:
            await bot.on_error("on_message")

        await reporter.drain()
        assert super_events == ["on_message"]
        assert len(posts) == 1
        payload = posts[0][2]
        assert payload["kind"] == "event_error"
        assert payload["event"] == "on_message"
        assert payload["signature"].startswith("event_error:KeyError:test_error_alerts.py:")

    asyncio.run(run())


def test_loop_exception_handler_chains_idempotently_and_restores(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        loop = asyncio.get_running_loop()

        prior_calls: list[dict] = []

        def prior_handler(lp, context):
            prior_calls.append(context)

        loop.set_exception_handler(prior_handler)
        try:
            install_loop_exception_handler(loop, reporter, bot=_fake_bot())
            install_loop_exception_handler(loop, reporter, bot=_fake_bot())

            exc = _make_raised_error("background task died")
            ctx = {"message": "Task exception was never retrieved", "exception": exc}
            loop.call_exception_handler(ctx)
            await reporter.drain()

            assert len(prior_calls) == 1
            assert len(posts) == 1
            assert posts[0][2]["kind"] == "asyncio_exception"
        finally:
            uninstall_loop_exception_handler(loop)
            assert loop.get_exception_handler() is prior_handler
            loop.set_exception_handler(None)

    asyncio.run(run())


def test_loop_exception_handler_skips_message_only_and_calls_default_handler(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        loop = asyncio.get_running_loop()

        default_calls: list[dict] = []
        monkeypatch.setattr(loop, "default_exception_handler", lambda ctx: default_calls.append(ctx))
        loop.set_exception_handler(None)
        try:
            install_loop_exception_handler(loop, reporter, bot=_fake_bot())

            contexts = [
                {"message": "Unclosed client session"},
                {"message": "Unclosed connector"},
                {"message": "Message with explicit None exception", "exception": None},
            ]
            for ctx in contexts:
                loop.call_exception_handler(ctx)

            await reporter.drain()
            assert posts == []
            assert default_calls == contexts
        finally:
            uninstall_loop_exception_handler(loop)
            loop.set_exception_handler(None)

    asyncio.run(run())


def test_loop_exception_handler_skips_routine_network_noise_and_calls_default_handler(monkeypatch):
    for expected_cls in (
        asyncio.CancelledError,
        ConnectionError,
        asyncio.TimeoutError,
        TimeoutError,
        aiohttp.ClientConnectionError,
        aiohttp.ServerDisconnectedError,
        discord.ConnectionClosed,
        discord.GatewayNotFound,
    ):
        assert expected_cls in IGNORED_LOOP_EXCEPTIONS

    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        loop = asyncio.get_running_loop()

        default_calls: list[dict] = []
        monkeypatch.setattr(loop, "default_exception_handler", lambda ctx: default_calls.append(ctx))
        loop.set_exception_handler(None)
        try:
            install_loop_exception_handler(loop, reporter, bot=_fake_bot())

            noisy_exceptions = [
                ConnectionResetError("connection reset by peer"),
                asyncio.CancelledError(),
                OSError(54, "Connection reset by peer"),
                OSError(10054, "An existing connection was forcibly closed"),
                asyncio.TimeoutError("socket timed out"),
                TimeoutError("timed out"),
                aiohttp.ClientConnectionError("client connection dropped"),
                aiohttp.ServerDisconnectedError("server disconnected"),
                discord.ConnectionClosed(SimpleNamespace(close_code=1006), shard_id=0),
                discord.GatewayNotFound(),
            ]
            contexts = [
                {"message": f"noisy {type(exc).__name__}", "exception": exc}
                for exc in noisy_exceptions
            ]
            for ctx in contexts:
                loop.call_exception_handler(ctx)

            await reporter.drain()
            assert posts == []
            assert default_calls == contexts
        finally:
            uninstall_loop_exception_handler(loop)
            loop.set_exception_handler(None)

    asyncio.run(run())


def test_loop_exception_handler_reports_runtime_error_and_calls_default_handler(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        reporter = ErrorAlertReporter(clock=_FakeClock())
        loop = asyncio.get_running_loop()

        default_calls: list[dict] = []
        monkeypatch.setattr(loop, "default_exception_handler", lambda ctx: default_calls.append(ctx))
        loop.set_exception_handler(None)
        try:
            install_loop_exception_handler(loop, reporter, bot=_fake_bot())

            exc = _make_raised_error("unexpected task crash", RuntimeError)
            ctx = {"message": "Task exception was never retrieved", "exception": exc}
            loop.call_exception_handler(ctx)
            await reporter.drain()

            assert len(posts) == 1
            assert posts[0][2]["kind"] == "asyncio_exception"
            assert "unexpected task crash" in posts[0][2]["message"]
            assert default_calls == [ctx]
        finally:
            uninstall_loop_exception_handler(loop)
            loop.set_exception_handler(None)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 9. Reconnect loop tracker & bot wiring
# ---------------------------------------------------------------------------


def test_reconnect_tracker_thresholds_and_window():
    assert RECONNECT_LOOP_THRESHOLD == 3
    assert RECONNECT_LOOP_WINDOW_SECONDS == 600

    # 2 disconnects -> no trip
    clock = _FakeClock(100.0)
    tracker = ReconnectTracker(clock=clock)
    assert tracker.record_disconnect() == (False, 1)
    clock.advance(60)
    assert tracker.record_disconnect() == (False, 2)

    # 3rd within 10 min -> trips
    clock.advance(60)
    assert tracker.record_disconnect() == (True, 3)

    # 3 spread over > 10 min -> never trips
    clock2 = _FakeClock(100.0)
    tracker2 = ReconnectTracker(clock=clock2)
    assert tracker2.record_disconnect() == (False, 1)
    clock2.advance(301)
    assert tracker2.record_disconnect() == (False, 2)
    clock2.advance(301)
    assert tracker2.record_disconnect() == (False, 2)


def test_reconnect_loop_bot_listener_counts_one_family_and_ignores_resumes(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        clock = _FakeClock(500.0)
        reporter = ErrorAlertReporter(clock=clock)
        bot = PooperScooper(client_id="123456789012345678", error_alerts=reporter)
        bot.loop = asyncio.get_running_loop()
        bot._connection.user = SimpleNamespace(name="TestBot", id=12345)
        bot.change_presence = AsyncMock()

        async def flush_events() -> None:
            current = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not current]
            if pending:
                await asyncio.gather(*pending)

        # on_shard_disconnect alone (no on_disconnect) must NOT be counted
        for _ in range(RECONNECT_LOOP_THRESHOLD + 1):
            bot.dispatch("shard_disconnect", 0)
        await flush_events()
        await reporter.drain()
        assert reporter.reconnect_tracker.count() == 0
        assert posts == []

        # on_resumed and on_ready must NOT fire or count as disconnects
        for _ in range(RECONNECT_LOOP_THRESHOLD + 1):
            bot.dispatch("resumed")
            bot.dispatch("ready")
        await flush_events()
        await reporter.drain()
        assert reporter.reconnect_tracker.count() == 0
        assert posts == []

        async def simulate_shard_disconnect_and_resume():
            # AutoShardedBot dispatches both disconnect and shard_disconnect for the same event.
            bot.dispatch("disconnect")
            bot.dispatch("shard_disconnect", 0)
            bot.dispatch("resumed")
            bot.dispatch("ready")
            await flush_events()

        # 2 disconnects + resumes -> must NOT fire (proves no double-counting)
        await simulate_shard_disconnect_and_resume()
        clock.advance(60)
        await simulate_shard_disconnect_and_resume()
        await reporter.drain()
        assert reporter.reconnect_tracker.count() == 2
        assert posts == []

        # 3rd disconnect within 10 min -> fires reconnect_loop
        clock.advance(60)
        await simulate_shard_disconnect_and_resume()
        await reporter.drain()
        assert len(posts) == 1
        assert posts[0][2]["kind"] == "reconnect_loop"
        assert posts[0][2]["signature"] == "reconnect_loop"

        # 4th disconnect right after -> suppressed by 15-min dedupe window
        clock.advance(10)
        await simulate_shard_disconnect_and_resume()
        await reporter.drain()
        assert len(posts) == 1

    asyncio.run(run())


def test_reconnect_loop_spread_over_ten_minutes_does_not_fire(monkeypatch):
    async def run():
        _use_config(monkeypatch, _make_config())
        posts = _capture_async_posts(monkeypatch)
        clock = _FakeClock(500.0)
        reporter = ErrorAlertReporter(clock=clock)

        assert reporter.record_disconnect(bot=_fake_bot()) is False
        clock.advance(301)
        assert reporter.record_disconnect(bot=_fake_bot()) is False
        clock.advance(301)
        assert reporter.record_disconnect(bot=_fake_bot()) is False
        await reporter.drain()
        assert posts == []

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 10. Never raises & timeout / failure logging redaction
# ---------------------------------------------------------------------------


def test_post_failure_logs_redacted_warning_and_never_raises(monkeypatch, caplog):
    async def run():
        _use_config(monkeypatch, _make_config())
        _capture_async_posts(
            monkeypatch,
            error=RuntimeError(f"failed connecting to {ERROR_URL} with {ERROR_KEY}"),
        )
        reporter = ErrorAlertReporter(clock=_FakeClock())

        with caplog.at_level(logging.WARNING, logger="cogs.utils.error_alerts"):
            assert reporter.report(kind="event_error", exc=_make_raised_error("boom")) is True
            await reporter.drain()

        warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert ERROR_URL not in warnings[0]
        assert ERROR_KEY not in warnings[0]
        assert "alerts.internal.example" not in warnings[0]
        assert "***" in warnings[0]

    asyncio.run(run())


def test_aiohttp_timeout_and_http_error_never_raise(monkeypatch, caplog):
    seen_timeouts: list[float | None] = []

    class TimeoutSession:
        def __init__(self, *args, timeout=None, **kwargs):
            seen_timeouts.append(getattr(timeout, "total", None))

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def post(self, url, **kwargs):
            raise asyncio.TimeoutError(f"timed out posting to {url}")

    async def run():
        _use_config(monkeypatch, _make_config())
        monkeypatch.setattr("cogs.utils.error_alerts._post_webhook", _post_webhook)
        monkeypatch.setattr("cogs.utils.error_alerts.aiohttp.ClientSession", TimeoutSession)
        reporter = ErrorAlertReporter(clock=_FakeClock())

        with caplog.at_level(logging.WARNING, logger="cogs.utils.error_alerts"):
            reporter.report(kind="event_error", exc=_make_raised_error("boom"))
            await reporter.drain()

        assert seen_timeouts == [ASYNC_POST_TIMEOUT_SECONDS]
        warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert ERROR_URL not in warnings[0]
        assert "alerts.internal.example" not in warnings[0]

    asyncio.run(run())


def test_sync_post_helper_uses_urllib_with_5s_timeout(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 204

        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = dict(request.header_items())
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("cogs.utils.error_alerts.urllib.request.urlopen", fake_urlopen)
    _post_webhook_sync(ERROR_URL, {"Authorization": f"Bearer {ERROR_KEY}"}, {"kind": "unhandled_exception"})

    assert captured["url"] == ERROR_URL
    assert captured["method"] == "POST"
    assert captured["timeout"] == SYNC_POST_TIMEOUT_SECONDS
    assert captured["body"] == {"kind": "unhandled_exception"}
    assert captured["headers"]["Authorization"] == f"Bearer {ERROR_KEY}"
    assert captured["headers"]["Content-type"] == "application/json"


# ---------------------------------------------------------------------------
# 11. sys.excepthook chaining, idempotency, sync fallback, restore
# ---------------------------------------------------------------------------


def test_excepthook_chains_idempotently_uses_sync_sender_and_restores(monkeypatch):
    _use_config(monkeypatch, _make_config())
    sync_posts = _capture_sync_posts(monkeypatch)
    reporter = ErrorAlertReporter(clock=_FakeClock())

    prev_calls: list[tuple] = []

    def prev_hook(exc_type, exc_value, exc_tb):
        prev_calls.append((exc_type, exc_value, exc_tb))

    sys.excepthook = prev_hook
    install_excepthook(reporter, bot=_fake_bot())
    # Second install must be idempotent
    install_excepthook(reporter, bot=_fake_bot())

    exc = _make_raised_error(f"crash with {DISCORD_TOKEN}")
    sys.excepthook(type(exc), exc, exc.__traceback__)

    assert len(prev_calls) == 1
    assert prev_calls[0][1] is exc
    assert len(sync_posts) == 1
    payload = sync_posts[0][2]
    assert payload["kind"] == "unhandled_exception"
    assert DISCORD_TOKEN not in json.dumps(payload)

    # KeyboardInterrupt must chain but NOT alert
    ki = KeyboardInterrupt()
    sys.excepthook(KeyboardInterrupt, ki, None)
    assert len(prev_calls) == 2
    assert len(sync_posts) == 1

    # Uninstall restores prev_hook cleanly
    uninstall_excepthook()
    assert sys.excepthook is prev_hook


def test_excepthook_sync_post_failure_never_raises_and_still_chains(monkeypatch, caplog):
    _use_config(monkeypatch, _make_config())
    _capture_sync_posts(monkeypatch, error=OSError(f"network down for {ERROR_URL} {ERROR_KEY}"))
    reporter = ErrorAlertReporter(clock=_FakeClock())

    prev_calls: list[BaseException] = []
    sys.excepthook = lambda t, v, tb: prev_calls.append(v)
    install_excepthook(reporter)

    exc = _make_raised_error("fatal")
    with caplog.at_level(logging.WARNING, logger="cogs.utils.error_alerts"):
        sys.excepthook(type(exc), exc, exc.__traceback__)

    assert prev_calls == [exc]
    warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert ERROR_URL not in warnings[0]
    assert ERROR_KEY not in warnings[0]


def test_autouse_fixture_blocks_real_network_without_explicit_post_patching(monkeypatch):
    # By default, conftest stubs load_config as unconfigured so real config.json is never read.
    default_reporter = ErrorAlertReporter(clock=_FakeClock())
    assert default_reporter._resolve_webhook() is None

    # Even with a configured-looking config and NO explicit patching of _post_webhook /
    # _post_webhook_sync, the conftest autouse fakes intercept both async and sync sends.
    _use_config(monkeypatch, _make_config())
    assert error_alerts._post_webhook is not _post_webhook
    assert error_alerts._post_webhook_sync is not _post_webhook_sync

    def _forbid_network(*args, **kwargs):
        raise AssertionError("Real network transport must not be called")

    monkeypatch.setattr("cogs.utils.error_alerts.aiohttp.ClientSession", _forbid_network)
    monkeypatch.setattr("cogs.utils.error_alerts.urllib.request.urlopen", _forbid_network)

    reporter = ErrorAlertReporter(clock=_FakeClock())

    async def run_async():
        assert reporter.report(kind="event_error", exc=_make_raised_error("async boom")) is True
        await reporter.drain()

    asyncio.run(run_async())

    assert reporter.report(
        kind="unhandled_exception",
        exc=_make_raised_error("sync boom"),
        allow_sync=True,
    ) is True

    async_calls = getattr(error_alerts._post_webhook, "calls", None)
    sync_calls = getattr(error_alerts._post_webhook_sync, "calls", None)
    assert isinstance(async_calls, list) and len(async_calls) == 1
    assert async_calls[0][0] == ERROR_URL
    assert async_calls[0][2]["kind"] == "event_error"
    assert isinstance(sync_calls, list) and len(sync_calls) == 1
    assert sync_calls[0][0] == ERROR_URL
    assert sync_calls[0][2]["kind"] == "unhandled_exception"

