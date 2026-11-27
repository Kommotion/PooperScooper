"""Black Friday Golden Hour (3 PM & 7 PM PT) unit tests. Offline, fake clocks, temp files only."""

from __future__ import annotations

import asyncio
import random
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord
import pytest

from cogs.hunt.book import (
    GoldenHourAnnouncementPlan,
    HuntBook,
    LivePlan,
    due_summary,
    normalize_state,
    parse_dt,
)
from cogs.hunt.copy import GOLDEN_HOUR_MARKER, is_deletable_hunt_message
from cogs.hunt.golden_hour import (
    GOLDEN_HOUR_BY_ID,
    GOLDEN_HOUR_COUNT,
    GOLDEN_HOUR_DATE,
    GOLDEN_HOUR_LIFETIME,
    GOLDEN_HOUR_WINDOWS,
    arm_golden_hour_state,
    golden_hour_announcement_text,
    golden_hour_drop_times,
    golden_hour_window,
)
from cogs.hunt.thanksgiving import TurkeySettings
from cogs.hunt.theme import contains_role_ping
from cogs.turkeyhunt import TurkeyHunt

PT = ZoneInfo("America/Los_Angeles")

EXPECTED_1500 = [
    datetime(2026, 11, 27, 15, 1, 9, tzinfo=PT),
    datetime(2026, 11, 27, 15, 10, 5, tzinfo=PT),
    datetime(2026, 11, 27, 15, 35, 4, tzinfo=PT),
    datetime(2026, 11, 27, 15, 49, 27, tzinfo=PT),
    datetime(2026, 11, 27, 15, 55, 52, tzinfo=PT),
]

EXPECTED_1900 = [
    datetime(2026, 11, 27, 19, 2, 55, tzinfo=PT),
    datetime(2026, 11, 27, 19, 8, 59, tzinfo=PT),
    datetime(2026, 11, 27, 19, 37, 22, tzinfo=PT),
    datetime(2026, 11, 27, 19, 48, 17, tzinfo=PT),
    datetime(2026, 11, 27, 19, 58, 19, tzinfo=PT),
]


class _HTTPResponse:
    status = 500
    reason = "Boom"


class ScriptedRng(random.Random):
    def __init__(self, values: list[float]):
        super().__init__(0)
        self._values = list(values)
        self._index = 0

    def random(self) -> float:
        if self._index >= len(self._values):
            return 0.99
        value = self._values[self._index]
        self._index += 1
        return float(value)


class FakeBot:
    def __init__(self):
        self.dynamic_items: list = []
        self.channels: dict = {}
        self.tree = SimpleNamespace(sync=AsyncMock(return_value=[]))
        self.owner_ids: set[int] = set()
        self.user = SimpleNamespace(id=4242, avatar=None, edit=AsyncMock())

    def add_dynamic_items(self, *items):
        self.dynamic_items.extend(items)

    def remove_dynamic_items(self, *items):
        for item in items:
            if item in self.dynamic_items:
                self.dynamic_items.remove(item)

    async def wait_until_ready(self):
        return None

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id):
        channel = self.channels.get(channel_id)
        if channel is None:
            raise discord.NotFound(_HTTPResponse(), "missing")
        return channel

    def get_cog(self, name):
        return getattr(self, "_cog", None) if name == "TurkeyHunt" else None


class HuntChannel(discord.TextChannel):
    def __init__(self, channel_id: int, name: str, guild_id: int | None):
        self.id = channel_id
        self.name = name
        self.guild = None if guild_id is None else SimpleNamespace(id=guild_id)
        self.speaker = SimpleNamespace(id=1)
        self.messages: dict[int, SimpleNamespace] = {}
        self.sent: list[dict] = []
        self.deleted_ids: list[int] = []
        self.fail_send = False
        self._seq = 1000

    async def send(self, content=None, **kwargs):
        if self.fail_send:
            raise discord.HTTPException(_HTTPResponse(), "send failed")
        self._seq += 1
        mid = self._seq
        text = content or ""
        view = kwargs.get("view")
        if view is not None:
            extra = []
            for item in view.walk_children():
                bit = getattr(item, "content", None)
                if isinstance(bit, str):
                    extra.append(bit)
            if extra:
                text = (text + "\n" + "\n".join(extra)).strip()
        return self._store(mid, text, self.speaker, kwargs)

    def _store(self, message_id: int, content: str, author, kwargs: dict) -> SimpleNamespace:
        channel = self

        async def delete():
            channel.messages.pop(message_id, None)
            channel.deleted_ids.append(message_id)

        message = SimpleNamespace(id=message_id, content=content, author=author, delete=delete, components=[])
        self.messages[message_id] = message
        self.sent.append({"id": message_id, "content": content, "kwargs": kwargs})
        return message

    async def fetch_message(self, message_id):
        message = self.messages.get(int(message_id))
        if message is None:
            raise discord.NotFound(_HTTPResponse(), "missing")
        return message


