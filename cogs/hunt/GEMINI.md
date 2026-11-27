# `cogs/hunt/` — Modular Hunt Engine

Pure, themeable hunt engine backing `cogs/turkeyhunt.py` (Thanksgiving turkey hunt). All Discord I/O stays in the cog; everything under `cogs/hunt/` is deterministic/testable offline with fake clocks, seeded RNGs, and injectable paths.

Halloween's live event remains in `cogs/candyhunt.py`; `HalloweenTheme` exists only as a no-op identity stub (`handles_live_event() -> False`).

---

## Module Architecture

| File | Responsibility |
|------|----------------|
| `__init__.py` | Exports `HuntEngine`, `HalloweenTheme`, `ThanksgivingTheme`, `TurkeySettings`, `load_turkey_settings`, and `load_theme(name, settings)`. |
| `theme.py` | `HuntItem` dataclass (`key`, `name`, `points`, `weight`, `grease_chance`, `emoji`), `HuntTheme` protocol, and `contains_role_ping()`. |
| `halloween.py` | `HalloweenTheme` stub (`handles_live_event() -> False`) so callers can pass either theme safely. |
| `thanksgiving.py` | `TurkeySettings` (2026 MTS defaults, `day_plans()`, `items()`, `items_for_day()`, `item_by_key()`, `validate()`, `apply_turkey_hunt_overrides()`, `load_turkey_settings()`) and `ThanksgivingTheme` (`handles_live_event() -> True`). |
| `schedule.py` | `DayPlan`, `raw_bounds()`, `draw_counts()`, `plan_counts()` (biased draw nudged to `target_total`), `feasible_anchors()`, `place_minutes()`, `build_schedule()`, and `splice_day_schedule()`. |
| `rolls.py` | `choose_item(items, rng, force_key=...)` weighted rarity roll + `slipped(grease_chance, rng)`. |
| `golden_hour.py` | Black Friday Golden Hours (2026-11-27, 3:00–4:00 PM & 7:00–8:00 PM PT): deterministic 5-drop broken-stick/Dirichlet placement (`place_golden_hour_times`, `golden_hour_drop_times`, `GOLDEN_HOUR_WINDOWS`), protected windows, announcement builder, and per-window idempotent state arming/rescheduling (`arm_golden_hour_state`). |
| `book.py` | `HuntBook` (`LockedJsonFile`-backed `data/turkey_hunt.json`, `asyncio.Lock` around `prepare_live()` and `claim()`), `LivePlan` / `PostPlan` / `RecapPlan` / `DeleteRef` / `ClaimResult`, `due_summary()`, `commit_final()` (writes archive & resets live book to closed shell), test drop & test session helpers. |
| `engine.py` | `HuntEngine` thin coordinator: `tick(now, avatar_exists=...)` delegates to `book.prepare_live()` only when `theme.handles_live_event()` is true. |
| `copy.py` | Pure message builders (`kickoff_text`, `golden_hour_text`, `drop_text`, `catch_public`, `catch_dm`, `slip_text`, `leaderboard_text`, `recap_text`, `winner_text`, `format_schedule_summary`, `status_text`), `safe_label()`, `guard_copy()`, and `is_deletable_hunt_message()` (keeps kickoff, Golden Hour announcement, & winner; deletes drops & recaps). |
| `ctl.py` | Local file-inbox protocol under `data/turkey_hunt_ctl/{inbox,processing,results}/` paired with `scripts/turkeyhunt_ctl.py` (`testdrop`, `test_session_start`, `test_session_stop`, `status`, `schedule`). No Discord connection, no `config.json`. |

### Data Flow per Tick

```
TurkeyHunt.turkey_loop (20s)
  ├─ _poll_ctl()   → ctl.claim_pending()  (always runs, even when live switch is off)
  ├─ _poll_tests() → book.expire_tests() / book.poll_test_session()
  └─ if thanksgiving_enabled and not final_done/event_disabled:
       engine.tick(now, avatar_exists)
         └─ book.prepare_live() → LivePlan (kickoff, avatar, posts, recaps, final, deletes)
              └─ TurkeyHunt._execute(plan, now) → Discord API calls + note_*/revert_* persistence
```

