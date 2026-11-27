# `cogs/utils/` — Shared Utilities Map

Shared infrastructure modules imported across cogs, `PooperScooper.py`, and `scripts/`.

---

## Core, Config & Permissions

| Module | Purpose & Key Exports |
|--------|-----------------------|
| `constants.py` | Single source of truth for `VERSION` (`'2.8.9'`, `__version__`), `POOPER_APP_ID` (`394432249598312459`), `MTS_ILLUMINAUGHTY_ROLE_ID` (`1083514560155222086`), `BOT_AUTHOR`, `PROJECT_ROOT`, `DATA_DIR`, legacy JSON paths (`GAMETIME_JSON`, `BIRTHDAY_JSON`, `BINGO_JSON`, `GAME_PICKER_JSON`, `LEGACY_DATA_FILES`), picture names, and `PALWORLD_UTIL_PATH`. |
| `config.py` | Pydantic v2 models (`BotConfig`, `LavalinkConfig`, `ComfyUIConfig`, `MtsImageJobsConfig`, `WeeklyStatsConfig`, `PalworldConfig`), `SecretStr` wrapping for secrets, env-var overlay (`_apply_env_overrides`), `load_config()`, `thanksgiving_enabled_from_config()`, `load_palworld_config()`. `BotConfig.to_credentials_dict()` deliberately excludes Grok webhook secrets and `weekly_stats`. **Never read or print `config.json` directly.** |
| `server_config.py` | `ServerConfig` & `ServerConfigManager` loading `server_configs/<guild_id>.json` (cached in memory; restart or `clear_cache()` to reload). Exports `get_server_config_manager()`, `get_guild_config(guild_id)`, `list_palworld_enabled_guild_ids()`. See `docs/SERVER_CONFIGS.md` for schema. |
| `checks.py` | Permission decorators & predicates: `is_admin_or_illuminaughty()` / `check_admin_or_illuminaughty()` (allows bot owner anywhere, or guild `administrator` / `illuminaughty` role ID `1083514560155222086` or casefolded name in a guild), `is_palworld_guild()`, `ensure_palworld_guild()`, `is_manager()`, `is_mod()`, `is_admin()`, `is_in_guilds()`. |
| `json_store.py` | `LockedJsonFile` (exclusive `.lock` file + atomic `.tmp` `os.replace`, sync `read`/`write`/`update` and async `aread`/`awrite`/`aupdate` via `asyncio.to_thread`) and `migrate_legacy_data_files()`. |
| `guild_prompt_list.py` | `GuildPromptList` (per-guild string list backed by `LockedJsonFile`, fuzzy duplicate guard via `SequenceMatcher >= 0.85`, slash autocomplete choices) and `build_list_embeds()`. Used by `Bingo`, `GamePicker`, and `RandomGroup`. |
| `utils.py` | Small legacy helpers: `get_pics_path()` (`cogs/utils/pictures/`), `load_credentials()`, `calculate_hours_elapsed()`. |
| `context.py` | Legacy RoboDanny-derived `Context`/`GuildContext` typing & views (`ConfirmationView`, `DisambiguatorView`). |

---

## ComfyUI & Image Generation

| Module | Purpose & Key Exports |
|--------|-----------------------|
| `comfy_client.py` | `ComfyManager` singleton (`manager`) managing hybrid ComfyUI connectivity (`ComfySource`: `EXTERNAL` / `BOT_STARTED` / `DOWN`) on `127.0.0.1:8188`; prefers `ComfyUI_New/.venv` and sets UTF-8 env vars on Windows. HTTP helpers: `is_comfy_running()`, `ensure_comfy_running()`, `get_comfy_status()`, `shutdown_if_bot_started()`, `post_prompt()`, `get_queue()`, `get_history()`, `wait_for_result()`, `interrupt_or_delete_prompt()` (targeted `POST /interrupt` or `POST /queue {"delete": [...]}` + `ComfyPromptTimeout`), `free_memory()`, `upload_image()`, `get_image_bytes()`, `delete_media_file()`/`delete_media_files()` (privacy cleanup), `ui_workflow_to_api_prompt()`. |
| `image_models.py` | `Models` (`StrEnum` with `_missing_` back-compat aliases: `anime_wai_anima`/`wai_anima` → `anima_aesthetic`, `z_image_turbo_fp8` → `anime_wai_illustrious`), `NsfwLevel`, `ImageCreation`, `BackgroundImage`, `BaseComfyWorkflowModel` + 10 ComfyUI model subclasses (9 generate + `ComfyKrea2IdentityEditModel`), `apply_standard_latent_size()`, `workflow_sample_facts()`, `sample_facts_for_image()`. |
| `identity_edit.py` | Shared Krea 2 Identity Edit helpers: `identity_edit_output_size()` (~1 MP multiples of 64, ~2 MP cap), `static_png_avatar()`, `prepare_identity_edit_bytes()` (GIF first frame, EXIF transpose, mode normalization, Lanczos downscale without upscaling), `resolve_identity_edit_source()`, `build_identity_edit_creation()`, `enqueue_identity_edit()`, plus Pillow-only `/halloweenify` borders (`HALLOWEEN_FRAMES`, `render_halloween_frame_png()`). |

