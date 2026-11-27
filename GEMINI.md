# PooperScooper — Agent Guide

Personal Python `discord.py` (`AutoShardedBot`, `>=2.7.0`) Discord bot primarily built for **Menaces to Sobriety** (MTS, guild `932057681307512922`), with configs also present for **PooperScooper Support** (`1045144253627637830`) and **Shepherd's Farm** (`880094916418625638`).

- **Current version:** `2.8.9` — canonical source is `VERSION` in `cogs/utils/constants.py` (referenced dynamically by `pyproject.toml`).
- **Active branch:** `development`.
- **Entrypoint:** `PooperScooper.py` (prefix `!`, full intents including `members`, `presences`, `message_content`; default `AllowedMentions(roles=False, everyone=False, users=True)`).

---

## Architecture & Directory Map

| Path | Role |
|------|------|
| `PooperScooper.py` | Bot entrypoint, CLI (`-d`/`--debug`), rotating logs (`pooperscooper.log`, 5 MB × 10 files), legacy root-to-`data/` migration, `initial_extensions` (20 cogs), `extensions_to_load()`, and `setup_hook()`. |
| `cogs/` | All Discord cogs plus `malfoyd_media.py` and `cogs/assets/music/`. See [`cogs/GEMINI.md`](cogs/GEMINI.md). |
| `cogs/hunt/` | Modular, themeable hunt engine (scheduling, rarity rolls, persisted book, copy guards, local test inbox) driving `cogs/turkeyhunt.py`. See [`cogs/hunt/GEMINI.md`](cogs/hunt/GEMINI.md). |
| `cogs/utils/` | Shared config (`config.py`, `server_config.py`), permission checks (`checks.py`), ComfyUI/Lavalink clients, SQLite weekly stats & Pillow cards, reminder/Grok helpers, Palworld RCON/process utilities, static pictures. See [`cogs/utils/GEMINI.md`](cogs/utils/GEMINI.md). |
| `server_configs/` | Per-guild JSON configs (`932057681307512922.json`, `1045144253627637830.json`, `880094916418625638.json`, `example.json`). Cached in memory on load. |
| `scripts/` | Standalone operator utilities: REST-only Discord history backfills & model reclassification (`backfill_*.py`, `rebuild_closed_week_card.py`, `reclassify_imagegen_models.py` — never open a gateway, safe alongside the live bot), fake-data card design preview (`render_stats_designs.py`), and local turkey-hunt control CLI (`turkeyhunt_ctl.py`). |
| `docs/` | Feature and operator guides (indexed below). |
| `tests/` | Offline pytest suite (690 tests across 33 files; no live Discord, ComfyUI, Lavalink, or network calls). See [`tests/GEMINI.md`](tests/GEMINI.md). |
| `assets/` | Tracked static assets: `assets/avatars/pilgrim_shepherd.png`, `assets/fonts/Inter-*.ttf`, `assets/halloween/*`. |
| `data/` | **Gitignored runtime state** (`*.json`, `*.sqlite3*`, `emoji_cache/`, `turkey_hunt_ctl/`, `mts_image_jobs/` payloads). Only `.gitkeep` and `data/mts_image_jobs/.gitignore` are tracked. **Warning:** `data/*.png` is *not* gitignored (see guardrails). |
| `lavalink/` | Lavalink templates/scripts (`application.yml.template`, `setup.ps1`). Generated `application.yml`, `Lavalink.jar`, `plugins/`, and `logs/` are gitignored. |
| `ComfyUI_New/` | Gitignored local ComfyUI install (`:8188`) shared with Comfy Desktop; holds weights (`models/`) and API workflows (`user/default/workflows/`). |

### Cog Loading Gates (`PooperScooper.py`)

