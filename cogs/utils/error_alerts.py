"""Out-of-band webhook error alerts with redaction, dedupe, and rate limiting.

Configured via ``error_webhook_url``, ``error_webhook_key``, and optional
``error_webhook_key_header`` in ``config.json``. When unconfigured or when
config loading fails, all report calls are silent no-ops.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, Callable
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from pydantic import BaseModel, SecretStr

from cogs.utils.config import load_config
from cogs.utils.constants import VERSION

log = logging.getLogger(__name__)

DEFAULT_KEY_HEADER = "Authorization"
DEDUPE_WINDOW_SECONDS = 15 * 60
HOURLY_CAP = 8
HOURLY_WINDOW_SECONDS = 3600
RECONNECT_LOOP_THRESHOLD = 3
RECONNECT_LOOP_WINDOW_SECONDS = 600

ASYNC_POST_TIMEOUT_SECONDS = 8
SYNC_POST_TIMEOUT_SECONDS = 5
MAX_MESSAGE_CHARS = 500
MAX_TRACEBACK_LINES = 25
MAX_TRACEBACK_CHARS = 4000
MIN_SECRET_LENGTH = 4

_DISCORD_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s'\"`,;}\]\r\n]+")
_AUTH_DICT_RE = re.compile(r"(?i)(['\"]authorization['\"]\s*:\s*)(['\"])[^'\"]*\2")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*)(?:(?:'[^']*'|\"[^\"]*\")|(?:(?:bearer|basic|digest|token|bot|apikey|hmac)\s+)?[^\s'\"`,;}\]\r\n]+)"
)

_IGNORED_COMMAND_ERRORS = (
    commands.CheckFailure,
    commands.UserInputError,
    commands.CommandNotFound,
    commands.CommandOnCooldown,
    commands.MaxConcurrencyReached,
    commands.DisabledCommand,
)

_IGNORED_APP_COMMAND_ERRORS = (
    app_commands.CheckFailure,
    app_commands.CommandOnCooldown,
    app_commands.TransformerError,
    app_commands.CommandNotFound,
)

IGNORED_LOOP_EXCEPTIONS: tuple[type[BaseException], ...] = (
    asyncio.CancelledError,
    ConnectionError,
    asyncio.TimeoutError,
    TimeoutError,
    aiohttp.ClientConnectionError,
    aiohttp.ServerDisconnectedError,
    discord.ConnectionClosed,
    discord.GatewayNotFound,
)

IGNORED_LOOP_OSERROR_ERRNOS: frozenset[int] = frozenset({54, 10054})


def _should_ignore_loop_exception(exc: BaseException) -> bool:
    if isinstance(exc, IGNORED_LOOP_EXCEPTIONS):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "errno", None) in IGNORED_LOOP_OSERROR_ERRNOS:
            return True
        if getattr(exc, "winerror", None) in IGNORED_LOOP_OSERROR_ERRNOS:
            return True
    return False

ExcInfo = tuple[type[BaseException] | None, BaseException | None, TracebackType | None]


def _auth_headers(key: str, header_name: str) -> dict[str, str]:
    name = (header_name or "").strip()
    if not name or name.lower() == DEFAULT_KEY_HEADER.lower():
        return {DEFAULT_KEY_HEADER: f"Bearer {key}"}
    return {name: key}


def _add_secret_candidate(out: set[str], value: str) -> None:
    if len(value) >= MIN_SECRET_LENGTH:
        out.add(value)
    stripped = value.strip()
    if len(stripped) >= MIN_SECRET_LENGTH:
        out.add(stripped)


def _add_url_candidates(out: set[str], url: str) -> None:
    if not url:
        return
    _add_secret_candidate(out, url)
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return
    if parsed.netloc:
        _add_secret_candidate(out, parsed.netloc)
    if parsed.path and parsed.path not in {"", "/"}:
        _add_secret_candidate(out, parsed.path)


def _walk_secret_strings(obj: Any, out: set[str], seen: set[int]) -> None:
    if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
        return
    obj_id = id(obj)
    if obj_id in seen:
        return
    seen.add(obj_id)

    if isinstance(obj, SecretStr):
        _add_secret_candidate(out, obj.get_secret_value())
        return

    if isinstance(obj, BaseModel):
        for field_name in type(obj).model_fields:
            _walk_secret_strings(getattr(obj, field_name, None), out, seen)
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            for value in extra.values():
                _walk_secret_strings(value, out, seen)
        return

    if isinstance(obj, dict):
        for value in obj.values():
            _walk_secret_strings(value, out, seen)
        return

    if isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            _walk_secret_strings(item, out, seen)
        return

    # Fallback for SimpleNamespace or custom config-like objects used in tests.
    raw_dict = getattr(obj, "__dict__", None)
    if isinstance(raw_dict, dict):
        for value in raw_dict.values():
            _walk_secret_strings(value, out, seen)


def collect_redaction_literals(config: object | None, *, extra_urls: tuple[str, ...] = (), extra_secrets: tuple[str, ...] = ()) -> list[str]:
    """Collect all SecretStr values (recursively) and webhook URL parts from config."""
    found: set[str] = set()
    if config is not None:
        _walk_secret_strings(config, found, set())
        # Explicitly cover token even if a test double uses a plain str.
        token = getattr(config, "token", None)
        if isinstance(token, SecretStr):
            _add_secret_candidate(found, token.get_secret_value())
        elif isinstance(token, str):
            _add_secret_candidate(found, token)
        for attr in ("grok_webhook_url", "error_webhook_url"):
            val = getattr(config, attr, None)
            if isinstance(val, str) and val.strip():
                _add_url_candidates(found, val)
    for url in extra_urls:
        if url:
            _add_url_candidates(found, url)
    for secret in extra_secrets:
        if secret:
            _add_secret_candidate(found, secret)
    # Longest first so full URLs/tokens are replaced before shorter substrings.
    return sorted(found, key=len, reverse=True)


def redact_text(text: str, literals: list[str]) -> str:
    """Redact config secrets, webhook URLs, Discord tokens, Bearer and Authorization headers."""
    if not text:
        return ""
    result = text
    for literal in literals:
        if literal and literal in result:
            result = result.replace(literal, "***")
    result = _DISCORD_TOKEN_RE.sub("***", result)
    result = _BEARER_RE.sub("***", result)
    result = _AUTH_DICT_RE.sub(r"\1\2***\2", result)
    result = _AUTH_HEADER_RE.sub(r"\1***", result)
    return result


def redact_payload(value: Any, literals: list[str]) -> Any:
    """Recursively redact every string in a JSON-serializable structure."""
    if isinstance(value, str):
        return redact_text(value, literals)
    if isinstance(value, dict):
        return {k: redact_payload(v, literals) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_payload(item, literals) for item in value]
    if isinstance(value, tuple):
        return [redact_payload(item, literals) for item in value]
    return value


def _safe_error_text(exc: BaseException, literals: list[str]) -> str:
    text = str(exc).strip() or type(exc).__name__
    text = redact_text(text, literals)
    if len(text) > 500:
        text = text[:497] + "..."
    return text


def _truncate_message(text: str) -> str:
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - 3] + "..."


def _format_traceback_tail(
    exc_type: type[BaseException] | None,
    exc: BaseException | None,
    tb: TracebackType | None,
    literals: list[str],
) -> str:
    if exc is None and tb is None:
        return ""
    try:
        if exc is not None:
            raw = "".join(traceback.format_exception(exc_type or type(exc), exc, tb or exc.__traceback__))
        else:
            raw = "".join(traceback.format_tb(tb))
    except Exception:
        return ""
    redacted = redact_text(raw, literals)
    lines = redacted.splitlines()
    if len(lines) > MAX_TRACEBACK_LINES:
        lines = lines[-MAX_TRACEBACK_LINES:]
    tail = "\n".join(lines)
    if len(tail) > MAX_TRACEBACK_CHARS:
        tail = "..." + tail[-(MAX_TRACEBACK_CHARS - 3) :]
    return tail


def build_signature(
    *,
    kind: str,
    exc_type: type[BaseException] | None = None,
    exc: BaseException | None = None,
    tb: TracebackType | None = None,
    cog: str | None = None,
) -> str:
    """Compute the dedupe signature for an error alert."""
    if kind == "cog_load_failed" and cog:
        return f"{kind}:{cog}"
    if kind == "reconnect_loop":
        return kind

    resolved_type = exc_type or (type(exc) if exc is not None else None)
    resolved_tb = tb or (exc.__traceback__ if exc is not None else None)
    if resolved_type is not None:
        type_name = getattr(resolved_type, "__qualname__", resolved_type.__name__)
        frame_part = ""
        if resolved_tb is not None:
            try:
                frames = traceback.extract_tb(resolved_tb)
                if frames:
                    last = frames[-1]
                    basename = os.path.basename(last.filename)
                    frame_part = f":{basename}:{last.lineno}:{last.name}"
            except Exception:
                frame_part = ""
        return f"{kind}:{type_name}{frame_part}"
    return kind


def _is_bot_connected(bot: object | None) -> bool:
    if bot is None:
        return False
    try:
        is_closed = getattr(bot, "is_closed", None)
        if callable(is_closed) and is_closed():
            return False
        is_ready = getattr(bot, "is_ready", None)
        if callable(is_ready) and not is_ready():
            return False
        shards = getattr(bot, "shards", None)
        if isinstance(shards, dict) and shards:
            return any(
                not shard.is_closed()
                for shard in shards.values()
                if callable(getattr(shard, "is_closed", None))
            )
        ws = getattr(bot, "ws", None)
        if ws is not None:
            open_attr = getattr(ws, "open", None)
            if isinstance(open_attr, bool):
                return open_attr
            closed_attr = getattr(ws, "closed", None)
            if isinstance(closed_attr, bool):
                return not closed_attr
            return True
        return callable(is_ready)
    except Exception:
        return False


def _bot_latency_s(bot: object | None) -> float | None:
    if bot is None:
        return None
    try:
        latency = getattr(bot, "latency", None)
        if isinstance(latency, (int, float)) and not isinstance(latency, bool):
            val = float(latency)
            if math.isfinite(val):
                return round(val, 3)
    except Exception:
        pass
    return None


def _bot_guild_count(bot: object | None) -> int | None:
    if bot is None:
        return None
    try:
        guilds = getattr(bot, "guilds", None)
        if guilds is not None:
            return len(guilds)
    except Exception:
        pass
    return None


def classify_command_error(error: BaseException) -> BaseException | None:
    """Return the exception to alert on for a prefix command error, or None to skip."""
    if isinstance(error, _IGNORED_COMMAND_ERRORS):
        return None
    if isinstance(error, (commands.CommandInvokeError, commands.HybridCommandError, commands.ConversionError)):
        inner: BaseException = getattr(error, "original", error)
    else:
        inner = error
    if isinstance(inner, _IGNORED_COMMAND_ERRORS):
        return None
    if isinstance(inner, (discord.Forbidden, discord.NotFound)):
        return None
    return inner


def classify_app_command_error(error: BaseException) -> BaseException | None:
    """Return the exception to alert on for an app command error, or None to skip."""
    if isinstance(error, _IGNORED_APP_COMMAND_ERRORS):
        return None
    if isinstance(error, app_commands.CommandInvokeError):
        inner: BaseException = error.original
    else:
        inner = error
    if isinstance(inner, _IGNORED_APP_COMMAND_ERRORS):
        return None
    if isinstance(inner, (discord.Forbidden, discord.NotFound)):
        return None
    return inner


class ReconnectTracker:
    """Pure sliding-window tracker for gateway disconnect bursts.

    Resumes/ready events intentionally do not reset the window so a
    disconnect-resume-disconnect loop still trips the threshold.
    """

    def __init__(
        self,
        *,
        threshold: int = RECONNECT_LOOP_THRESHOLD,
        window_seconds: float = RECONNECT_LOOP_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = threshold
        self._window = window_seconds
        self._clock = clock
        self._disconnects: deque[float] = deque()
        self._lock = threading.Lock()

    def record_disconnect(self) -> tuple[bool, int]:
        """Record one disconnect and return ``(tripped, count_in_window)``."""
        now = self._clock()
        cutoff = now - self._window
        with self._lock:
            while self._disconnects and self._disconnects[0] < cutoff:
                self._disconnects.popleft()
            self._disconnects.append(now)
            count = len(self._disconnects)
            return count >= self._threshold, count

    def count(self) -> int:
        now = self._clock()
        cutoff = now - self._window
        with self._lock:
            while self._disconnects and self._disconnects[0] < cutoff:
                self._disconnects.popleft()
            return len(self._disconnects)

    def reset(self) -> None:
        with self._lock:
            self._disconnects.clear()


async def _post_webhook(url: str, headers: dict[str, str], payload: dict[str, Any]) -> None:
    timeout = aiohttp.ClientTimeout(total=ASYNC_POST_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as response:
            if 200 <= response.status < 300:
                await response.read()
                return
            body = " ".join((await response.text()).split())
            if len(body) > 200:
                body = body[:200] + "..."
            detail = f"Error alert webhook returned HTTP {response.status}"
            if body:
                detail = f"{detail}: {body}"
            raise RuntimeError(detail)


def _post_webhook_sync(url: str, headers: dict[str, str], payload: dict[str, Any]) -> None:
    body_bytes = json.dumps(payload).encode("utf-8")
    req_headers = dict(headers)
    req_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body_bytes, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=SYNC_POST_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if 200 <= int(status) < 300:
                response.read()
                return
            raise RuntimeError(f"Error alert webhook returned HTTP {status}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Error alert webhook returned HTTP {exc.code}") from None


class ErrorAlertReporter:
    """Process-wide error alert reporter with dedupe, hourly cap, and redaction."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        dedupe_window_seconds: float = DEDUPE_WINDOW_SECONDS,
        hourly_cap: int = HOURLY_CAP,
        hourly_window_seconds: float = HOURLY_WINDOW_SECONDS,
        reconnect_threshold: int = RECONNECT_LOOP_THRESHOLD,
        reconnect_window_seconds: float = RECONNECT_LOOP_WINDOW_SECONDS,
    ) -> None:
        self._clock = clock
        self._dedupe_window = dedupe_window_seconds
        self._hourly_cap = hourly_cap
        self._hourly_window = hourly_window_seconds
        self._lock = threading.Lock()
        self._signature_times: dict[str, float] = {}
        self._sent_times: deque[float] = deque()
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self.reconnect_tracker = ReconnectTracker(
            threshold=reconnect_threshold,
            window_seconds=reconnect_window_seconds,
            clock=clock,
        )

    def reset_limits(self) -> None:
        with self._lock:
            self._signature_times.clear()
            self._sent_times.clear()
        self.reconnect_tracker.reset()

    def _allow_send(self, signature: str) -> bool:
        now = self._clock()
        with self._lock:
            last_sent = self._signature_times.get(signature)
            if last_sent is not None and (now - last_sent) < self._dedupe_window:
                return False

            cutoff = now - self._hourly_window
            while self._sent_times and self._sent_times[0] <= cutoff:
                self._sent_times.popleft()

            if len(self._sent_times) >= self._hourly_cap:
                return False

            self._signature_times[signature] = now
            self._sent_times.append(now)

            expired = [
                sig for sig, ts in self._signature_times.items() if (now - ts) >= self._dedupe_window
            ]
            for sig in expired:
                del self._signature_times[sig]
            return True

    def _resolve_webhook(self) -> tuple[object, str, str, dict[str, str]] | None:
        try:
            cfg = load_config()
        except Exception:
            return None
        url = str(getattr(cfg, "error_webhook_url", "") or "").strip()
        raw_key = getattr(cfg, "error_webhook_key", "")
        if isinstance(raw_key, SecretStr):
            key = raw_key.get_secret_value().strip()
        else:
            key = str(raw_key or "").strip()
        if not url or not key:
            return None
        header_name = str(getattr(cfg, "error_webhook_key_header", "") or "")
        return cfg, url, key, _auth_headers(key, header_name)

    def _build_payload(
        self,
        *,
        cfg: object,
        url: str,
        key: str,
        kind: str,
        signature: str,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
        message: str | None,
        bot: object | None,
        cog: str | None,
        command: str | None,
        event: str | None,
    ) -> tuple[dict[str, Any], list[str]]:
        literals = collect_redaction_literals(cfg, extra_urls=(url,), extra_secrets=(key,))

        if message:
            raw_message = message
            if exc is not None and str(exc):
                exc_text = f"{type(exc).__name__}: {exc}"
                if exc_text not in raw_message:
                    raw_message = f"{raw_message}: {exc_text}"
        elif exc is not None:
            exc_str = str(exc).strip()
            raw_message = f"{type(exc).__name__}: {exc_str}" if exc_str else type(exc).__name__
        else:
            raw_message = kind

        redacted_message = _truncate_message(redact_text(raw_message, literals))
        traceback_tail = _format_traceback_tail(exc_type, exc, tb, literals)

        payload: dict[str, Any] = {
            "kind": kind,
            "signature": signature,
            "when": datetime.now(timezone.utc).isoformat(),
            "version": VERSION,
            "pid": os.getpid(),
            "connected": _is_bot_connected(bot),
            "latency_s": _bot_latency_s(bot),
            "guild_count": _bot_guild_count(bot),
            "message": redacted_message,
            "traceback_tail": traceback_tail,
        }
        if cog:
            payload["cog"] = str(cog)
        if command:
            payload["command"] = str(command)
        if event:
            payload["event"] = str(event)

        return redact_payload(payload, literals), literals

    async def _send_async(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        literals: list[str],
    ) -> None:
        try:
            await _post_webhook(url, headers, payload)
        except Exception as exc:
            log.warning("Error alert webhook POST failed: %s", _safe_error_text(exc, literals))

    def _send_sync(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        literals: list[str],
    ) -> None:
        try:
            _post_webhook_sync(url, headers, payload)
        except Exception as exc:
            log.warning("Error alert webhook sync POST failed: %s", _safe_error_text(exc, literals))

    def report(
        self,
        *,
        kind: str,
        exc: BaseException | None = None,
        exc_info: ExcInfo | None = None,
        message: str | None = None,
        bot: object | None = None,
        cog: str | None = None,
        command: str | None = None,
        event: str | None = None,
        allow_sync: bool = False,
    ) -> bool:
        """Schedule (or sync-send when allowed and no loop is running) an error alert.

        Returns True if an alert was dispatched, False if skipped or suppressed.
        Never raises into the caller.
        """
        try:
            resolved = self._resolve_webhook()
            if resolved is None:
                return False
            cfg, url, key, headers = resolved

            exc_type: type[BaseException] | None = None
            tb: TracebackType | None = None
            if exc_info is not None:
                exc_type, info_exc, tb = exc_info
                if exc is None:
                    exc = info_exc
            if exc is not None:
                if exc_type is None:
                    exc_type = type(exc)
                if tb is None:
                    tb = exc.__traceback__

            signature = build_signature(
                kind=kind,
                exc_type=exc_type,
                exc=exc,
                tb=tb,
                cog=cog,
            )

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            use_async = loop is not None and not loop.is_closed()
            if not use_async and not allow_sync:
                return False

            if not self._allow_send(signature):
                return False

            payload, literals = self._build_payload(
                cfg=cfg,
                url=url,
                key=key,
                kind=kind,
                signature=signature,
                exc_type=exc_type,
                exc=exc,
                tb=tb,
                message=message,
                bot=bot,
                cog=cog,
                command=command,
                event=event,
            )

            if use_async and loop is not None:
                task = loop.create_task(self._send_async(url, headers, payload, literals))
                self._pending_tasks.add(task)
                task.add_done_callback(self._pending_tasks.discard)
                return True

            self._send_sync(url, headers, payload, literals)
            return True
        except Exception:
            return False

    def record_disconnect(self, *, bot: object | None = None) -> bool:
        """Record a gateway disconnect and fire a reconnect_loop alert if threshold reached."""
        try:
            tripped, count = self.reconnect_tracker.record_disconnect()
            if not tripped:
                return False
            return self.report(
                kind="reconnect_loop",
                message=(
                    f"Gateway disconnected {count} times within "
                    f"{int(self.reconnect_tracker._window)}s"
                ),
                bot=bot,
            )
        except Exception:
            return False

    async def drain(self) -> None:
        """Await any in-flight fire-and-forget alert tasks (for tests/shutdown)."""
        while self._pending_tasks:
            tasks = list(self._pending_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)