def _slot(
    when: datetime,
    drop_id: str,
    *,
    lifetime_min: int = 15,
    status: str = "pending",
    guarantee: str | None = None,
) -> dict:
    return {
        "id": drop_id,
        "at": when.isoformat(),
        "day": when.astimezone(PT).date().isoformat(),
        "lifetime_seconds": lifetime_min * 60,
        "status": status,
        "guarantee_key": guarantee,
    }


def _book(tmp_path: Path, *, rng: random.Random | None = None, settings: TurkeySettings | None = None) -> HuntBook:
    settings = settings or TurkeySettings()
    tmp_path.mkdir(parents=True, exist_ok=True)
    return HuntBook(
        settings,
        tmp_path / "turkey_hunt.json",
        rng=rng or random.Random(0),
        archive_path=tmp_path / "turkey_hunt_archive_2026.json",
    )


def _cog(
    tmp_path: Path,
    *,
    enabled: bool = True,
    rng: random.Random | None = None,
    settings: TurkeySettings | None = None,
    path: Path | None = None,
) -> tuple[TurkeyHunt, FakeBot, HuntChannel]:
    bot = FakeBot()
    state_path = path or (tmp_path / "turkey_hunt.json")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    cog = TurkeyHunt(
        bot,
        path=state_path,
        settings=settings or TurkeySettings(),
        rng=rng or random.Random(0),
        enabled=enabled,
        clock=lambda: datetime(2026, 11, 27, 13, 30, tzinfo=PT),
        ctl_dir=tmp_path / "turkey_hunt_ctl",
    )
    bot._cog = cog
    channel = HuntChannel(cog.settings.drop_channel_id, "general", cog.settings.guild_id)
    channel.speaker = bot.user
    bot.channels[channel.id] = channel
    cog.book.state["schedule_built"] = True
    cog.book.state["kickoff_done"] = True
    cog.book.state["avatar_apply_attempted"] = True
    for day in cog.settings.event_dates():
        if day < GOLDEN_HOUR_DATE:
            cog.book.state["recap_done"][day.isoformat()] = True
    return cog, bot, channel


def test_both_windows_drop_times_are_locked_spaced_varied_and_isolated():
    assert [w.id for w in GOLDEN_HOUR_WINDOWS] == ["1500", "1900"]
    assert GOLDEN_HOUR_COUNT == 5
    assert GOLDEN_HOUR_LIFETIME == timedelta(minutes=5)

    state_before = random.getstate()
    random.seed(999999)
    t1500_a = golden_hour_drop_times("1500")
    t1900_a = golden_hour_drop_times("1900")
    random.seed(123456)
    t1500_b = golden_hour_drop_times(GOLDEN_HOUR_BY_ID["1500"], TurkeySettings())
    t1900_b = golden_hour_drop_times(GOLDEN_HOUR_BY_ID["1900"], TurkeySettings())
    random.setstate(state_before)

    assert t1500_a == t1500_b == EXPECTED_1500
    assert t1900_a == t1900_b == EXPECTED_1900

    for window, times in ((GOLDEN_HOUR_BY_ID["1500"], t1500_a), (GOLDEN_HOUR_BY_ID["1900"], t1900_a)):
        assert len(times) == 5
        start = datetime.combine(window.date, window.start_clock, tzinfo=PT)
        end = datetime.combine(window.date, window.end_clock, tzinfo=PT)
        for moment in times:
            assert moment.tzinfo is not None
            assert moment.astimezone(PT).date() == GOLDEN_HOUR_DATE == date(2026, 11, 27)
            assert start <= moment < end
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        assert all(gap >= GOLDEN_HOUR_LIFETIME for gap in gaps)
        assert min(gaps) <= timedelta(minutes=9)
        assert max(gaps) >= timedelta(minutes=15)

    # The two windows must not share the same five minute:second patterns.
    pattern_1500 = [(m.minute, m.second) for m in t1500_a]
    pattern_1900 = [(m.minute, m.second) for m in t1900_a]
    assert pattern_1500 != pattern_1900