---

## 2026 Thanksgiving Schedule & Per-Day Rarity Tables

All clocks are `America/Los_Angeles`. Live drops post **only** to MTS `#general` (`drop_channel_id = 932057681307512924`, resolved strictly by ID).

- **Event timeline:** Kickoff `2026-11-20 05:00` → drops close `2026-11-29 22:00` → Monday winner & cleanup `2026-11-30 10:00`. Daily recaps post at `22:30` (including Sunday Nov 29).
- **Schedule totals:** Raw daily bounds sum to `118–152` (`DOCUMENTED_RAW_TOTAL_BOUND`). `plan_counts()` nudges the biased draw to `target_total = 140` (`DOCUMENTED_TARGET_TOTAL`). Every day with >=2 drops gets an early anchor (`05:00–08:00`), a late anchor (`20:00–late_end`), and at least one cluster gap (`<= 30` min).

### Day Profiles (`TurkeySettings.day_plans()`)

| Day Type | Dates | Count Range (Weights) | Lifetime | Window / `late_end` | `min_gap` / `max_gap` | Last-Slot Guarantee |
|----------|-------|-----------------------|----------|---------------------|-----------------------|---------------------|
| Regular (incl. Sun Nov 22) | Nov 20–25, Nov 28 | `6–10` `(1, 2, 4, 6, 5)` | 45 min | `05:00–22:00` / `22:00` | 20 min / 180 min | None |
| Thanksgiving | `2026-11-26` | `18–22` `(1, 2, 5, 2, 1)` | 30 min | `05:00–22:00` / `22:00` | 20 min / 180 min | `golden` |
| Black Friday | `2026-11-27` | Fixed `50` (not nudged) | 15 min (900s) | `05:00–22:00` / `21:45` | 8 min / 180 min | `golden` |
| Finale Sunday | `2026-11-29` | `8–10` `(2, 5, 3)` | 45 min | `05:00–21:30` / `21:30` | 20 min / 180 min | None |

### Per-Day Rarity Tables (Rolled at Post Time)

`build_schedule()` creates pending time slots **without** rolling item types. `HuntBook._post_due()` calls `settings.items_for_day(day)` when each slot becomes due, applying `guarantee_key` on the day's last slot if that key has not yet appeared on that day:

| Tier (`key`) | Emoji | Points | Slip (`grease_chance`) | Standard Days (`items()`) | Black Friday `2026-11-27` (`items_for_day`) |
|---|---|---|---|---|---|
| Regular (`regular`) | `🦃` | 10 | 10% (`0.10`) | **75%** (`0.75`) | **50%** (`0.50`) |
| Plump (`plump`) | `🍗` | 30 | 0% | **20%** (`0.20`) | **22%** (`0.22`) |
| Doorbuster (`doorbuster`) | `🏷️` | 60 | 0% | — | **15%** (`0.15`) |
| Golden (`golden`) | `✨` | 100 | 0% | **5%** (`0.05`) | **13%** (`0.13`) |

- `TurkeySettings.validate()` requires Black Friday item weights to sum to `1.0` (within `1e-9`) and `doorbuster_key` to be distinct from `regular_key`, `plump_key`, and `guarantee_key`.
- `winner_text()` reports `Doorbuster turkeys caught: N` only when at least one Doorbuster was caught.

### Black Friday Golden Hours (`cogs/hunt/golden_hour.py`)

