from __future__ import annotations

import copy
import datetime
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ext.commands import Cog

from cogs.utils.constants import BIRTHDAY_JSON

# Leap-year sentinel so year-less dates can include February 29.
NO_YEAR = 4
LEGACY_NO_YEAR = 1945
from cogs.utils.json_store import LockedJsonFile
from cogs.utils.server_config import get_guild_config

log = logging.getLogger(__name__)

FAILED = "failed"
REPLACED = "replaced"
ADDED = "added"
BIRTHDAY = "birthday"
BIRTHDAY_ALREADY_ANNOUNCED = "birthday_announced"
SERVER_REQUESTED = "server_requested"


def year_is_unspecified(year: int | None) -> bool:
    return year in (NO_YEAR, LEGACY_NO_YEAR) or year is None


class BirthdayData:
    def __init__(self):
        self._store = LockedJsonFile(BIRTHDAY_JSON, default=dict, indent=2)
        self.birthday_data = self._store.read()

    def load_json(self) -> None:
        self.birthday_data = self._store.read()

    async def aload_json(self) -> None:
        self.birthday_data = await self._store.aread()

    def dump_json(self) -> None:
        self._store.write(copy.deepcopy(self.birthday_data))

    async def adump_json(self) -> None:
        await self._store.awrite(copy.deepcopy(self.birthday_data))

    async def add_birthday_data(self, user_id: int, date: datetime.date, server: int) -> str:
        user_key = str(user_id)
        try:
            self.birthday_data[user_key][BIRTHDAY] = date.isoformat()
            self.birthday_data[user_key][BIRTHDAY_ALREADY_ANNOUNCED] = False
            self.birthday_data[user_key][SERVER_REQUESTED] = server
            status = REPLACED
        except KeyError:
            self.birthday_data[user_key] = {
                BIRTHDAY: date.isoformat(),
                BIRTHDAY_ALREADY_ANNOUNCED: False,
                SERVER_REQUESTED: server,
            }
            status = ADDED

        await self.adump_json()
        return status

    async def delete_birthday_data(self, user_id: int) -> None:
        try:
            await self.aload_json()
            del self.birthday_data[str(user_id)]
            await self.adump_json()
        except KeyError:
            pass

    def list_for_guild(self, guild_id: int) -> list[tuple[int, datetime.date, bool]]:
        entries: list[tuple[int, datetime.date, bool]] = []
        for user_key, record in list(self.birthday_data.items()):
            if int(record.get(SERVER_REQUESTED, 0)) != guild_id:
                continue
            birthday = datetime.date.fromisoformat(record[BIRTHDAY])
            announced = bool(record.get(BIRTHDAY_ALREADY_ANNOUNCED, False))
            entries.append((int(user_key), birthday, announced))
        entries.sort(key=lambda item: (item[1].month, item[1].day))
        return entries