def test_announcement_copy_is_guarded_non_deletable_says_5_minutes_and_leaks_no_times():
    text_1500 = golden_hour_announcement_text("1500")
    text_1900 = golden_hour_announcement_text("1900")
    assert text_1500 == text_1900 == golden_hour_announcement_text()

    assert GOLDEN_HOUR_MARKER in text_1500
    assert not contains_role_ping(text_1500)
    assert "@everyone" not in text_1500
    assert "@here" not in text_1500
    assert not is_deletable_hunt_message(text_1500)
    assert "5" in text_1500
    assert "100" in text_1500
    assert "5 minutes" in text_1500
    assert "10 minutes" not in text_1500
    assert not re.search(r"\b\d{1,2}:\d{2}\b", text_1500)
    for moment in [*golden_hour_drop_times("1500"), *golden_hour_drop_times("1900")]:
        local = moment.astimezone(PT)
        hour12 = local.hour % 12 or 12
        assert f"{hour12}:{local.minute:02d}" not in text_1500
        assert f"{local.hour:02d}:{local.minute:02d}" not in text_1500


def test_3pm_and_7pm_announcement_lifecycle_between_hours_and_retry(tmp_path):
    cog, _bot, channel = _cog(tmp_path)
    cog.book.state["schedule"] = []

    # Before 15:00: arms both windows, no announcement, no golden drops posted.
    asyncio.run(cog.tick(datetime(2026, 11, 27, 13, 30, tzinfo=PT)))
    assert channel.sent == []
    assert cog.book.state["golden_hours"]["1500"]["armed"] is True
    assert cog.book.state["golden_hours"]["1900"]["armed"] is True
    assert cog.book.state["golden_hours"]["1500"]["announced"] is False
    assert cog.book.state["golden_hours"]["1900"]["announced"] is False

    # Send failure at 15:00 undoes 1500 only so the next tick retries.
    channel.fail_send = True
    asyncio.run(cog.tick(datetime(2026, 11, 27, 15, 0, tzinfo=PT)))
    assert channel.sent == []
    assert cog.book.state["golden_hours"]["1500"]["announced"] is False
    assert cog.book.state["golden_hours"]["1900"]["announced"] is False

    # Retry at 15:00:20 succeeds once to drop_channel_id; 1900 still untouched.
    channel.fail_send = False
    asyncio.run(cog.tick(datetime(2026, 11, 27, 15, 0, 20, tzinfo=PT)))
    assert len(channel.sent) == 1
    assert GOLDEN_HOUR_MARKER in channel.sent[0]["content"]
    assert cog.book.state["golden_hours"]["1500"]["announced"] is True
    assert cog.book.state["golden_hours"]["1500"]["message"]["channel_id"] == cog.settings.drop_channel_id
    assert cog.book.state["golden_hours"]["1900"]["announced"] is False
    assert cog.book.state["golden_hours"]["1900"]["message"] is None

    # A second tick shortly after does not re-announce 3 PM.
    asyncio.run(cog.tick(datetime(2026, 11, 27, 15, 0, 25, tzinfo=PT)))
    assert len(channel.sent) == 1

    # Between hours (17:00): does not announce either window, does not post 7 PM goldens early.
    asyncio.run(cog.tick(datetime(2026, 11, 27, 17, 0, tzinfo=PT)))
    assert len(channel.sent) == 1
    assert cog.book.state["golden_hours"]["1900"]["announced"] is False
    slots_1900 = [s for s in cog.book.state["schedule"] if s.get("golden_hour_id") == "1900"]
    assert all(s["status"] == "pending" for s in slots_1900)

    # At 19:00: announces 7 PM once even though 3 PM already announced; does not re-announce 3 PM.
    asyncio.run(cog.tick(datetime(2026, 11, 27, 19, 0, tzinfo=PT)))
    assert len(channel.sent) == 2
    assert GOLDEN_HOUR_MARKER in channel.sent[1]["content"]
    assert cog.book.state["golden_hours"]["1900"]["announced"] is True
    assert cog.book.state["golden_hours"]["1900"]["message"]["channel_id"] == cog.settings.drop_channel_id
    assert cog.book.state["golden_hours"]["1500"]["announced"] is True

    # Another tick at 19:00:20 does not re-announce 7 PM.
    asyncio.run(cog.tick(datetime(2026, 11, 27, 19, 0, 20, tzinfo=PT)))
    assert len(channel.sent) == 2


