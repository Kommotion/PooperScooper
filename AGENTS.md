# PooperScooper — Agent Instructions

Canonical repository guide: **[`GEMINI.md`](GEMINI.md)**. Read it first for full architecture, directory layout, runtime details, and documentation links.

## Quick Reference

- **Branch / Version:** `development` · `VERSION = '2.8.9'` (`cogs/utils/constants.py`)
- **Shell & Python:** Windows PowerShell 5 (**no `&&`**; use `;`). Runs via Task Scheduler `\Pooperscooper\Launch PooperScooper` with **system Python 3.11** (not `venv/`).
- **Run full tests:**
  ```powershell
  C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest -q
  ```
- **Run targeted tests:**
  ```powershell
  C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest tests/test_<name>.py -q
  ```

## Non-Negotiable Guardrails

1. **No secrets or sensitive files:** Never read, print, or commit `config.json`, `palworld_config.json`, `cogs/utils/palworld_utils/palworld.json`, `lavalink/application.yml`, tokens, API/webhook keys, or `data/turkey_hunt_avatar_backup.png` (keep untracked and untouched on disk).
2. **Never auto-sync slash commands:** Never call `bot.tree.sync()` on startup or cog load. Owner runs `!sync_commands` (global) and `!sync_commands ~` (guild-scoped like `/turkeys`, `/candy`).
3. **Command split:** Public features = slash commands (`app_commands`); owner/admin controls = `!` prefix commands (`is_admin_or_illuminaughty()` in `cogs/utils/checks.py` for MTS `illuminaughty` role `1083514560155222086`, guild admins, and owner).
4. **Versioning:** Bump `VERSION` (`cogs/utils/constants.py`) + `tests/test_version.py` + `CHANGELOG.md` + tag without `v` prefix (`2.8.9`) **only when shipping to live**.
5. **Privacy:** Public `!status` hides local paths, PIDs, source, and host:port (those live in `!status admin`). Weekly stats never store message text, prompts, or per-user counts.

## Subfolder Guides

- [`cogs/GEMINI.md`](cogs/GEMINI.md) — Every cog: commands, loops, listeners, data files, dependencies.
- [`cogs/hunt/GEMINI.md`](cogs/hunt/GEMINI.md) — Hunt engine, per-day rarity/schedules, `splice_day_schedule`, avatar backup warning.
- [`cogs/utils/GEMINI.md`](cogs/utils/GEMINI.md) — Shared utilities map.
- [`tests/GEMINI.md`](tests/GEMINI.md) — Offline test suite layout, fixtures, and enforced invariants.
