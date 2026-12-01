"""Unit tests for F6: non-blocking LavalinkServerManager async lifecycle and subprocess timeouts.

Completely offline: no live Discord, no live Lavalink, no real sockets or subprocesses.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import cogs.utils.lavalink_server as lavalink_server
from cogs.utils.lavalink_server import (
    LavalinkServerManager,
    LavalinkSettings,
    _kill_pid,
    _pids_listening_on_port,
)


def _make_settings(
    tmp_path: Path,
    *,
    enabled: bool = True,
    managed: bool = True,
    kill_existing: bool = False,
    port: int = 19999,
    startup_timeout_seconds: int = 2,
) -> LavalinkSettings:
    return LavalinkSettings(
        enabled=enabled,
        managed=managed,
        auto_start=True,
        kill_existing=kill_existing,
        host="127.0.0.1",
        port=port,
        password="test-password",
        java_executable="java",
        directory=tmp_path,
        ytdlp_executable=None,
        spotify_country_code="US",
        deezer_arl="",
        startup_timeout_seconds=startup_timeout_seconds,
    )


class _FakeProcess:
    def __init__(self, pid: int = 43210, *, alive: bool = True, wait_side_effect=None) -> None:
        self.pid = pid
        self._alive = alive
        self.returncode: int | None = None if alive else 0
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []
        self._wait_side_effect = wait_side_effect

    def poll(self) -> int | None:
        return None if self._alive else self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self._alive = False
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self._wait_side_effect is not None:
            result = self._wait_side_effect(timeout, self)
            if isinstance(result, Exception):
                raise result
        self._alive = False
        self.returncode = 0
        return 0


def test_running_property_does_not_probe_network(monkeypatch, tmp_path):
    def forbidden_probe(*args, **kwargs):
        raise AssertionError("running property must not perform synchronous network probes")

    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", forbidden_probe)
    monkeypatch.setattr(lavalink_server, "_port_listening", forbidden_probe)
    monkeypatch.setattr(lavalink_server, "_lavalink_reachable", forbidden_probe)

    manager = LavalinkServerManager(_make_settings(tmp_path), {})
    assert manager.running is False
    assert manager.started_by_bot is False

    proc = _FakeProcess(alive=True)
    manager._process = proc
    manager._started_by_bot = True
    assert manager.running is True
    assert manager.started_by_bot is True

    proc._alive = False
    proc.returncode = 1
    assert manager.running is False
    assert manager.started_by_bot is False


def test_is_running_updates_cached_state_via_to_thread(monkeypatch, tmp_path):
    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(lavalink_server.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", lambda host, port, password=None: True)
    monkeypatch.setattr(lavalink_server, "_port_listening", lambda host, port: False)

    manager = LavalinkServerManager(_make_settings(tmp_path, managed=False), {})
    assert manager.running is False
    assert asyncio.run(manager.is_running()) is True
    assert lavalink_server._lavalink_http_ready in to_thread_calls

    # Subsequent reads of .running use cached state without probing.
    def forbidden_probe(*args, **kwargs):
        raise AssertionError("running property must not probe network")

    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", forbidden_probe)
    monkeypatch.setattr(lavalink_server, "_port_listening", forbidden_probe)
    assert manager.running is True
    assert manager.status_summary() == "online (external) @ 127.0.0.1:19999"


def test_start_offloads_blocking_calls_to_thread(monkeypatch, tmp_path):
    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(lavalink_server.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(lavalink_server, "start_somafm_relay", lambda: 54321)
    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", lambda host, port, password=None: False)
    monkeypatch.setattr(lavalink_server, "_port_listening", lambda host, port: True)

    manager = LavalinkServerManager(_make_settings(tmp_path, managed=True, kill_existing=False), {})
    started = asyncio.run(manager.start())
    assert started is True
    assert manager.running is True
    assert manager.started_by_bot is False
    assert lavalink_server.start_somafm_relay in to_thread_calls
    assert lavalink_server._lavalink_http_ready in to_thread_calls
    assert lavalink_server._port_listening in to_thread_calls


def test_async_methods_keep_event_loop_responsive_with_slow_blocking_fakes(monkeypatch, tmp_path):
    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    def slow_http_ready(host, port, password=None):
        time.sleep(0.12)
        return True

    def slow_pids(port):
        time.sleep(0.08)
        return {987654}

    def slow_kill(pid):
        time.sleep(0.08)
        return True

    port_checks = iter([True, False, False])

    def slow_port_listening(host, port):
        time.sleep(0.06)
        return next(port_checks, False)

    def slow_stop_relay():
        time.sleep(0.08)

    def slow_wait(timeout, proc):
        time.sleep(0.10)
        return 0

    monkeypatch.setattr(lavalink_server.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", slow_http_ready)
    monkeypatch.setattr(lavalink_server, "_pids_listening_on_port", slow_pids)
    monkeypatch.setattr(lavalink_server, "_kill_pid", slow_kill)
    monkeypatch.setattr(lavalink_server, "_port_listening", slow_port_listening)
    monkeypatch.setattr(lavalink_server, "stop_somafm_relay", slow_stop_relay)

    async def scenario():
        ticks = 0
        stop_ticker = False

        async def ticker():
            nonlocal ticks
            while not stop_ticker:
                ticks += 1
                await asyncio.sleep(0.01)

        ticker_task = asyncio.create_task(ticker())
        try:
            manager = LavalinkServerManager(_make_settings(tmp_path, managed=True, kill_existing=True), {})
            proc = _FakeProcess(alive=True, wait_side_effect=slow_wait)
            manager._process = proc
            manager._started_by_bot = True

            ready = await manager.wait_until_ready()
            assert ready is True
            ticks_after_ready = ticks
            assert ticks_after_ready >= 3

            await manager.stop()
            assert ticks > ticks_after_ready + 3
            assert manager.running is False
        finally:
            stop_ticker = True
            await ticker_task

    asyncio.run(scenario())

    assert slow_http_ready in to_thread_calls
    assert slow_stop_relay in to_thread_calls
    assert slow_pids in to_thread_calls
    assert slow_kill in to_thread_calls
    assert slow_port_listening in to_thread_calls
    assert any(getattr(fn, "__name__", None) == "wait" for fn in to_thread_calls)


def test_stop_escalates_to_kill_on_wait_timeout_via_to_thread(monkeypatch, tmp_path):
    to_thread_calls: list[tuple[object, dict]] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append((func, dict(kwargs)))
        return await real_to_thread(func, *args, **kwargs)

    attempts = {"n": 0}

    def wait_then_succeed(timeout, proc):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return subprocess.TimeoutExpired(cmd="java", timeout=timeout)
        return 0

    proc = _FakeProcess(alive=True, wait_side_effect=wait_then_succeed)

    monkeypatch.setattr(lavalink_server.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(lavalink_server, "stop_somafm_relay", lambda: None)
    monkeypatch.setattr(lavalink_server, "_port_listening", lambda host, port: False)

    manager = LavalinkServerManager(_make_settings(tmp_path, managed=True, kill_existing=True), {})
    manager._process = proc
    manager._started_by_bot = True

    asyncio.run(manager.stop())

    assert proc.terminated is True
    assert proc.killed is True
    assert proc.wait_timeouts == [10, 5]
    wait_calls = [(fn, kw) for fn, kw in to_thread_calls if getattr(fn, "__name__", None) == "wait"]
    assert len(wait_calls) == 2
    assert wait_calls[0][1].get("timeout") == 10
    assert wait_calls[1][1].get("timeout") == 5
    assert any(fn is lavalink_server.stop_somafm_relay for fn, _ in to_thread_calls)


def test_subprocess_run_passes_timeout_for_netstat_taskkill_and_posix(monkeypatch):
    recorded_calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, *args, **kwargs):
        recorded_calls.append((list(cmd), dict(kwargs)))
        if cmd[0] == "netstat":
            return SimpleNamespace(
                stdout="  TCP    127.0.0.1:19999   0.0.0.0:0   LISTENING   4242\n",
                returncode=0,
            )
        if cmd[0] == "taskkill":
            return SimpleNamespace(stdout="", returncode=0)
        return SimpleNamespace(stdout="4242\n", returncode=0)

    monkeypatch.setattr(lavalink_server.subprocess, "run", fake_run)
    monkeypatch.setattr(lavalink_server.sys, "platform", "win32")

    assert _pids_listening_on_port(19999) == {4242}
    assert _kill_pid(4242) is True

    monkeypatch.setattr(lavalink_server.sys, "platform", "linux")
    assert _pids_listening_on_port(19999) == {4242}

    assert len(recorded_calls) == 3
    for cmd, kwargs in recorded_calls:
        assert "timeout" in kwargs, f"subprocess.run for {cmd} missing timeout"
        assert isinstance(kwargs["timeout"], (int, float)) and kwargs["timeout"] > 0


def test_subprocess_run_timeout_expired_is_handled_gracefully(monkeypatch):
    def timeout_run(cmd, *args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1))

    monkeypatch.setattr(lavalink_server.subprocess, "run", timeout_run)
    monkeypatch.setattr(lavalink_server.sys, "platform", "win32")

    assert _pids_listening_on_port(19999) == set()
    assert _kill_pid(4242) is False


def test_s6_stop_refreshes_reachability_off_loop_when_kill_existing_false(monkeypatch, tmp_path):
    to_thread_calls: list[object] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(lavalink_server.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(lavalink_server, "stop_somafm_relay", lambda: None)
    monkeypatch.setattr(lavalink_server, "_port_listening", lambda host, port: True)

    manager = LavalinkServerManager(
        _make_settings(tmp_path, managed=True, kill_existing=False),
        {},
    )
    manager._last_reachable = True

    asyncio.run(manager.stop())

    assert lavalink_server._port_listening in to_thread_calls
    assert manager.running is True


def test_s6_general_status_and_lavalink_commands_await_is_running(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    import discord
    import wavelink

    from cogs.general import General

    settings = _make_settings(tmp_path, managed=True, kill_existing=False)
    settings.auto_start = False
    manager = LavalinkServerManager(settings, {})

    reachable = {"up": True}
    monkeypatch.setattr(lavalink_server, "_lavalink_http_ready", lambda host, port, password=None: reachable["up"])
    monkeypatch.setattr(lavalink_server, "_port_listening", lambda host, port: reachable["up"])
    monkeypatch.setattr(lavalink_server, "stop_somafm_relay", lambda: None)
    monkeypatch.setattr(wavelink.Pool, "_Pool__nodes", {"main": object()}, raising=False)

    bot = SimpleNamespace(
        guilds=[],
        users=[],
        commands_executed=0,
        cogs={"General": object()},
        uptime=discord.utils.utcnow(),
        user=None,
        lavalink_settings=settings,
        lavalink_server=manager,
        get_cog=lambda _name: None,
        is_owner=AsyncMock(return_value=True),
    )
    cog = General(bot)

    class _Ctx:
        def __init__(self) -> None:
            self.sent: list[tuple[tuple, dict]] = []

        async def send(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    async def scenario():
        # Cached running is initially False (auto_start=False never called start()),
        # but external Lavalink is reachable.
        assert manager.running is False

        # 1. _send_lavalink_status refreshes via is_running() and shows online.
        ctx_status = _Ctx()
        await cog._send_lavalink_status(ctx_status)
        assert manager.running is True
        embed = ctx_status.sent[-1][1]["embed"]
        assert "online (external)" in embed.description

        # 2. If external Lavalink goes down after boot, _lavalink_facts refreshes to offline.
        reachable["up"] = False
        facts = await cog._lavalink_facts()
        assert facts["online"] is False
        assert manager.running is False

        # 3. When Lavalink comes back up, public/admin status embeds see it online.
        reachable["up"] = True
        pub_embed = await cog.build_public_status_embed()
        assert "🟢 **Music** — Online" in pub_embed.fields[1].value
        admin_embed = await cog.build_admin_status_embed()
        assert "Lavalink: 🟢 **Online**" in admin_embed.fields[1].value

        # 4. !lavalink stop with kill_existing=False reports that Lavalink is still running.
        ctx_stop = _Ctx()
        await General.lavalink_stop.callback(cog, ctx_stop)
        assert "still be running" in ctx_stop.sent[-1][0][0]

        # 5. Once port is actually down, !lavalink stop reports Stopped Lavalink.
        reachable["up"] = False
        ctx_stop2 = _Ctx()
        await General.lavalink_stop.callback(cog, ctx_stop2)
        assert ctx_stop2.sent[-1][0][0] == "Stopped Lavalink."

    asyncio.run(scenario())