def test_late_5pm_arming_skips_ended_3pm_and_arms_7pm(tmp_path):
    cog, _bot, channel = _cog(tmp_path)
    cog.book.state["schedule"] = []

    asyncio.run(cog.tick(datetime(2026, 11, 27, 17, 0, tzinfo=PT)))
    assert channel.sent == []
    assert cog.book.state["golden_hours"]["1500"]["armed"] is False
    assert cog.book.state["golden_hours"]["1500"]["announced"] is False
    assert cog.book.state["golden_hours"]["1900"]["armed"] is True
    assert cog.book.state["golden_hours"]["1900"]["announced"] is False
    gh_slots = [s for s in cog.book.state["schedule"] if s.get("golden_hour")]
    assert len(gh_slots) == 5
    assert all(s["golden_hour_id"] == "1900" for s in gh_slots)


def test_announcement_posts_before_drop_when_due_on_same_tick(tmp_path):
    for wid in ("1500", "1900"):
        cog, _bot, channel = _cog(tmp_path / wid)
        cog.book.state["schedule"] = []
        first_drop_at = golden_hour_drop_times(wid)[0]
        asyncio.run(cog.tick(first_drop_at))
        assert len(channel.sent) == 2
        assert GOLDEN_HOUR_MARKER in channel.sent[0]["content"]
        assert "Golden turkey" in channel.sent[1]["content"]


@pytest.mark.parametrize("window_id", ["1500", "1900"])
def test_mid_hour_restart_for_each_window(tmp_path, window_id):
    times = golden_hour_drop_times(window_id)
    other_id = "1900" if window_id == "1500" else "1500"
    cog1, _bot1, chan1 = _cog(tmp_path)
    cog1.book.state["schedule"] = []
    # Arm both windows early so both sets of slots exist.
    asyncio.run(cog1.tick(datetime(2026, 11, 27, 13, 30, tzinfo=PT)))
    if window_id == "1900":
        # Simulate 3 PM having already announced earlier.
        cog1.book.state["golden_hours"]["1500"]["announced"] = True
        cog1.book.state["golden_hours"]["1500"]["message"] = {"channel_id": chan1.id, "message_id": 5001}
        cog1.book.save()

    # Announce and post drop 0 of this window.
    asyncio.run(cog1.tick(times[0] + timedelta(seconds=5)))
    assert len(chan1.sent) == 2
    assert cog1.book.state["golden_hours"][window_id]["announced"] is True

    # Restart with a fresh cog pointing at the same temp file.
    cog2, _bot2, chan2 = _cog(tmp_path)
    assert cog2.book.state["golden_hours"][window_id]["armed"] is True
    assert cog2.book.state["golden_hours"][window_id]["announced"] is True
    assert cog2.book.state["golden_hours"][window_id]["message"] is not None
    assert cog2.book.state["golden_hours"][other_id]["armed"] is True

    # Jump past drop 1's 5-min lifetime into drop 2's lifetime.
    assert times[1] + GOLDEN_HOUR_LIFETIME <= times[2]
    asyncio.run(cog2.tick(times[2] + timedelta(seconds=5)))

    # No second announcement, no re-drop of drop 0, drop 1 missed, drop 2 posted.
    assert len(chan2.sent) == 1
    assert "Golden turkey" in chan2.sent[0]["content"]
    win_slots = [s for s in cog2.book.state["schedule"] if s.get("golden_hour_id") == window_id]
    assert [s["status"] for s in win_slots] == ["posted", "missed", "posted", "pending", "pending"]
    if window_id == "1900":
        assert cog2.book.state["golden_hours"]["1500"]["announced"] is True
        assert cog2.book.state["golden_hours"]["1500"]["message"]["message_id"] == 5001
    else:
        assert cog2.book.state["golden_hours"]["1900"]["announced"] is False
        other_slots = [s for s in cog2.book.state["schedule"] if s.get("golden_hour_id") == "1900"]
        assert [s["status"] for s in other_slots] == ["pending"] * 5


