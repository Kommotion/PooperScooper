# `tests/` — Offline Test Suite Guide

690 offline unit and integration tests across 33 test modules. Zero live Discord connections, zero ComfyUI/Lavalink calls, zero network access, and zero writes to live `data/` or `config.json`.

---

## Running Tests

`pyproject.toml` sets `[tool.pytest.ini_options] testpaths = ["tests"]`. Always invoke system Python 3.11 (PowerShell 5):

```powershell
# Full suite
C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest -q

# Single test file
C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest tests/test_turkeyhunt.py -q

# Keyword filter
C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest -k "status or checks" -q
```

---

## Test Suite Layout

| Area | Test Modules (Count) | What They Cover |
|------|----------------------|-----------------|
| **Core, Bot & Permissions** | `test_smoke.py` (10), `test_setup_hook.py` (2), `test_version.py` (6), `test_checks.py` (8) | Config validation & env overrides, `LockedJsonFile`, legacy migration, stale VC detection, owner/team `setup_hook`, `VERSION` single-source pinning, `!about`, `!status` vs `!status admin`, `is_admin_or_illuminaughty`. |
| **Hunts & Seasonal** | `test_turkeyhunt.py` (43), `test_candyhunt.py` (98), `test_costume.py` (38), `test_halloween_sunset.py` (11), `test_halloweenify.py` (45) | Turkey hunt schedules, Black Friday rarity/splicing, claims/grease, recaps, Monday final/archive, avatar snapshot/revert, local `ctl` inbox; candy hunt scheduling/streaks/frenzy/wrapup; Halloween costume schedule/retries; `halloween_enabled` sunset switch; `/halloweenify` presets & Pillow frames. |
| **Image Gen & ComfyUI** | `test_image_models.py` (12), `test_comfy_client.py` (7), `test_prompt_detail_button.py` (16), `test_mts_image_jobs.py` (49) | Model enum order & retired aliases, workflow JSON validation, Comfy timeout cancel & privacy file cleanup, prompt-detail button expiry, headless `mts_image_jobs` schema/channel/atomic-move handling. |
| **Music & Voice** | `test_music_card.py` (17), `test_music_playlist_recovery.py` (20), `test_voice_status.py` (19) | Now Playing layout/reuse, per-guild sessions, YouTube playlist HTTP-500 `yt-dlp` recovery (no shell injection), `VoiceStatusManager` gateway parsers & non-clobbering rules. |
| **Weekly Stats & Backfill** | `test_stats_store.py` (18), `test_stats_privacy.py` (4), `test_stats_schedule.py` (8), `test_stats_commands.py` (9), `test_stats_28_3.py` (20), `test_stats_card.py` (8), `test_stats_designs.py` (8), `test_emoji_cache.py` (6), `test_weekly_stats_cog.py` (22), `test_backfill_weekly_stats.py` (7) | Buffered SQLite store, privacy invariants, Pacific DST schedule, AST command alias/owner filtering, closed-week overlay, PNG rendering (designs A–D), disk-only render emoji cache, cog listeners & posting, REST backfill window/idempotency. |
| **Other Cogs** | `test_grok.py` (35), `test_grok_remind.py` (15), `test_reminders.py` (23), `test_malfoyd.py` (20), `test_malfoyd_fallback.py` (60), `test_updates.py` (9), `test_eastereggs.py` (17) | `/grok` quotas/webhook/refs, `PS-REMIND v1` parsing & trust checks, reminder parsing/firing/snooze, Malfoyd queue/rerolls & SSRF-safe fallback media downloader, `!announce`/notify role, phrase easter eggs. |

---

## Fixtures & Patterns

- **`tests/conftest.py`:** Minimal — only inserts the repo root onto `sys.path`.
- **Async execution:** Tests use `asyncio.run(...)` inside regular `def test_*` functions (no `pytest-asyncio` plugin dependency).
- **Filesystem & state isolation:** Always pass `tmp_path` (or `tempfile.TemporaryDirectory`) into injectable store/book/cog paths. Several modules provide autouse/local fixtures to protect `data/` and block live calls:
  - `test_grok.py` — `_isolate_grok_refs` (redirects `GROK_REFS_PATH` & `GROK_USAGE_PATH` to `tmp_path`).
  - `test_voice_status.py` — `_isolated_voice_status_file` (redirects `DEFAULT_VOICE_STATUS_PATH`).
  - `test_music_playlist_recovery.py` — `no_live_calls` (blocks live Lavalink/`yt-dlp`).
  - `test_halloweenify.py` — `_halloweenify_callbacks_run_in_season` (enables `/halloweenify` inside callbacks).
  - `test_stats_store.py`, `test_stats_28_3.py` — `store` fixture (fresh SQLite DB in `tmp_path`, auto-closed).
- **Fakes over live Discord:** Tests construct `SimpleNamespace` / lightweight subclasses (`FakeBot`, `HuntChannel`, `ScriptedRng`) and `unittest.mock.AsyncMock` / `monkeypatch` rather than connecting to Discord.

---

## Key Invariants Enforced by Tests

Keep these passing whenever modifying related code:

1. **No auto-sync of slash commands:**
   - `test_halloween_sunset.py::test_setup_hook_does_not_call_tree_sync` asserts `setup_hook()` never invokes `bot.tree.sync()` under `halloween_enabled=False`, `True`, or unreadable config.
   - `test_turkeyhunt.py::test_commands_exist_and_are_not_synced` asserts `cogs/turkeyhunt.py` contains no `tree.sync` / `sync_commands` calls and never uses `utils.get` for channel lookup.
2. **Public `!status` privacy & `!status admin` gate:**
   - `test_version.py::test_status_reports_health_and_hides_owner_comfy_details` bans `pid`, `root`, `source`, `host`, `port`, `127.0.0.1`, `8188`, `c:\`, `bot_owns_process`, `last_health_check`, and `ready` from public `!status`.
   - `test_version.py::test_status_admin_requires_admin_check_and_shows_diagnostics` + `test_checks.py` verify `!status admin` requires `is_admin_or_illuminaughty()` (owner, guild admin, or `illuminaughty` role ID `1083514560155222086`).
3. **Single-source version pinning:**
   - `test_version.py` pins `cogs.utils.constants.VERSION` (`"2.8.9"`), verifies `pyproject.toml` dynamic version tracking, and checks `!about` / `!status` display. Only update `test_version.py` when bumping `VERSION` to ship live.
4. **Weekly stats privacy & owner filtering:**
   - `test_stats_privacy.py` enforces zero `content`/`text`/`prompt`/`message_body` SQLite columns or recorder params, zero user IDs in `weekly_snapshots`, and `active_members` as the sole table containing `user_id`.
   - `test_stats_28_3.py` and `test_stats_commands.py` enforce that owner-only commands stay excluded from public command rankings.
5. **Hunt safety & schedule splicing:**
   - `test_turkeyhunt.py` enforces `thanksgiving_enabled=false` silence, `splice_day_schedule` replacing only pending slots for one day, once-only avatar apply/revert on a temp backup, refusal of test drops/sessions in MTS or live drop channel, and zero role pings in generated copy.
6. **ComfyUI, Malfoyd & Voice safety:**
   - `test_comfy_client.py` verifies timeout cancels running/pending prompts and deletes leftover input/output files.
   - `test_malfoyd_fallback.py` verifies host allowlists, content-length caps, and public-unicast IP SSRF blocking.
   - `test_voice_status.py` verifies unknown or user-set voice channel statuses are never overwritten.