- **When:** `2026-11-27`, two independent windows in `America/Los_Angeles` — `"1500"` (`15:00–16:00`, seed `202611271517`) and `"1900"` (`19:00–20:00`, seed `202611271921`). Each window drops 5 forced-`golden` turkeys (`100` points, `✨`, no grease) with a dedicated **5-minute** lifetime (`GOLDEN_HOUR_LIFETIME = 300s`) so drops never overlap even if unclaimed.
- **Deterministic broken-stick placement:** Generated by `place_golden_hour_times()` / `golden_hour_drop_times(window)` using Dirichlet/gamma weights on the remaining slack and a per-window `random.Random(window.seed)` — independent of `HuntBook.rng` and `data/turkey_hunt.json`, producing a natural mix of short (~6 min) and long (~25+ min) gaps.
- **Per-window idempotent arming:** Unlike normal slots (written once at schedule build), `HuntBook._prepare()` calls `arm_golden_hour_state()` on `2026-11-27` and arms every still-relevant, not-yet-armed window whose `now < protected_end` (`max(end, last_drop + 5 min)`). State is persisted per window under `state["golden_hours"][window_id]` (`armed`, `announced`, `message`). Conflicting normal pending Black Friday slots are deferred past the protected window (skipping over any other protected window, preserving `min_gap = 8 min`, and staying `<= 21:45`); posted/missed slots and other days are untouched.
- **Priority & announcements:** While `now` is inside either Golden Hour window, any still-`open` normal turkey is closed and queued for deletion (Golden Hour turkeys themselves are never closed), and that window's guarded announcement (`GOLDEN_HOUR_MARKER`, kept by `is_deletable_hunt_message()` and protected in `leftover_deletes()`) posts once to `drop_channel_id` before any due drops (retried per window on send failure; skipped if the bot only comes back after that window's protected end).

---

## Schedule Splicing Safety Rules (`splice_day_schedule`)

`cogs/hunt/schedule.py::splice_day_schedule(state, day, settings, rng=None)` replaces one day's upcoming slots without disturbing the rest of a live hunt book:

1. **Pure & non-destructive:** Returns a `deepcopy` of `state` and **never writes to disk**.
2. **Pending slots only:** Only removes slots matching `slot["day"] == day` **and** `slot["status"] == "pending"`. Already `posted` or `missed` slots on that day stay intact.
3. **Preserves all other state:** All other days' schedules plus `drops`, `scores`, `names`, `catches`, `slips`, `recaps`, `recap_done`, `kickoff_done`, and avatar flags are untouched.
4. **Strict guards:** Raises `ValueError` if `day` has no `DayPlan` or has zero pending slots to replace; raises `RuntimeError` if generated slot count mismatches.
5. **Global drop-ID uniqueness:** Seeds `new_drop_id()` with `_known_drop_ids(state)` across `schedule`, `drops`, and `test_drops`, then re-sorts the merged schedule chronologically by `at`.
6. **Live-file rule:** Always **stop the bot** before reading, splicing, and atomically writing `data/turkey_hunt.json` — never edit `data/turkey_hunt.json` while `turkey_loop` is running.

---

## Avatar Lifecycle & Backup Warning

- At kickoff (when `thanksgiving_enabled` is `true`), `TurkeyHunt.apply_avatar()` snapshots the bot's current global avatar to `data/turkey_hunt_avatar_backup.png`, records `avatar_backup` and `had_global_avatar` in `data/turkey_hunt.json`, and switches the global avatar to `assets/avatars/pilgrim_shepherd.png`.
- At Monday final (`commit_final()` → `revert_avatar()`), the bot restores the original global avatar from `data/turkey_hunt_avatar_backup.png`. Each direction executes at most once (`avatar_apply_attempted` / `avatar_revert_attempted`).
- **CRITICAL WARNING — `data/turkey_hunt_avatar_backup.png`:**
  - `.gitignore` ignores `data/*.json` and `data/*.sqlite3*`, **not** `data/*.png`, so `data/turkey_hunt_avatar_backup.png` will show as untracked in `git status`.
  - **Never stage, commit, inspect, overwrite, or delete `data/turkey_hunt_avatar_backup.png`.** Deleting it breaks Monday's automatic avatar restoration; committing it leaks runtime state into git.