class BirthdayTracker(Cog):
    """Opt-in birthday tracking and announcements."""

    def __init__(self, bot: commands.AutoShardedBot):
        self.bot = bot
        self.birthdays = BirthdayData()
        self.check_for_birthdays.start()

    birthday_group = app_commands.Group(name="birthday", description="Track your birthday.")

    def cog_unload(self) -> None:
        self.check_for_birthdays.cancel()

    @tasks.loop(hours=1)
    async def check_for_birthdays(self) -> None:
        await self.birthdays.aload_json()
        now_utc = datetime.datetime.now(datetime.timezone.utc)

        try:
            for guild in list(self.bot.guilds):
                config = get_guild_config(guild.id)
                if config is None or not config.enabled:
                    continue

                local_now = now_utc.astimezone(config.get_birthday_zone())
                if local_now.hour != 0:
                    continue

                await self._announce_guild_birthdays(guild, local_now.date())
        finally:
            await self.birthdays.adump_json()
            log.info("Finished checking for birthdays")

    async def _announce_guild_birthdays(self, guild: discord.Guild, today: datetime.date) -> None:
        config = get_guild_config(guild.id)
        if config is None:
            return

        bday_channel = config.resolve_birthday_channel(guild)
        if bday_channel is None:
            log.warning("No birthday announce channel configured for guild %s", guild.id)
            return

        for user_key, record in list(self.birthdays.birthday_data.items()):
            if int(record.get(SERVER_REQUESTED, 0)) != guild.id:
                continue

            birthday = datetime.date.fromisoformat(record[BIRTHDAY])
            if birthday.day != today.day or birthday.month != today.month:
                record[BIRTHDAY_ALREADY_ANNOUNCED] = False
                continue

            if record.get(BIRTHDAY_ALREADY_ANNOUNCED):
                continue

            bday_user = guild.get_member(int(user_key))
            if bday_user is None:
                log.warning("Birthday user %s not found in guild %s", user_key, guild.id)
                continue

            bday_message = f"EVERYBODY WISH {bday_user.mention} A HAPPY BIRTHDAY!"
            if not year_is_unspecified(birthday.year):
                years_old = today.year - birthday.year
                bday_message += f"\nWelcome to being {years_old} years old 😊"

            embed = discord.Embed(
                title=f"HAPPY BIRTHDAY {bday_user.name} 🎉🎂".upper(),
                description=bday_message,
                colour=discord.Colour.blue(),
            )
            try:
                await bday_channel.send(embed=embed)
            except discord.HTTPException:
                log.exception(
                    "Birthday announcement failed for user %s in guild %s",
                    user_key,
                    guild.id,
                )
                continue
            record[BIRTHDAY_ALREADY_ANNOUNCED] = True

    @check_for_birthdays.before_loop
    async def before_birthday(self) -> None:
        await self.bot.wait_until_ready()

    @birthday_group.command(name="add")
    @app_commands.guild_only()
    async def birthday_add(
        self,
        interaction: discord.Interaction,
        month: int,
        day: int,
        year: Optional[int] = NO_YEAR,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return
        if year is None:
            year = NO_YEAR
        try:
            birthday = datetime.date(year=year, month=month, day=day)
        except ValueError:
            await interaction.response.send_message(
                "That isn't a valid date. Use a real month and day.",
                ephemeral=True,
            )
            return
        if year_is_unspecified(birthday.year):
            birthday_string = f"{birthday.month}-{birthday.day}"
        else:
            birthday_string = f"{birthday.month}-{birthday.day}-{birthday.year}"

        status = await self.birthdays.add_birthday_data(interaction.user.id, birthday, interaction.guild.id)
        if status == ADDED:
            response = f"Your birthday has been added to the tracker as {birthday_string}"
        elif status == REPLACED:
            response = f"Your previous birthday has been replaced in the tracker as {birthday_string}"
        else:
            response = "Something went wrong adding your birthday."

        await interaction.response.send_message(response, ephemeral=True)

    @birthday_group.command(name="delete")
    @app_commands.guild_only()
    async def birthday_delete(self, interaction: discord.Interaction) -> None:
        await self.birthdays.delete_birthday_data(interaction.user.id)
        await interaction.response.send_message("Your birthday has been removed from the tracker", ephemeral=True)

    @birthday_group.command(name="list", description="List registered birthdays for this server.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def birthday_list(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("You need Manage Server to view the birthday list.", ephemeral=True)
            return

        entries = self.birthdays.list_for_guild(interaction.guild_id)
        if not entries:
            await interaction.response.send_message("No birthdays registered for this server.", ephemeral=True)
            return

        lines = []
        for user_id, birthday, _announced in entries:
            member = interaction.guild.get_member(user_id)
            name = member.display_name if member else f"User {user_id}"
            if year_is_unspecified(birthday.year):
                date_text = birthday.strftime("%B %d")
            else:
                date_text = birthday.strftime("%B %d, %Y")
            lines.append(f"**{name}** — {date_text}")

        embed = discord.Embed(
            title="Registered Birthdays 🎂",
            description="\n".join(lines[:25]),
            colour=discord.Colour.blurple(),
        )
        if len(lines) > 25:
            embed.set_footer(text=f"Showing 25 of {len(lines)} entries")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(BirthdayTracker(bot))