_DEFAULT_REPORTER = ErrorAlertReporter()


def get_reporter() -> ErrorAlertReporter:
    return _DEFAULT_REPORTER


_excepthook_original: Callable[..., Any] | None = None
_excepthook_state: dict[str, Any] = {"reporter": None, "bot": None}


def _excepthook_wrapper(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
) -> None:
    try:
        if not issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            reporter: ErrorAlertReporter = _excepthook_state.get("reporter") or _DEFAULT_REPORTER
            reporter.report(
                kind="unhandled_exception",
                exc_info=(exc_type, exc_value, exc_tb),
                bot=_excepthook_state.get("bot"),
                allow_sync=True,
            )
    except Exception:
        pass
    prev = _excepthook_original
    if prev is not None:
        prev(exc_type, exc_value, exc_tb)


def install_excepthook(
    reporter: ErrorAlertReporter | None = None,
    *,
    bot: object | None = None,
) -> None:
    """Install sys.excepthook wrapper idempotently, chaining to the previous hook."""
    global _excepthook_original
    _excepthook_state["reporter"] = reporter or _DEFAULT_REPORTER
    _excepthook_state["bot"] = bot
    if sys.excepthook is _excepthook_wrapper:
        return
    _excepthook_original = sys.excepthook
    sys.excepthook = _excepthook_wrapper