def test_all_ten_drops_post_as_golden_with_5min_lifetime_and_no_overlap(tmp_path):
    all_times = [
        *((("1500", index, t) for index, t in enumerate(golden_hour_drop_times("1500")))),
        *((("1900", index, t) for index, t in enumerate(golden_hour_drop_times("1900")))),
    ]
    # ScriptedRng always returns 0.0 (would roll Regular if not forced).
    book = _book(tmp_path, rng=ScriptedRng([0.0] * 30))
    book.state["schedule_built"] = True
    book.state["kickoff_done"] = True
    book.state["avatar_apply_attempted"] = True
    # Seed an earlier Black Friday golden so appeared["2026-11-27"] already has "golden".
    book.state["drops"]["earlyg01"] = {
        "id": "earlyg01",
        "channel_id": book.settings.drop_channel_id,
        "message_id": 500,
        "type_key": "golden",
        "name": "Golden",
        "emoji": "✨",
        "points": 100,
        "grease_chance": 0.0,
        "posted_at": datetime(2026, 11, 27, 10, 0, tzinfo=PT).isoformat(),
        "scheduled_at": datetime(2026, 11, 27, 10, 0, tzinfo=PT).isoformat(),
        "expires_at": datetime(2026, 11, 27, 10, 15, tzinfo=PT).isoformat(),
        "status": "caught",
        "caught_by": 123,
        "day": "2026-11-27",
        "test": False,
    }
    book.state["schedule"] = []

    posted_keys: list[str] = []
    for wid, index, moment in all_times:
        plan = asyncio.run(book.prepare_live(moment, avatar_exists=False))
        assert len(plan.posts) == 1
        post = plan.posts[0]
        posted_keys.append(post.item_key)
        drop = book.state["drops"][post.drop_id]
        assert (drop["type_key"], drop["name"], drop["emoji"], drop["points"], drop["grease_chance"]) == (
            "golden",
            "Golden",
            "✨",
            100,
            0.0,
        )
        assert drop["golden_hour"] is True
        assert drop["golden_hour_id"] == wid
        assert parse_dt(drop["expires_at"]) - parse_dt(drop["scheduled_at"]) == GOLDEN_HOUR_LIFETIME
        open_gh = [d for d in book.state["drops"].values() if d.get("golden_hour") and d.get("status") == "open"]
        assert len(open_gh) == 1
        assert open_gh[0]["id"] == post.drop_id
        if index == 0:
            assert [a.window_id for a in plan.golden_hour_announcements] == [wid]
        else:
            assert plan.golden_hour_announcements == []

    assert posted_keys == ["golden"] * 10


