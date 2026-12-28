import asyncio
import discord
import logging
import argparse
import pathlib
import os
import sys
from logging.handlers import RotatingFileHandler
from discord.ext import commands
from cogs.music import IDLE_STATUS_NAME
from cogs.utils.config import load_config
from cogs.utils.constants import LEGACY_DATA_FILES, PROJECT_ROOT
from cogs.utils.error_alerts import (
    ErrorAlertReporter,
    classify_app_command_error,
    classify_command_error,
    get_reporter,
    install_excepthook,
    install_loop_exception_handler,
)
from cogs.utils.json_store import migrate_legacy_data_files

log = logging.getLogger(__name__)

description = """
Yo, this PooperScooper. Need any poop scooped? '!' me dawg. These my commands.
"""

initial_extensions = [
    'cogs.general',
    'cogs.gametime',
    'cogs.menacesroles',
    'cogs.eastereggs',
    'cogs.imagediffusion',
    'cogs.mts_image_jobs',
    'cogs.birthdaytracker',
    'cogs.reminders',
    'cogs.palworld',
    'cogs.bingo',
    'cogs.gamepicker',
    'cogs.random',
    'cogs.music',
    'cogs.grok',
    'cogs.mention_replies',
    'cogs.candyhunt',
    'cogs.costume',
    'cogs.malfoyd',
    'cogs.turkeyhunt',
    'cogs.weekly_stats',
    'cogs.naughtylist',
    'cogs.quotes',
    'cogs.predictions',
    'cogs.confessions',
    'cogs.updates',
]

# Candy hunt and costume are the Halloween cogs. Malfoyd and the turkey hunt stay either way.
_HALLOWEEN_EXTENSIONS = frozenset({'cogs.candyhunt', 'cogs.costume'})


def extensions_to_load(cfg) -> list[str]:
    """Cog names to load. Halloween cogs stay out unless halloween_enabled is true.

    A missing config object or a missing flag counts as off. ``cogs.malfoyd`` and
    ``cogs.turkeyhunt`` always stay. The live turkey event is gated by
    ``thanksgiving_enabled``, not by this list.
    """
    if bool(getattr(cfg, 'halloween_enabled', False)):
        return list(initial_extensions)
    return [name for name in initial_extensions if name not in _HALLOWEEN_EXTENSIONS]


def _config_for_startup():
    """Return bot config, or None when it cannot be read. None leaves Halloween off."""
    try:
        return load_config()
    except Exception:
        log.error('Could not read config while choosing extensions; Halloween stays off')
        return None


LOG_FILE = "pooperscooper.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 9