def uninstall_excepthook() -> None:
    """Restore the previous sys.excepthook if ours is installed."""
    global _excepthook_original
    if sys.excepthook is _excepthook_wrapper and _excepthook_original is not None:
        sys.excepthook = _excepthook_original
    _excepthook_original = None
    _excepthook_state["reporter"] = None
    _excepthook_state["bot"] = None


_loop_handlers: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[Any, dict[str, Any], Any]] = (
    WeakKeyDictionary()
)


def install_loop_exception_handler(
    loop: asyncio.AbstractEventLoop,
    reporter: ErrorAlertReporter | None = None,
    *,
    bot: object | None = None,
) -> None:
    """Install an asyncio loop exception handler idempotently, chaining to the prior one."""
    existing = _loop_handlers.get(loop)
    current = loop.get_exception_handler()
    if existing is not None and current is existing[2]:
        existing[1]["reporter"] = reporter or _DEFAULT_REPORTER
        existing[1]["bot"] = bot
        return

    state: dict[str, Any] = {"reporter": reporter or _DEFAULT_REPORTER, "bot": bot}
    prev_handler = current

    def _handler(lp: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        try:
            exc = context.get("exception")
            if isinstance(exc, BaseException) and not _should_ignore_loop_exception(exc):
                msg = str(context.get("message") or "") or None
                rep: ErrorAlertReporter = state.get("reporter") or _DEFAULT_REPORTER
                rep.report(
                    kind="asyncio_exception",
                    exc=exc,
                    message=msg,
                    bot=state.get("bot"),
                )
        except Exception:
            pass
        if prev_handler is not None:
            prev_handler(lp, context)
        else:
            lp.default_exception_handler(context)

    _loop_handlers[loop] = (prev_handler, state, _handler)
    loop.set_exception_handler(_handler)


def uninstall_loop_exception_handler(loop: asyncio.AbstractEventLoop) -> None:
    """Restore the prior asyncio loop exception handler if ours is installed."""
    entry = _loop_handlers.pop(loop, None)
    if entry is None:
        return
    prev_handler, _state, wrapper = entry
    if loop.get_exception_handler() is wrapper:
        loop.set_exception_handler(prev_handler)