def test_realistic_two_window_deferral_preserves_gaps_windows_and_late_end(tmp_path):
    settings = TurkeySettings()
    book = _book(tmp_path, settings=settings)
    book.state["schedule_built"] = True
    book.state["kickoff_done"] = True
    book.state["avatar_apply_attempted"] = True

    realistic_minutes = [
        (15, 0), (15, 23), (15, 39), (15, 56),
        (16, 21), (16, 36), (16, 52), (17, 8), (17, 27), (17, 48),
        (18, 6), (18, 28), (18, 45),
        (19, 1), (19, 17), (19, 36), (19, 51),
        (20, 5), (20, 24), (20, 40),
    ]
    normal_slots = [
        _slot(
            datetime(2026, 11, 27, h, m, tzinfo=PT),
            f"bf{h:02d}{m:02d}00",
            lifetime_min=15,
            guarantee="golden" if (h, m) == (20, 40) else None,
        )
        for h, m in realistic_minutes
    ]
    posted_slot = _slot(datetime(2026, 11, 27, 13, 0, tzinfo=PT), "bf130000", status="posted")
    missed_slot = _slot(datetime(2026, 11, 27, 12, 0, tzinfo=PT), "bf120000", status="missed")
    other_day = _slot(datetime(2026, 11, 28, 15, 0, tzinfo=PT), "sat15000", lifetime_min=45)

    book.state["schedule"] = [missed_slot, posted_slot, *normal_slots, other_day]
    asyncio.run(book.prepare_live(datetime(2026, 11, 27, 13, 30, tzinfo=PT), avatar_exists=False))

    by_id = {slot["id"]: slot for slot in book.state["schedule"]}
    s1500, e1500 = golden_hour_window("1500", settings)
    s1900, e1900 = golden_hour_window("1900", settings)
    late_end = datetime(2026, 11, 27, 21, 45, tzinfo=PT)

    # Untouched slots remain intact.
    assert by_id["bf130000"]["status"] == "posted"
    assert by_id["bf120000"]["status"] == "missed"
    assert parse_dt(by_id["sat15000"]["at"]) == datetime(2026, 11, 28, 15, 0, tzinfo=PT)

    # 10 golden slots exist: 5 in each window.
    gh_1500 = [s for s in book.state["schedule"] if s.get("golden_hour_id") == "1500"]
    gh_1900 = [s for s in book.state["schedule"] if s.get("golden_hour_id") == "1900"]
    assert len(gh_1500) == 5
    assert len(gh_1900) == 5

    # The four 3 PM-hour slots moved after 3 PM protected end and before 19:00.
    for sid in ("bf150000", "bf152300", "bf153900", "bf155600"):
        at = parse_dt(by_id[sid]["at"])
        assert by_id[sid]["status"] == "pending"
        assert e1500 <= at < s1900

    # The four 7 PM-hour slots moved after 7 PM protected end and <= 21:45.
    for sid in ("bf190100", "bf191700", "bf193600", "bf195100"):
        at = parse_dt(by_id[sid]["at"])
        assert by_id[sid]["status"] == "pending"
        assert e1900 <= at <= late_end

    # Every normal pending Friday slot is outside both protected windows, <= 21:45, and keeps min_gap.
    normal_friday = sorted(
        (
            parse_dt(s["at"])
            for s in book.state["schedule"]
            if s.get("day") == "2026-11-27" and s.get("status") == "pending" and not s.get("golden_hour")
        )
    )
    assert len(normal_friday) == len(realistic_minutes)
    for at in normal_friday:
        assert not (s1500 <= at < e1500)
        assert not (s1900 <= at < e1900)
        assert at <= late_end
    for earlier, later in zip(normal_friday, normal_friday[1:]):
        assert later - earlier >= settings.black_friday_min_gap

    # Last normal slot keeps its golden guarantee_key.
    assert by_id["bf204000"]["guarantee_key"] == "golden"


