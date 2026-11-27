"""Birthday tracker validation, leap-day support, and announcement safety."""

from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace

import discord
import pytest

from cogs.birthdaytracker import (
    LEGACY_NO_YEAR,
    NO_YEAR,
    BirthdayData,
    BirthdayTracker,
    year_is_unspecified,
)


def test_no_year_sentinel_is_a_leap_year_and_legacy_1945_is_still_unspecified():
    assert datetime.date(NO_YEAR, 2, 29).day == 29
    assert year_is_unspecified(NO_YEAR)
    assert year_is_unspecified(LEGACY_NO_YEAR)
    assert not year_is_unspecified(1999)


def test_cog_unload_cancels_the_hourly_loop():
    cog = BirthdayTracker.__new__(BirthdayTracker)
    cancelled = {"ok": False}

    class Loop:
        def cancel(self):
            cancelled["ok"] = True

    cog.check_for_birthdays = Loop()
    BirthdayTracker.cog_unload(cog)
    assert cancelled["ok"] is True


def test_add_and_list_are_guild_only():
    assert BirthdayTracker.birthday_add.guild_only is True
    assert BirthdayTracker.birthday_list.guild_only is True
    assert BirthdayTracker.birthday_delete.guild_only is True


class _HTTP400(discord.HTTPException):
    def __init__(self):
        response = SimpleNamespace(status=400, reason="Bad Request", headers={})
        super().__init__(response, "failed")


def test_announcement_send_errors_do_not_prevent_a_save(tmp_path, monkeypatch):
    monkeypatch.setattr("cogs.birthdaytracker.BIRTHDAY_JSON", tmp_path / "birthdays.json")
    data = BirthdayData()
    today = datetime.date(2026, 3, 4)
    record = {
        "birthday": today.isoformat(),
        "birthday_announced": False,
        "server_requested": 1,
    }
    data.birthday_data = {"55": record}

    sent = {"count": 0}

    async def fail_send(**kwargs):
        sent["count"] += 1
        raise _HTTP400()

    member = SimpleNamespace(mention="<@55>", name="Ada")
    guild = SimpleNamespace(id=1, get_member=lambda user_id: member)
    channel = SimpleNamespace(send=fail_send)
    config = SimpleNamespace(resolve_birthday_channel=lambda g: channel)

    monkeypatch.setattr("cogs.birthdaytracker.get_guild_config", lambda guild_id: config)

    cog = BirthdayTracker.__new__(BirthdayTracker)
    cog.birthdays = data
    asyncio.run(BirthdayTracker._announce_guild_birthdays(cog, guild, today))
    assert sent["count"] == 1
    assert record["birthday_announced"] is False