def configure_logging(*, debug: bool = False) -> logging.Logger:
    """Configure rotating file logs (10 files max) and console output."""
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

    file_handler = RotatingFileHandler(
        filename=LOG_FILE,
        encoding='utf-8',
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    root.addHandler(console_handler)

    return root


class PooperScooper(commands.AutoShardedBot):
    def __init__(self, *, client_id: str, error_alerts: ErrorAlertReporter | None = None):
        allowed_mentions = discord.AllowedMentions(roles=False, everyone=False, users=True)
        intents = discord.Intents(
            guilds=True,
            members=True,
            bans=True,
            emojis=True,
            voice_states=True,
            messages=True,
            reactions=True,
            presences=True,
            message_content=True
        )
        super().__init__(
            command_prefix=['!'],
            description=description,
            pm_help=None,
            intents=intents,
            allowed_mentions=allowed_mentions,
            help_attrs=dict(hidden=True),
            help_command=commands.DefaultHelpCommand(show_parameter_descriptions=False)
        )

        self.client_id: str = client_id
        self.commands_executed = None
        self.error_alerts: ErrorAlertReporter = error_alerts or get_reporter()
        # AutoShardedBot dispatches both on_disconnect and on_shard_disconnect for the
        # same gateway disconnect; listen only to on_disconnect to avoid double counting.
        self.add_listener(self._on_disconnect_alert, 'on_disconnect')

    async def _on_disconnect_alert(self) -> None:
        if self.is_closed():
            return
        self.error_alerts.record_disconnect(bot=self)

    async def on_error(self, event_method: str, /, *args, **kwargs) -> None:
        self.error_alerts.report(
            kind='event_error',
            exc_info=sys.exc_info(),
            event=event_method,
            bot=self,
        )
        await super().on_error(event_method, *args, **kwargs)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        exc = classify_command_error(error)
        if exc is not None:
            command = getattr(ctx, 'command', None)
            command_name = getattr(command, 'qualified_name', None) or getattr(command, 'name', None)
            cog = getattr(ctx, 'cog', None)
            cog_name = getattr(cog, 'qualified_name', None)
            self.error_alerts.report(
                kind='command_error',
                exc=exc,
                command=command_name,
                cog=cog_name,
                bot=self,
            )
        await super().on_command_error(ctx, error)

    def _install_tree_error_handler(self) -> None:
        if getattr(self.tree.on_error, '_error_alerts_wrapped', False):
            return
        original_on_error = self.tree.on_error

        async def _tree_on_error(
            interaction: discord.Interaction,
            error: discord.app_commands.AppCommandError,
        ) -> None:
            exc = classify_app_command_error(error)
            if exc is not None:
                cmd = getattr(interaction, 'command', None)
                cmd_name = getattr(cmd, 'qualified_name', None) or getattr(cmd, 'name', None)
                self.error_alerts.report(
                    kind='app_command_error',
                    exc=exc,
                    command=cmd_name,
                    bot=self,
                )
            await original_on_error(interaction, error)

        _tree_on_error._error_alerts_wrapped = True
        self.tree.on_error = _tree_on_error

    async def on_ready(self) -> None:
        """Event that occurs when PooperScooper is ready"""
        if not hasattr(self, 'uptime'):
            self.uptime = discord.utils.utcnow()

        log.info('Logging in as:')
        log.info('Username: {}'.format(self.user.name))
        log.info('ID: {}'.format(self.user.id))
        music = self.get_cog('Music')
        if music is not None:
            await music.refresh_music_presence()
        else:
            activity = discord.Activity(name=IDLE_STATUS_NAME, type=discord.ActivityType.watching)
            await self.change_presence(activity=activity)

    async def close(self) -> None:
        music = self.get_cog('Music')
        if music is not None:
            await music.shutdown_lavalink()
        await super().close()

    async def setup_hook(self) -> None:
        """Sets up the bot one time."""
        install_excepthook(self.error_alerts, bot=self)
        install_loop_exception_handler(asyncio.get_running_loop(), self.error_alerts, bot=self)
        self._install_tree_error_handler()

        self.bot_app_info = await self.application_info()
        if self.bot_app_info.team:
            self.owner_ids = {m.id for m in self.bot_app_info.team.members}
            self.owner_id = None
        else:
            self.owner_id = self.bot_app_info.owner.id
        self.commands_executed = 0

        cfg = _config_for_startup()
        for extension in extensions_to_load(cfg):
            try:
                await self.load_extension(extension)
            except Exception as e:
                log.exception('Failed to load extension {}\n{}'.format(extension, e))
                self.error_alerts.report(
                    kind='cog_load_failed',
                    exc=e,
                    cog=extension,
                    bot=self,
                )


async def run_bot(token: str, *, client_id: str):
    async with PooperScooper(client_id=client_id) as bot:
        await bot.start(token, reconnect=True)


if __name__ == '__main__':
    args = argparse.ArgumentParser()
    msg = 'If set, logging level is now DEBUG'
    args.add_argument('-d', '--debug', action='store_true', default=False, help=msg, required=False)
    parsed_args = args.parse_args()

    base_file_path = pathlib.Path(__file__).parent.resolve()
    os.chdir(base_file_path)

    log = configure_logging(debug=parsed_args.debug)
    if parsed_args.debug:
        logging.debug('Enabling Debug Level Logging')

    migrate_legacy_data_files(PROJECT_ROOT, LEGACY_DATA_FILES)

    config = load_config()
    token = config.token.get_secret_value()

    asyncio.run(run_bot(token, client_id=config.client_id))

    handlers = log.handlers[:]
    for hdlr in handlers:
        hdlr.close()
        log.removeHandler(hdlr)