def test_open_normal_turkeys_closed_at_both_hours_without_closing_goldens(tmp_path):
    cog, _bot, channel = _cog(tmp_path)
    cog.book.state["schedule"] = []

    # 3 PM: open normal turkey at 14:52 (expires 15:07) is closed and deleted; first 3 PM golden posts.
    msg_15 = asyncio.run(
        channel.send("TURKEY HUNT\nA turkey waddled into the channel.\n🦃 Regular turkey — 10 points.")
    )
    cog.book.state["drops"]["open1452"] = {
        "id": "open1452",
        "channel_id": channel.id,
        "message_id": msg_15.id,
        "type_key": "regular",
        "name": "Regular",
        "emoji": "🦃",
        "points": 10,
        "grease_chance": 0.10,
        "posted_at": datetime(2026, 11, 27, 14, 52, tzinfo=PT).isoformat(),
        "scheduled_at": datetime(2026, 11, 27, 14, 52, tzinfo=PT).isoformat(),
        "expires_at": datetime(2026, 11, 27, 15, 7, tzinfo=PT).isoformat(),
        "status": "open",
        "caught_by": None,
        "day": "2026-11-27",
        "test": False,
    }
    first_1500 = golden_hour_drop_times("1500")[0]
    asyncio.run(cog.tick(first_1500))
    assert cog.book.state["drops"]["open1452"]["status"] == "closed"
    assert msg_15.id in channel.deleted_ids
    open_1500_gh = [
        d for d in cog.book.state["drops"].values() if d.get("golden_hour_id") == "1500" and d.get("status") == "open"
    ]
    assert len(open_1500_gh) == 1

    # 7 PM: open normal turkey at 18:52 (expires 19:07) is closed; expired 3 PM golden expires cleanly;
    # first 7 PM golden posts and stays open on a subsequent tick inside 7 PM.
    msg_19 = asyncio.run(
        channel.send("TURKEY HUNT\nA turkey waddled into the channel.\n🦃 Regular turkey — 10 points.")
    )
    cog.book.state["drops"]["open1852"] = {
        "id": "open1852",
        "channel_id": channel.id,
        "message_id": msg_19.id,
        "type_key": "regular",
        "name": "Regular",
        "emoji": "🦃",
        "points": 10,
        "grease_chance": 0.10,
        "posted_at": datetime(2026, 11, 27, 18, 52, tzinfo=PT).isoformat(),
        "scheduled_at": datetime(2026, 11, 27, 18, 52, tzinfo=PT).isoformat(),
        "expires_at": datetime(2026, 11, 27, 19, 7, tzinfo=PT).isoformat(),
        "status": "open",
        "caught_by": None,
        "day": "2026-11-27",
        "test": False,
    }
    first_1900 = golden_hour_drop_times("1900")[0]
    asyncio.run(cog.tick(first_1900))
    assert cog.book.state["drops"]["open1852"]["status"] == "closed"
    assert msg_19.id in channel.deleted_ids
    # Earlier 3 PM golden is now expired (not blocking 7 PM).
    assert cog.book.state["drops"][open_1500_gh[0]["id"]]["status"] == "expired"
    open_1900_gh = [
        d for d in cog.book.state["drops"].values() if d.get("golden_hour_id") == "1900" and d.get("status") == "open"
    ]
    assert len(open_1900_gh) == 1

    # A follow-up tick 30 seconds later must NOT close the still-open 7 PM golden.
    asyncio.run(cog.tick(first_1900 + timedelta(seconds=30)))
    assert cog.book.state["drops"][open_1900_gh[0]["id"]]["status"] == "open"


def test_arming_idempotency_persistence_leftover_protection_and_legacy_migration(tmp_path):
    book = _book(tmp_path)
    book.state["schedule_built"] = True
    book.state["kickoff_done"] = True
    book.state["avatar_apply_attempted"] = True
    book.state["schedule"] = [
        _slot(datetime(2026, 11, 27, 15, 10, tzinfo=PT), "bf151000"),
        _slot(datetime(2026, 11, 27, 19, 10, tzinfo=PT), "bf191000"),
    ]

    asyncio.run(book.prepare_live(datetime(2026, 11, 27, 13, 0, tzinfo=PT), avatar_exists=False))
    asyncio.run(book.prepare_live(datetime(2026, 11, 27, 13, 5, tzinfo=PT), avatar_exists=False))

    gh_slots = [s for s in book.state["schedule"] if s.get("golden_hour")]
    assert len(gh_slots) == 10
    assert book.state["golden_hours"]["1500"]["armed"] is True
    assert book.state["golden_hours"]["1900"]["armed"] is True

    # Announce both windows and note their message IDs.
    asyncio.run(book.prepare_live(datetime(2026, 11, 27, 15, 0, tzinfo=PT), avatar_exists=False))
    book.note_golden_hour("1500", book.settings.drop_channel_id, 7771)
    asyncio.run(book.prepare_live(datetime(2026, 11, 27, 19, 0, tzinfo=PT), avatar_exists=False))
    book.note_golden_hour("1900", book.settings.drop_channel_id, 7772)

    reloaded = _book(tmp_path)
    assert reloaded.state["golden_hours"]["1500"] == {
        "armed": True,
        "announced": True,
        "message": {"channel_id": book.settings.drop_channel_id, "message_id": 7771},
    }
    assert reloaded.state["golden_hours"]["1900"] == {
        "armed": True,
        "announced": True,
        "message": {"channel_id": book.settings.drop_channel_id, "message_id": 7772},
    }
    reloaded_gh = [s for s in reloaded.state["schedule"] if s.get("golden_hour")]
    assert len(reloaded_gh) == 10
    assert [s["id"] for s in reloaded_gh] == [s["id"] for s in gh_slots]

    # Both announcement message IDs are protected in leftover_deletes().
    reloaded.state["recaps"]["2026-11-27"] = {"channel_id": book.settings.drop_channel_id, "message_id": 7771}
    reloaded.state["recaps"]["2026-11-28"] = {"channel_id": book.settings.drop_channel_id, "message_id": 7772}
    reloaded.state["recaps"]["2026-11-29"] = {"channel_id": book.settings.drop_channel_id, "message_id": 8888}
    delete_ids = {ref.message_id for ref in reloaded.leftover_deletes()}
    assert 7771 not in delete_ids
    assert 7772 not in delete_ids
    assert 8888 in delete_ids

    # Legacy flat keys migrate cleanly into golden_hours["1500"].
    migrated = normalize_state(
        {
            "golden_hour_armed": True,
            "golden_hour_announced": True,
            "golden_hour_message": {"channel_id": 123, "message_id": 456},
        }
    )
    assert migrated["golden_hours"]["1500"] == {
        "armed": True,
        "announced": True,
        "message": {"channel_id": 123, "message_id": 456},
    }
    assert migrated["golden_hours"]["1900"] == {"armed": False, "announced": False, "message": None}