---

## Music & Voice

| Module | Purpose & Key Exports |
|--------|-----------------------|
| `lavalink_server.py` | `LavalinkSettings`, `load_lavalink_settings()`, `write_lavalink_config()` (renders gitignored `lavalink/application.yml` from `application.yml.template` + `config.json`, writes `yt-dlp-wrapper.bat`), and `LavalinkServerManager` (`start()`, `stop()`, `kill_existing_on_port()`, `status_summary()`). |
| `lavalink_client.py` | Wavelink 3 node lifecycle: `connect_lavalink()`, `connect_lavalink_with_retry()`, `reconnect_lavalink()`. |
| `voice_status.py` | `VoiceStatusManager` & `format_now_playing()`. Hooks `bot._connection.parsers` for `VOICE_CHANNEL_STATUS_UPDATE` and `CHANNEL_INFO` (gateway op 43) since discord.py 2.7.1 does not cache voice statuses. Persists bot-written status text to `data/voice_status.json`, never overwrites unknown or user-set statuses, and clears stale bot lines after restart. |

---

## Weekly Stats & Dashboard Cards

| Module | Purpose & Key Exports |
|--------|-----------------------|
| `stats_store.py` | `StatsStore` (`data/weekly_stats.sqlite3`): buffers deltas in memory until `flush()` writes one SQLite transaction. Tracks weekly & all-time channels, reactions, commands (including foreign bot slash commands tagged with `app_id`/`bot_name`), voice minutes, heatmaps, and image-gen dimensions; idempotent `close_week()`, closed-week card state, and backfill tables (`backfill_span`, `backfill_week`, `history_applied`). **Privacy invariant:** no message text/prompts; only `active_members` holds `user_id` (cleared each week). |
| `stats_schedule.py` | `PostSchedule`, `week_start_for()` (Monday-start `America/Los_Angeles` via `ZoneInfo`), `post_moment_for()`, `due_week()` (Sunday 21:00 PT default, single catch-up), `split_voice_minutes()` (DST-safe). |
| `stats_commands.py` | AST source scanner & live bot walker (`alias_map_from_source()`, `alias_map_from_bot()`, `canonical_command_name()`) plus owner-only command discovery (`owner_only_names_from_source()`, `owner_only_names_from_bot()`, `is_owner_only_name()`) so admin commands stay off public cards. |
| `stats_card.py` & `stats_designs/` | `CardNames`, `DEFAULT_CARD_DESIGN = "A"`, `render_stats_card()`, `render_alltime_card()`. Delegates to `stats_designs/` (`design_a.py`–`design_d.py`, `_common.py`, `render_design()`). Never reads or draws member names. |
| `emoji_cache.py` | Disk cache (`data/emoji_cache/<id>.png`) for custom emoji images. `prefetch()` downloads missing PNG/GIF/WebP icons from the public Discord CDN (no bot token); `load_image()` reads disk only during card rendering. |

---

## Reminders, Grok, Palworld & Static Pictures

| Module | Purpose & Key Exports |
|--------|-----------------------|
| `remind_parse.py` | Pure natural-language time & recurrence parser (`parse_when()`, `next_occurrence()`, `RepeatRule`, `ParsedWhen`, `resolve_timezone()`, `describe_repeat()`). Uses `dateparser` + `ZoneInfo`; no Discord imports. |
| `grok_refs.py` | `GrokRefs` (`data/grok_refs.json`, atomic write, 24h TTL single-use interaction refs) and `parse_remind_block()` for `PS-REMIND v1` embed fields (supports `text` and base64url `text_b64` for private reminders). |
| `palworld_settings.py` | Frozen `PalworldSettings` dataclass loaded from `palworld_config.json` via `load_palworld_settings()`. |
| `palworld_utils/` | `palworld_util.py` (`PalworldUtil`: Windows/Linux SteamCMD, server launch/stop, backup rotation, RCON commands), `util.py` (`psutil` process helpers), `palworld_rcon/source_rcon.py` (Source RCON protocol). Runtime files `palworld.json`, `server_times.json`, and `logs/` are gitignored. |
| `pictures/` | Static JPEGs (`pooperscooper.jpg`, `cooksandmocha.jpg`, `goodboysandgirls.jpg`, `cooks.jpg`, `mars.jpg`) attached by `!about` and `!mars`. |
