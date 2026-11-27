"""Black Friday Golden Hour events (2026-11-27, 3:00–4:00 PM & 7:00–8:00 PM PT).

Each Golden Hour drops five forced-golden turkeys at deterministic, non-overlapping
times using a dedicated 5-minute lifetime and a broken-stick / Dirichlet slack
placement seeded per window, independent of ``HuntBook.rng`` and
``data/turkey_hunt.json``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from cogs.hunt.copy import GOLDEN_HOUR_MARKER, golden_hour_text
from cogs.hunt.schedule import _known_drop_ids, new_drop_id

GOLDEN_HOUR_DATE = date(2026, 11, 27)
GOLDEN_HOUR_COUNT = 5
GOLDEN_HOUR_LIFETIME = timedelta(minutes=5)

_DEFAULT_ZONE = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class GoldenHourWindow:
    id: str
    start_clock: time
    end_clock: time
    seed: int
    date: date = GOLDEN_HOUR_DATE


GOLDEN_HOUR_WINDOWS: tuple[GoldenHourWindow, ...] = (
    GoldenHourWindow(
        id="1500",
        start_clock=time(15, 0),
        end_clock=time(16, 0),
        seed=202611271517,
    ),
    GoldenHourWindow(
        id="1900",
        start_clock=time(19, 0),
        end_clock=time(20, 0),
        seed=202611271921,
    ),
)

GOLDEN_HOUR_BY_ID: dict[str, GoldenHourWindow] = {
    window.id: window for window in GOLDEN_HOUR_WINDOWS
}


def default_golden_hours_state() -> dict[str, dict]:
    return {
        window.id: {"armed": False, "announced": False, "message": None}
        for window in GOLDEN_HOUR_WINDOWS
    }


def _resolve_window(window: GoldenHourWindow | str) -> GoldenHourWindow:
    if isinstance(window, GoldenHourWindow):
        return window
    key = str(window)
    if key in GOLDEN_HOUR_BY_ID:
        return GOLDEN_HOUR_BY_ID[key]
    raise KeyError(f"unknown Golden Hour window id: {window!r}")


def _zone(settings=None) -> ZoneInfo:
    if settings is not None and hasattr(settings, "zone"):
        return settings.zone
    return _DEFAULT_ZONE


def place_golden_hour_times(
    day: date,
    start_clock: time,
    end_clock: time,
    zone: ZoneInfo,
    count: int,
    lifetime: timedelta,
    seed: int,
) -> list[datetime]:
    start = datetime.combine(day, start_clock, tzinfo=zone)
    end = datetime.combine(day, end_clock, tzinfo=zone)
    min_gap = int(lifetime.total_seconds())
    total = int((end - start).total_seconds()) - 1  # starts in [start, end)
    slack = total - (count - 1) * min_gap
    rng = random.Random(seed)
    weights = [rng.gammavariate(1.0, 1.0) for _ in range(count + 1)]
    total_w = sum(weights)
    shares = [int(slack * w / total_w) for w in weights]
    remainder = slack - sum(shares)
    order = list(range(count + 1))
    rng.shuffle(order)
    for i in range(remainder):
        shares[order[i % len(order)]] += 1
    times = []
    cursor = start + timedelta(seconds=shares[0])
    times.append(cursor)
    for i in range(1, count):
        cursor = cursor + timedelta(seconds=min_gap + shares[i])
        times.append(cursor)
    return times


def golden_hour_drop_times(window: GoldenHourWindow | str, settings=None) -> list[datetime]:
    """Return 5 deterministic, non-overlapping aware datetimes in ``[start, end)`` PT."""
    win = _resolve_window(window)
    return place_golden_hour_times(
        win.date,
        win.start_clock,
        win.end_clock,
        _zone(settings),
        GOLDEN_HOUR_COUNT,
        GOLDEN_HOUR_LIFETIME,
        win.seed,
    )


def golden_hour_window(window: GoldenHourWindow | str, settings=None) -> tuple[datetime, datetime]:
    """Protected window ``[start, max(end, last_drop + lifetime))`` in local time."""
    win = _resolve_window(window)
    zone = _zone(settings)
    start = datetime.combine(win.date, win.start_clock, tzinfo=zone)
    end = datetime.combine(win.date, win.end_clock, tzinfo=zone)
    times = golden_hour_drop_times(win, settings)
    protected_end = max(end, times[-1] + GOLDEN_HOUR_LIFETIME)
    return start, protected_end


def golden_hour_announcement_text(window: GoldenHourWindow | str | None = None, settings=None) -> str:
    """Guarded public announcement text with no exact drop timestamps."""
    if window is not None:
        _resolve_window(window)
    return golden_hour_text(
        settings,
        count=GOLDEN_HOUR_COUNT,
        lifetime_minutes=int(GOLDEN_HOUR_LIFETIME.total_seconds() // 60),
    )


def build_golden_hour_slots(
    window: GoldenHourWindow | str,
    settings=None,
    *,
    existing_ids: set[str] | None = None,
) -> list[dict]:
    """Build the 5 persistable Golden Hour slot dicts for one window without touching HuntBook.rng."""
    win = _resolve_window(window)
    known = set(existing_ids) if existing_ids is not None else set()
    rng = random.Random(win.seed)
    golden_key = str(getattr(settings, "guarantee_key", "golden")) if settings is not None else "golden"
    life_seconds = int(GOLDEN_HOUR_LIFETIME.total_seconds())
    day_key = win.date.isoformat()
    slots: list[dict] = []
    for moment in golden_hour_drop_times(win, settings):
        slots.append(
            {
                "id": new_drop_id(rng, known),
                "at": moment.isoformat(),
                "day": day_key,
                "lifetime_seconds": life_seconds,
                "status": "pending",
                "guarantee_key": golden_key,
                "golden_hour": True,
                "golden_hour_id": win.id,
            }
        )
    return slots


def _ceil_minute(moment: datetime) -> datetime:
    if moment.second == 0 and moment.microsecond == 0:
        return moment
    return moment.replace(second=0, microsecond=0) + timedelta(minutes=1)


def _slot_sort_key(slot: object) -> tuple[float, str]:
    if not isinstance(slot, dict):
        return (0.0, "")
    raw = str(slot.get("at") or "")
    try:
        return (datetime.fromisoformat(raw).astimezone(timezone.utc).timestamp(), raw)
    except ValueError:
        return (0.0, raw)


def _window_has_slots(schedule: list[dict], window: GoldenHourWindow) -> bool:
    for slot in schedule:
        if not isinstance(slot, dict) or not slot.get("golden_hour"):
            continue
        slot_wid = slot.get("golden_hour_id")
        if slot_wid == window.id:
            return True
        if slot_wid is None and window.id == GOLDEN_HOUR_WINDOWS[0].id:
            return True
    return False


def _defer_conflicting_normal_slots(
    schedule: list[dict],
    settings,
    target_day: date,
    gh_start: datetime,
    protected_end: datetime,
    blocked_windows: list[tuple[datetime, datetime]],
) -> None:
    zone = _zone(settings)
    day_key = target_day.isoformat()
    min_gap = getattr(settings, "black_friday_min_gap", timedelta(minutes=8))
    late_end_clock = getattr(settings, "black_friday_late_end", time(21, 45))
    late_end_dt = datetime.combine(target_day, late_end_clock, tzinfo=zone)
    sorted_blocked = sorted(
        ((b_start.astimezone(zone), b_end.astimezone(zone)) for b_start, b_end in blocked_windows),
        key=lambda pair: pair[0],
    )

    def _advance_out_of_blocked(moment: datetime) -> datetime:
        current = moment
        for b_start, b_end in sorted_blocked:
            if b_start <= current < b_end:
                current = _ceil_minute(b_end)
        return current

    def _retreat_out_of_blocked(moment: datetime) -> datetime:
        current = moment
        for b_start, b_end in reversed(sorted_blocked):
            if b_start <= current < b_end:
                current = b_start - timedelta(minutes=1)
        return current

    pack_start = _advance_out_of_blocked(_ceil_minute(protected_end.astimezone(zone)))

    normal_pending: list[tuple[dict, datetime, timedelta]] = []
    for slot in schedule:
        if (
            not isinstance(slot, dict)
            or str(slot.get("day")) != day_key
            or slot.get("status") != "pending"
            or slot.get("golden_hour")
        ):
            continue
        try:
            at = datetime.fromisoformat(str(slot["at"])).astimezone(zone)
            life = timedelta(seconds=int(slot["lifetime_seconds"]))
        except (KeyError, TypeError, ValueError):
            continue
        normal_pending.append((slot, at, life))

    normal_pending.sort(key=lambda row: row[1])
    conflicting: list[tuple[dict, datetime]] = []
    after: list[tuple[dict, datetime]] = []
    for slot, at, life in normal_pending:
        if at < protected_end and at + life > gh_start:
            conflicting.append((slot, at))
        elif at >= protected_end:
            after.append((slot, at))

    if not conflicting:
        return

    to_place = conflicting + after
    placed: list[datetime] = []
    cursor = pack_start
    for index, (_slot, orig_at) in enumerate(to_place):
        chosen = cursor if index < len(conflicting) else (orig_at if orig_at >= cursor else cursor)
        chosen = _advance_out_of_blocked(chosen)
        placed.append(chosen)
        cursor = _advance_out_of_blocked(chosen + min_gap)

    if placed[-1] > late_end_dt:
        placed[-1] = _retreat_out_of_blocked(late_end_dt)
        for index in range(len(placed) - 2, -1, -1):
            latest = _retreat_out_of_blocked(placed[index + 1] - min_gap)
            if placed[index] > latest:
                placed[index] = latest
        if placed[0] < pack_start:
            span = max(0, int((late_end_dt - pack_start).total_seconds()))
            count = len(placed)
            if count == 1:
                placed[0] = min(pack_start, late_end_dt)
            else:
                step = span / (count - 1)
                placed = [
                    _advance_out_of_blocked(pack_start + timedelta(seconds=int(round(i * step))))
                    for i in range(count)
                ]
                placed[-1] = min(placed[-1], late_end_dt)

    for (slot, _orig_at), new_at in zip(to_place, placed):
        slot["at"] = new_at.isoformat()


def arm_golden_hour_state(state: dict, settings, now: datetime) -> bool:
    """Idempotently inject Golden Hour slots and defer conflicting normal Black Friday slots.

    Arms every still-relevant, not-yet-armed window in one call. Pure state mutation
    with no file I/O. Returns ``True`` when any window was armed.
    """
    zone = _zone(settings)
    local_day = now.astimezone(zone).date()
    now_utc = now.astimezone(timezone.utc)

    gh_map = state.setdefault("golden_hours", default_golden_hours_state())
    if not isinstance(gh_map, dict):
        gh_map = default_golden_hours_state()
        state["golden_hours"] = gh_map

    window_bounds = {
        window.id: golden_hour_window(window, settings)
        for window in GOLDEN_HOUR_WINDOWS
    }

    to_arm: list[GoldenHourWindow] = []
    for window in GOLDEN_HOUR_WINDOWS:
        entry = gh_map.setdefault(window.id, {"armed": False, "announced": False, "message": None})
        if entry.get("armed"):
            continue
        if local_day != window.date:
            continue
        _gh_start, protected_end = window_bounds[window.id]
        if now_utc >= protected_end.astimezone(timezone.utc):
            continue
        to_arm.append(window)

    if not to_arm:
        return False

    schedule = state.setdefault("schedule", [])
    blocked_windows = [
        window_bounds[window.id]
        for window in GOLDEN_HOUR_WINDOWS
        if window.date == local_day
        and (
            bool((gh_map.get(window.id) or {}).get("armed"))
            or now_utc < window_bounds[window.id][1].astimezone(timezone.utc)
        )
    ]

    for window in to_arm:
        gh_start, protected_end = window_bounds[window.id]
        if not _window_has_slots(schedule, window):
            _defer_conflicting_normal_slots(
                schedule,
                settings,
                window.date,
                gh_start,
                protected_end,
                blocked_windows,
            )
            gh_slots = build_golden_hour_slots(
                window,
                settings,
                existing_ids=_known_drop_ids(state),
            )
            schedule.extend(gh_slots)
        gh_map[window.id]["armed"] = True

    schedule.sort(key=_slot_sort_key)
    return True


__all__ = [
    "GOLDEN_HOUR_BY_ID",
    "GOLDEN_HOUR_COUNT",
    "GOLDEN_HOUR_DATE",
    "GOLDEN_HOUR_LIFETIME",
    "GOLDEN_HOUR_MARKER",
    "GOLDEN_HOUR_WINDOWS",
    "GoldenHourWindow",
    "arm_golden_hour_state",
    "build_golden_hour_slots",
    "default_golden_hours_state",
    "golden_hour_announcement_text",
    "golden_hour_drop_times",
    "golden_hour_window",
    "place_golden_hour_times",
]