- `halloween_enabled` (`config.json`, default `false`): gates `cogs.candyhunt`, `cogs.costume`, and `/halloweenify` inside `cogs.imagediffusion`. Unreadable config leaves Halloween off.
- `thanksgiving_enabled` (`config.json`, default `false`): `cogs.turkeyhunt` **always loads** so `!turkeyadmin` and local test controls work; the flag gates only the live event (kickoff, drops, recaps, winner post, cleanup, avatar).
- `mts_image_jobs.enabled` (`config.json`, default `false`): `cogs.mts_image_jobs` always loads; the flag gates claiming inbox jobs.
- `cogs.malfoyd` always loads regardless of seasonal flags.

---

## Runtime & Environment Essentials

- **OS & Shell:** Windows running **PowerShell 5** (`powershell.exe`).
  - **No `&&` operator** — chain commands with `;` or check `$LASTEXITCODE`.
  - PowerShell 5 strips inner double quotes when passing inline Python via `-c`; pipe heredocs (`@' ... '@ | python -`) when running multi-line snippets.
- **Production launcher:** Windows Task Scheduler task `\Pooperscooper\Launch PooperScooper`.
- **Interpreter:** Runs on **system Python 3.11** — `C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe` — **NOT** `venv/`. Always run tests and tooling with that exact interpreter unless explicitly targeting `ComfyUI_New\.venv`.
- **Local integrations:**
  - **ComfyUI (`127.0.0.1:8188`, `ComfyUI_New/`):** Single server shared by the bot and Comfy Desktop on an RTX A4000 Laptop (8 GB VRAM). `cogs/utils/comfy_client.py` attaches if already up (`external`) or starts `ComfyUI_New/main.py` using `ComfyUI_New/.venv` (`bot_started`). Unloads VRAM via `POST /free` on model switch.
  - **Lavalink / Wavelink (`localhost:2333`, `lavalink/`):** Requires Java 17+, FFmpeg, and `yt-dlp`. When `lavalink.managed: true`, `cogs/utils/lavalink_server.py` generates `lavalink/application.yml` from `application.yml.template` + `config.json` and manages the Java process.
  - **Palworld (Windows native):** Managed via SteamCMD + Source RCON (`palworld_config.json` + `cogs/utils/palworld_utils/palworld.json`, gated per guild by `server_configs` `palworld.enabled`).
  - **Grok webhook:** External HTTP webhook configured via `grok_webhook_url` / `grok_webhook_key` in `config.json`; pairs with `cogs/reminders.py` via `data/grok_refs.json` (`PS-REMIND v1` embeds).

---

## Testing

Run the full offline test suite with system Python 3.11:

```powershell
C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest -q
```

Targeted file or expression:

```powershell
C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest tests/test_turkeyhunt.py -q
C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest -k "status" -q
```

**Testing expectations:**
- Every test must remain completely offline (no live Discord login, no ComfyUI/Lavalink, no network, no reading `config.json`, no touching `data/`).
- Use `tmp_path`, `monkeypatch`, fake Discord objects, injectable clocks/paths, and `asyncio.run(...)`.
- Add or update unit tests for any behavioral change, and run targeted + full pytest before finishing code work.

---

## Strict Repo Conventions & Guardrails

1. **Slash vs. Prefix Command Split**
   - **Public user-facing features** are **slash commands** (`app_commands`). (Existing legacy exceptions: music playback `!play`/`!skip`/etc., `!status`, `!about`, `!gay`, and `!palworld` prefix mirrors.)
   - **Owner & admin controls** are **`!` prefix commands** (typically `hidden=True`), never slash commands (e.g. `!sync_commands`, `!status admin`, `!statscard`, `!announce`, `!turkeyadmin`, `!candyadmin`, `!costume`, `!malfoyd_post`, `!lavalink`, `!reload_cog`).
   - **MTS admin role check:** `illuminaughty` (`MTS_ILLUMINAUGHTY_ROLE_ID = 1083514560155222086` in `cogs/utils/constants.py`), enforced via `is_admin_or_illuminaughty()` / `check_admin_or_illuminaughty()` in `cogs/utils/checks.py` (allows bot owner anywhere, or guild `administrator` / `illuminaughty` role in a guild).