def test_no_regression_on_black_friday_doorbuster_other_days_and_due_summary(tmp_path):
    # Black Friday non-GH slot still rolls Doorbuster with ScriptedRng([0.80]).
    book = _book(tmp_path / "bf", rng=ScriptedRng([0.80]))
    book.state["schedule_built"] = True
    book.state["kickoff_done"] = True
    book.state["avatar_apply_attempted"] = True
    bf_noon = datetime(2026, 11, 27, 12, 0, tzinfo=PT)
    book.state["schedule"] = [_slot(bf_noon, "bfnoon01")]
    plan = asyncio.run(book.prepare_live(bf_noon + timedelta(minutes=1), avatar_exists=False))
    assert [post.item_key for post in plan.posts] == ["doorbuster"]

    # Regular Saturday does not arm either Golden Hour window.
    sat_book = _book(tmp_path / "sat", rng=ScriptedRng([0.80]))
    sat_book.state["schedule_built"] = True
    sat_book.state["kickoff_done"] = True
    sat_book.state["avatar_apply_attempted"] = True
    sat_noon = datetime(2026, 11, 28, 12, 0, tzinfo=PT)
    sat_book.state["schedule"] = [_slot(sat_noon, "satnoon1", lifetime_min=45)]
    sat_plan = asyncio.run(sat_book.prepare_live(sat_noon + timedelta(minutes=1), avatar_exists=False))
    assert [post.item_key for post in sat_plan.posts] == ["plump"]
    assert sat_book.state["golden_hours"]["1500"]["armed"] is False
    assert sat_book.state["golden_hours"]["1900"]["armed"] is False

    # LivePlan.quiet reflects golden_hour_announcements.
    assert LivePlan().quiet is True
    assert LivePlan(
        golden_hour_announcements=[GoldenHourAnnouncementPlan("1500", 123, "hello")]
    ).quiet is False

    # due_summary reports only the window that would actually post at `now`.
    sum_15 = due_summary(book.state, book.settings, datetime(2026, 11, 27, 15, 0, tzinfo=PT))
    assert "Golden Hour (1500) announcement would post." in sum_15
    assert "(1900)" not in sum_15
    sum_17 = due_summary(book.state, book.settings, datetime(2026, 11, 27, 17, 0, tzinfo=PT))
    assert "Golden Hour" not in sum_17
    sum_19 = due_summary(book.state, book.settings, datetime(2026, 11, 27, 19, 0, tzinfo=PT))
    assert "Golden Hour (1900) announcement would post." in sum_19
    assert "(1500)" not in sum_19

    # Pure arm_golden_hour_state does not mutate when already armed.
    assert arm_golden_hour_state(book.state, book.settings, datetime(2026, 11, 27, 14, 0, tzinfo=PT)) is False