2. **Never Auto-Sync Slash Commands**
   - Never call `bot.tree.sync()` during startup (`setup_hook`), cog load, or reload.
   - The owner publishes command changes manually in Discord:
     - `!sync_commands` — sync global commands.
     - `!sync_commands ~` — sync guild-scoped commands inside each target guild (e.g. `/turkeys` and `/candy` in MTS and Support).

3. **Versioning & Shipping to Live**
   - Bump `VERSION` in `cogs/utils/constants.py`, update `tests/test_version.py`, add a `CHANGELOG.md` entry, and create a git tag **without a `v` prefix** (e.g., `2.8.9`, not `v2.8.9`) **ONLY when shipping to live**.
   - Do not bump version, commit, tag, push, or restart the live Task Scheduler bot unless explicitly requested.

4. **Secrets & Untracked Runtime Files — Never Read, Print, or Commit**
   - **Never** read, print, log, or commit `config.json`, `palworld_config.json`, `cogs/utils/palworld_utils/palworld.json`, `lavalink/application.yml`, Discord tokens, Spotify/Civitai/Grok webhook keys or URLs, or personal tokens.
   - **Never** stage, commit, inspect, overwrite, or delete `data/turkey_hunt_avatar_backup.png` (`data/*.png` is not gitignored; it is the live global-avatar restore snapshot for the Thanksgiving hunt).
   - Never edit live `data/*.json` or `data/weekly_stats.sqlite3` while the bot is running; stop the bot first (or operate on a copy).

5. **Privacy & Mention Hygiene**
   - Public `!status` must never expose local paths, PIDs, ComfyUI source/root/errors, or host:port endpoints (those live under `!status admin` only).
   - Weekly stats (`cogs/utils/stats_store.py`) must remain strictly aggregate: never store message text, prompts, or per-user counts (`active_members` is the only table with `user_id`, cleared on week close).
   - Automated posts (hunts, stats cards, image jobs, reminders) must suppress unwanted pings via `discord.AllowedMentions.none()` or tightly scoped allowlists.

---

## Documentation Index

### Subfolder Agent Guides
- [`cogs/GEMINI.md`](cogs/GEMINI.md) — Complete map of all cogs (commands, loops, listeners, data files, dependencies).
- [`cogs/hunt/GEMINI.md`](cogs/hunt/GEMINI.md) — Modular hunt engine architecture, per-day schedules & rarity tables, `splice_day_schedule` rules, avatar backup warning.
- [`cogs/utils/GEMINI.md`](cogs/utils/GEMINI.md) — Shared utility modules (config, checks, ComfyUI, Lavalink, stats, reminders, Grok, Palworld).
- [`tests/GEMINI.md`](tests/GEMINI.md) — Test suite layout, patterns/fixtures, and enforced invariants.

### Existing Guides (`docs/`)
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — Windows native vs. Docker Compose deployment and log rotation.
- [`docs/SERVER_CONFIGS.md`](docs/SERVER_CONFIGS.md) — Complete `server_configs/<guild_id>.json` schema reference.
- [`docs/IMAGE_GENERATION.md`](docs/IMAGE_GENERATION.md) — ComfyUI architecture, active models, adding models, 8 GB VRAM management.
- [`docs/IMG2IMG_GUIDE.md`](docs/IMG2IMG_GUIDE.md) — Classic SDXL/Anima img2img workflows in ComfyUI.
- [`docs/KREA2_IDENTITY_EDIT_GUIDE.md`](docs/KREA2_IDENTITY_EDIT_GUIDE.md) — Krea 2 Identity Edit LoRA setup and `/imagegen edit`.
- [`docs/MTS_IMAGE_JOBS.md`](docs/MTS_IMAGE_JOBS.md) — Headless folder-inbox image job schema (`generate` & `upload`) and failure/restart rules.
- [`docs/README_turkeyhunt.md`](docs/README_turkeyhunt.md) — Thanksgiving turkey hunt calendar, rules, `!turkeyadmin`, and `scripts/turkeyhunt_ctl.py`.
- [`docs/README_candyhunt.md`](docs/README_candyhunt.md) — Halloween candy hunt calendar, tuning overrides, reset procedure, and `!candyadmin`.
