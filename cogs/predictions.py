"""2027 Predictions Time Capsule for Menaces to Sobriety.

Members submit one sealed prediction for 2027 via ``/predict`` before midnight
PT on Dec 31, 2026. On New Year's Day 2027 at 12:00 PM PT, PooperScooper posts
a locally rendered visual board PNG to MTS #general, and unseals it again on
Dec 27, 2027 at 6:00 PM PT so everyone can grade who called it.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.predictions_board import BoardEntry, render_predictions_board
from cogs.utils.predictions_store import (
    DEFAULT_DB_PATH,
    REVEAL_KEY_ROUNDUP,
    REVEAL_KEY_UNSEAL,
    PredictionEntry,
    PredictionsStore,
    RevealState,
    as_la,
)
from cogs.utils.stats_schedule import LA

log = logging.getLogger(__name__)

# Menaces to Sobriety guild and #general channel (same IDs as cogs.naughtylist).
MTS_GUILD_ID = 932057681307512922
MTS_GENERAL_CHANNEL_ID = 932057681307512924

MAX_PREDICTION_LENGTH = 280

# All times in America/Los_Angeles.
# Submissions open strictly before 2027-01-01 00:00:00 PT (cutoff 11:59:59 PM PT Dec 31, 2026).
SUBMISSIONS_CUTOFF_AT = datetime(2027, 1, 1, 0, 0, 0, tzinfo=LA)
ROUNDUP_AT = datetime(2027, 1, 1, 12, 0, 0, tzinfo=LA)
UNSEAL_AT = datetime(2027, 12, 27, 18, 0, 0, tzinfo=LA)

NO_MENTIONS = discord.AllowedMentions.none()

MAX_FILES_PER_MESSAGE = 10
MAX_BATCH_BYTES = 7_500_000
AVATAR_FETCH_CONCURRENCY = 8
GUILD_ICON_FETCH_TIMEOUT_SECONDS = 10.0
HISTORY_RECOVERY_LIMIT = 50

_OWNER_COMMANDS = frozenset(
    {
        "predictadmin",
        "predictadmin status",
        "predictadmin preview",
        "predictadmin reveal",
    }
)

PREDICTADMIN_USAGE = (
    "Usage:\n"
    "• `!predictadmin` or `!predictadmin status` — show capsule counts and reveal status\n"
    "• `!predictadmin preview [roundup|unseal]` — post a board preview in this channel\n"
    "• `!predictadmin reveal <roundup|unseal> [force]` — post a reveal to MTS #general"
)


@dataclass(frozen=True)
class RevealSpec:
    kind: str
    reveal_key: str
    due_at: datetime
    due_label: str
    subtitle: str
    footer_note: str
    caption: str
    filename_prefix: str


ROUNDUP_SPEC = RevealSpec(
    kind="roundup",
    reveal_key=REVEAL_KEY_ROUNDUP,
    due_at=ROUNDUP_AT,
    due_label="Jan 1, 2027 at 12:00 PM PT",
    subtitle="New Year's Day Roundup",
    footer_note="Sealed for 2027 • Unsealing again Dec 27, 2027 at 6:00 PM PT",
    caption=(
        "🥂✨ **Happy New Year, Menaces! The MTS 2027 Predictions Time Capsule is in!**\n"
        "Here's what everyone called for 2027. PooperScooper will unseal this board again on "
        "**Dec 27, 2027 at 6:00 PM PT** so we can see who actually nailed it."
    ),
    filename_prefix="mts_2027_predictions_roundup",
)

UNSEAL_SPEC = RevealSpec(
    kind="unseal",
    reveal_key=REVEAL_KEY_UNSEAL,
    due_at=UNSEAL_AT,
    due_label="Dec 27, 2027 at 6:00 PM PT",
    subtitle="One Year Later: Who Called It?",
    footer_note="2027 Time Capsule Unsealed • How did MTS do?",
    caption=(
        "🕰️🥂 **One year later — time to unseal the MTS 2027 Predictions Time Capsule!**\n"
        "Here's what everyone locked in before 2027 began. Grade the board: who called it, "
        "and whose take aged the worst?"
    ),
    filename_prefix="mts_2027_predictions_unseal",
)

REVEAL_SPECS_BY_KIND: dict[str, RevealSpec] = {
    "roundup": ROUNDUP_SPEC,
    "unseal": UNSEAL_SPEC,
}

SCHEDULED_REVEALS: tuple[RevealSpec, ...] = (ROUNDUP_SPEC, UNSEAL_SPEC)


def sample_board_entries() -> list[BoardEntry]:
    """Sample placeholder entries used by ``!predictadmin preview`` when no real entries exist."""
    return [
        BoardEntry(
            user_id=900001,
            display_name="Sample Menace",
            prediction="GTA VI gets delayed one more time and the whole Discord melts down for 48 straight hours.",
        ),
        BoardEntry(
            user_id=900002,
            display_name="Sample Night Owl",
            prediction="Someone finally hits their rank goal, screenshots it 14 times, and never queues again.",
        ),
        BoardEntry(
            user_id=900003,
            display_name="Sample Chef",
            prediction="We plan three group trips in voice chat and actually pull off at least one of them.",
        ),
        BoardEntry(
            user_id=900004,
            display_name="Sample Tactician",
            prediction=(
                "By October 2027, everyone in this server will have sworn off our main game at least four "
                "separate times, uninstalled it twice, bought a shiny new co-op survival game on a Friday night, "
                "played it for 19 straight hours over the weekend, and then gone right back to the main game Monday."
            ),
        ),
        BoardEntry(
            user_id=900005,
            display_name="Sample Chaos",
            prediction="A random Tuesday 2 AM voice call becomes the funniest night of the entire year 🎉",
        ),
        BoardEntry(
            user_id=900006,
            display_name="Sample Oracle",
            prediction="At least two people upgrade their PCs and still claim they only get 45 FPS.",
        ),
    ]


def format_pt_timestamp(moment: datetime) -> str:
    """Format an aware datetime in PT like 'Jan 1, 2027 at 12:00 PM PT'."""
    local = as_la(moment)
    hour = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    tz_label = local.tzname() or "PT"
    return f"{local.strftime('%b')} {local.day}, {local.year} at {hour}:{local.minute:02d} {ampm} {tz_label}"


def _quote_block(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines())


def _batch_png_pages(
    pages: Sequence[bytes],
    filename_prefix: str,
) -> list[tuple[list[discord.File], int, int]]:
    """Group PNG pages into Discord-safe attachment batches: ``(files, start_page, end_page)``."""
    total = len(pages)
    if total == 0:
        return []

    batches: list[tuple[list[discord.File], int, int]] = []
    current_files: list[discord.File] = []
    current_bytes = 0
    batch_start = 1

    for idx, png_bytes in enumerate(pages, start=1):
        filename = (
            f"{filename_prefix}.png"
            if total == 1
            else f"{filename_prefix}_page_{idx}.png"
        )
        size = len(png_bytes)
        if current_files and (
            len(current_files) >= MAX_FILES_PER_MESSAGE
            or current_bytes + size > MAX_BATCH_BYTES
        ):
            batches.append((current_files, batch_start, idx - 1))
            current_files = []
            current_bytes = 0
            batch_start = idx
        current_files.append(discord.File(BytesIO(png_bytes), filename=filename))
        current_bytes += size

    if current_files:
        batches.append((current_files, batch_start, total))
    return batches


def _command_is_predictadmin(command: object) -> bool:
    qualified = getattr(command, "qualified_name", None)
    return isinstance(qualified, str) and qualified in _OWNER_COMMANDS


def _is_continuation_content(content: object) -> bool:
    if not isinstance(content, str):
        return False
    return content.lstrip("*_ \t").startswith("(continued")


def _build_prediction_teaser(display_name: str, count: int) -> str:
    """Build the playful MTS #general teaser without accepting prediction text."""
    safe_name = discord.utils.escape_mentions(discord.utils.escape_markdown(display_name))
    count_phrase = "**1 person** is locked in so far." if count == 1 else f"**{count} people** are locked in so far."
    return (
        f"🔮 **{safe_name}** just sealed their 2027 prediction in the time capsule! "
        f"{count_phrase} Drop yours with `/predict` before **11:59 PM PT on Dec 31**."
    )


def _member_display_name(member: object, fallback: str = "") -> str:
    if member is not None:
        name = (
            getattr(member, "display_name", None)
            or getattr(member, "global_name", None)
            or getattr(member, "name", None)
        )
        if name:
            return str(name).strip()
    if fallback:
        return fallback.strip()
    uid = getattr(member, "id", None)
    return f"User {uid}" if uid is not None else "Unknown"


class Predictions(commands.Cog):
    """MTS 2027 Predictions Time Capsule slash command, scheduled reveals, and admin controls."""

    def __init__(
        self,
        bot: commands.Bot,
        *,
        store: PredictionsStore | None = None,
        db_path: str | Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.bot = bot
        self._owns_store = store is None
        self.store = store if store is not None else PredictionsStore(db_path)
        self._now_fn = now_fn

    def _now(self) -> datetime:
        if self._now_fn is not None:
            return as_la(self._now_fn())
        return datetime.now(LA)

    async def cog_load(self) -> None:
        try:
            await self.recover_stale_claims()
        except Exception:
            log.exception("Predictions cog_load stale claim recovery failed")
        self._start_loops()

    def _bot_user_id(self) -> int | None:
        bot_user = getattr(self.bot, "user", None)
        uid = getattr(bot_user, "id", None)
        if uid is not None:
            try:
                return int(uid)
            except (TypeError, ValueError):
                pass
        for attr in ("application_id", "client_id"):
            raw = getattr(self.bot, attr, None)
            if raw is not None:
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    continue
        return None

    @staticmethod
    def _find_posted_reveal_in_history(
        messages: Sequence[object],
        spec: RevealSpec,
        bot_user_id: int,
    ) -> tuple[list[int], datetime | None] | None:
        """Locate the most recent bot-authored post for ``spec`` and any continuation messages."""
        if not messages:
            return None

        has_all_timestamps = all(
            isinstance(getattr(msg, "created_at", None), datetime) for msg in messages
        )
        if has_all_timestamps:
            ordered = sorted(
                messages,
                key=lambda m: (as_la(getattr(m, "created_at")), int(getattr(m, "id", 0))),
            )
        else:
            ordered = sorted(messages, key=lambda m: int(getattr(m, "id", 0)))

        def _is_bot_msg(msg: object) -> bool:
            author = getattr(msg, "author", None)
            aid = getattr(author, "id", None)
            if aid is None:
                return False
            try:
                return int(aid) == bot_user_id
            except (TypeError, ValueError):
                return False

        match_idx: int | None = None
        for idx in range(len(ordered) - 1, -1, -1):
            msg = ordered[idx]
            if not _is_bot_msg(msg):
                continue
            content = getattr(msg, "content", None)
            if isinstance(content, str) and content.startswith(spec.caption):
                match_idx = idx
                break

        if match_idx is None:
            return None

        main_msg = ordered[match_idx]
        main_id = int(getattr(main_msg, "id"))
        main_created = getattr(main_msg, "created_at", None)
        posted_at = as_la(main_created) if isinstance(main_created, datetime) else None

        message_ids = [main_id]
        for msg in ordered[match_idx + 1 :]:
            msg_created = getattr(msg, "created_at", None)
            if (
                posted_at is not None
                and isinstance(msg_created, datetime)
                and (as_la(msg_created) - posted_at).total_seconds() > 600
            ):
                break
            if _is_bot_msg(msg):
                if _is_continuation_content(getattr(msg, "content", None)):
                    message_ids.append(int(getattr(msg, "id")))
                else:
                    break
        return message_ids, posted_at

    async def recover_stale_claims(self) -> dict[str, str]:
        """Inspect and recover interrupted reveal claims (claimed_at set, unposted, unskipped).

        Never posts to Discord and never raises. Returns a mapping of
        ``reveal_key`` -> ``"marked_posted" | "released" | "left_claimed"``.
        """
        outcomes: dict[str, str] = {}
        try:
            stale: list[tuple[RevealSpec, RevealState]] = []
            for spec in SCHEDULED_REVEALS:
                state = self.store.get_reveal_state(MTS_GUILD_ID, spec.reveal_key)
                if state is not None and state.is_claimed_unconfirmed:
                    stale.append((spec, state))

            if not stale:
                return outcomes

            stale_keys = [spec.reveal_key for spec, _ in stale]
            bot_user_id = self._bot_user_id()
            if bot_user_id is None:
                log.warning(
                    "Predictions stale claim(s) %s found, but bot user ID is unavailable; "
                    "leaving claim(s) untouched for manual review",
                    stale_keys,
                )
                for spec, _ in stale:
                    outcomes[spec.reveal_key] = "left_claimed"
                return outcomes

            try:
                channel = await self._resolve_general_channel()
            except Exception as exc:
                log.warning(
                    "Predictions stale claim(s) %s found, but resolving MTS #general failed (%s); "
                    "leaving claim(s) untouched for manual review",
                    stale_keys,
                    exc,
                )
                for spec, _ in stale:
                    outcomes[spec.reveal_key] = "left_claimed"
                return outcomes

            history_fn = getattr(channel, "history", None) if channel is not None else None
            if channel is None or not callable(history_fn):
                log.warning(
                    "Predictions stale claim(s) %s found, but MTS #general history is unavailable; "
                    "leaving claim(s) untouched for manual review",
                    stale_keys,
                )
                for spec, _ in stale:
                    outcomes[spec.reveal_key] = "left_claimed"
                return outcomes

            try:
                recent_messages = [
                    msg async for msg in history_fn(limit=HISTORY_RECOVERY_LIMIT)
                ]
            except Exception as exc:
                log.warning(
                    "Predictions stale claim(s) %s found, but reading MTS #general history failed (%s); "
                    "leaving claim(s) untouched for manual review",
                    stale_keys,
                    exc,
                )
                for spec, _ in stale:
                    outcomes[spec.reveal_key] = "left_claimed"
                return outcomes

            for spec, state in stale:
                found = self._find_posted_reveal_in_history(recent_messages, spec, bot_user_id)
                if found is not None:
                    message_ids, posted_at = found
                    recorded_at = posted_at or state.claimed_at or self._now()
                    self.store.mark_reveal_posted(
                        MTS_GUILD_ID,
                        spec.reveal_key,
                        recorded_at,
                        message_ids,
                    )
                    log.info(
                        "Recovered stale 2027 predictions reveal %s from #general history; "
                        "marked posted with message_ids=%s",
                        spec.reveal_key,
                        message_ids,
                    )
                    outcomes[spec.reveal_key] = "marked_posted"
                else:
                    self.store.release_reveal(MTS_GUILD_ID, spec.reveal_key)
                    log.info(
                        "Released stale 2027 predictions reveal claim %s after confirming "
                        "no matching bot post in recent #general history",
                        spec.reveal_key,
                    )
                    outcomes[spec.reveal_key] = "released"
        except Exception:
            log.exception("Predictions stale claim recovery failed unexpectedly")
        return outcomes

    def cog_unload(self) -> None:
        self.scheduler_loop.cancel()
        if self._owns_store:
            self.store.close()

    def _start_loops(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self.scheduler_loop.is_running():
            self.scheduler_loop.start()

    async def _user_is_owner(self, user: object) -> bool:
        if user is None:
            return False
        checker = getattr(self.bot, "is_owner", None)
        if not callable(checker):
            return False
        try:
            result = checker(user)
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception:
            log.exception("Predictions owner check failed")
            return False

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if not _command_is_predictadmin(getattr(ctx, "command", None)):
            log.error("Predictions command failed", exc_info=error)
            return
        if isinstance(error, commands.CheckFailure):
            return
        log.error("Predictions admin command failed", exc_info=error)

    def _guild(self, guild_id: int):
        getter = getattr(self.bot, "get_guild", None)
        if not callable(getter):
            return None
        return getter(int(guild_id))

    async def _resolve_channel(self, channel_id: int):
        getter = getattr(self.bot, "get_channel", None)
        channel = getter(int(channel_id)) if callable(getter) else None
        if channel is not None and hasattr(channel, "send"):
            return channel
        guild = self._guild(MTS_GUILD_ID)
        if guild is not None:
            guild_getter = getattr(guild, "get_channel", None)
            if callable(guild_getter):
                channel = guild_getter(int(channel_id))
                if channel is not None and hasattr(channel, "send"):
                    return channel
        fetcher = getattr(self.bot, "fetch_channel", None)
        if callable(fetcher):
            try:
                channel = await fetcher(int(channel_id))
                if channel is not None and hasattr(channel, "send"):
                    return channel
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.warning("Predictions could not fetch channel %s", channel_id)
        return None

    async def _resolve_general_channel(self):
        channel = await self._resolve_channel(MTS_GENERAL_CHANNEL_ID)
        if channel is not None:
            return channel
        guild = self._guild(MTS_GUILD_ID)
        if guild is None:
            return None
        for candidate in getattr(guild, "text_channels", None) or []:
            if str(getattr(candidate, "name", "")).lower() == "general" and hasattr(candidate, "send"):
                return candidate
        return None

    def _is_revealed(self, now_pt: datetime) -> bool:
        if now_pt >= ROUNDUP_AT:
            return True
        roundup = self.store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
        return roundup is not None and roundup.posted_at is not None

    async def _fetch_avatar_bytes(self, asset: object) -> bytes | None:
        if asset is None:
            return None
        try:
            target = asset
            with_size = getattr(target, "with_size", None)
            if callable(with_size):
                target = with_size(128)
            with_format = getattr(target, "with_format", None)
            if callable(with_format):
                target = with_format("png")
            reader = getattr(target, "read", None)
            if not callable(reader):
                return None
            data = await reader()
            return bytes(data) if data else None
        except Exception:
            return None

    async def _fetch_guild_icon_bytes(self) -> bytes | None:
        try:
            guild = self._guild(MTS_GUILD_ID)
            icon = getattr(guild, "icon", None) if guild is not None else None
            if icon is None:
                return None
            target = icon
            with_format = getattr(target, "with_format", None)
            if callable(with_format):
                target = with_format("png")
            with_size = getattr(target, "with_size", None)
            if callable(with_size):
                target = with_size(256)
            reader = getattr(target, "read", None)
            if not callable(reader):
                return None
            data = await asyncio.wait_for(
                reader(),
                timeout=GUILD_ICON_FETCH_TIMEOUT_SECONDS,
            )
            return bytes(data) if data else None
        except Exception:
            return None

    async def _build_board_entries(self, entries: Sequence[PredictionEntry]) -> list[BoardEntry]:
        guild = self._guild(MTS_GUILD_ID)
        getter = getattr(guild, "get_member", None) if guild is not None else None
        sem = asyncio.Semaphore(AVATAR_FETCH_CONCURRENCY)

        async def _build_one(entry: PredictionEntry) -> BoardEntry:
            member = getter(entry.user_id) if callable(getter) else None
            display = _member_display_name(member, fallback=entry.display_name or f"User {entry.user_id}")
            avatar_asset = None
            if member is not None:
                avatar_asset = (
                    getattr(member, "guild_avatar", None)
                    or getattr(member, "display_avatar", None)
                    or getattr(member, "avatar", None)
                )
            avatar_bytes: bytes | None = None
            if avatar_asset is not None:
                async with sem:
                    avatar_bytes = await self._fetch_avatar_bytes(avatar_asset)
            return BoardEntry(
                user_id=entry.user_id,
                display_name=display,
                prediction=entry.prediction,
                avatar_bytes=avatar_bytes,
            )

        return list(await asyncio.gather(*(_build_one(item) for item in entries)))

    async def _render_board_pages(
        self,
        entries: Sequence[PredictionEntry],
        spec: RevealSpec,
        *,
        allow_sample: bool = False,
    ) -> tuple[list[bytes], bool]:
        """Build board entries and render PNG pages off the event loop. Returns ``(pages, is_sample)``."""
        if entries:
            board_entries = await self._build_board_entries(entries)
            is_sample = False
        elif allow_sample:
            board_entries = sample_board_entries()
            is_sample = True
        else:
            return [], False

        guild_icon_bytes = await self._fetch_guild_icon_bytes()

        pages = await asyncio.to_thread(
            render_predictions_board,
            board_entries,
            subtitle=spec.subtitle,
            footer_note=spec.footer_note,
            is_sample=is_sample,
            guild_icon_bytes=guild_icon_bytes,
        )
        return pages, is_sample

    async def _send_board_to_channel(
        self,
        channel,
        pages: Sequence[bytes],
        *,
        caption: str,
        filename_prefix: str,
    ) -> list[int]:
        batches = _batch_png_pages(pages, filename_prefix)
        total_pages = len(pages)
        sent_ids: list[int] = []
        for batch_idx, (files, start_page, end_page) in enumerate(batches):
            if batch_idx == 0:
                content = caption
            else:
                content = f"*(continued — pages {start_page}–{end_page} of {total_pages})*"
            sent = await channel.send(
                content=content,
                files=files,
                allowed_mentions=NO_MENTIONS,
            )
            sent_ids.append(int(sent.id))
        return sent_ids

    async def _post_submission_teaser(self, display_name: str) -> None:
        """Best-effort teaser in MTS #general when a member locks in their first prediction."""
        try:
            count = self.store.count_predictions(MTS_GUILD_ID)
            content = _build_prediction_teaser(display_name, count)
            channel = await self._resolve_general_channel()
            if channel is None:
                log.warning(
                    "Predictions teaser skipped: MTS #general channel not found for %r",
                    display_name,
                )
                return
            await channel.send(content=content, allowed_mentions=NO_MENTIONS)
        except Exception:
            log.exception("Predictions teaser failed for %r", display_name)

    async def _reply_ephemeral(
        self,
        interaction: discord.Interaction,
        content: str,
        *,
        files: list[discord.File] | None = None,
    ) -> None:
        kwargs: dict[str, object] = {
            "content": content,
            "ephemeral": True,
            "allowed_mentions": NO_MENTIONS,
        }
        if files:
            kwargs["files"] = files
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)
        else:
            await interaction.response.send_message(**kwargs)

    @app_commands.command(
        name="predict",
        description="Lock in your 2027 prediction or view the 2027 Predictions Time Capsule.",
    )
    @app_commands.describe(
        prediction="Your 2027 prediction (up to 280 characters). Leave empty to view yours or the board."
    )
    async def predict(
        self,
        interaction: discord.Interaction,
        prediction: Optional[app_commands.Range[str, 1, MAX_PREDICTION_LENGTH]] = None,
    ) -> None:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None) if guild is not None else getattr(interaction, "guild_id", None)
        if guild_id != MTS_GUILD_ID:
            await self._reply_ephemeral(
                interaction,
                "The 2027 Predictions Time Capsule is only available in Menaces to Sobriety.",
            )
            return

        now_pt = self._now()
        user = interaction.user
        user_id = int(user.id)

        if prediction is not None:
            if now_pt >= SUBMISSIONS_CUTOFF_AT:
                await self._reply_ephemeral(
                    interaction,
                    "🔒 The **2027 Predictions Time Capsule** is sealed! "
                    "Submissions closed on **Dec 31, 2026 at 11:59 PM PT**.",
                )
                return

            cleaned = str(prediction).strip()
            if not cleaned:
                await self._reply_ephemeral(
                    interaction,
                    "Your prediction can't be empty. Write a prediction up to 280 characters.",
                )
                return
            if len(cleaned) > MAX_PREDICTION_LENGTH:
                await self._reply_ephemeral(
                    interaction,
                    f"Your prediction is too long ({len(cleaned)}/{MAX_PREDICTION_LENGTH} characters). "
                    f"Please trim it to {MAX_PREDICTION_LENGTH} characters or fewer.",
                )
                return

            display_name = _member_display_name(user)
            _entry, created = self.store.upsert_prediction(
                MTS_GUILD_ID,
                user_id,
                cleaned,
                display_name=display_name,
                when=now_pt,
            )
            action_line = (
                "🔒 **Your 2027 prediction is locked in!**"
                if created
                else "🔒 **Your 2027 prediction has been updated!**"
            )
            await self._reply_ephemeral(
                interaction,
                f"{action_line}\n"
                f"{_quote_block(cleaned)}\n\n"
                "It stays sealed until **Jan 1, 2027 at 12:00 PM PT**, and you can update it "
                "anytime with `/predict` until **Dec 31, 2026 at 11:59 PM PT**.",
            )
            if created:
                await self._post_submission_teaser(display_name)
            return

        # prediction omitted: pre-reveal shows only caller's own entry; post-reveal attaches board PNG(s).
        if not self._is_revealed(now_pt):
            own = self.store.get_prediction(MTS_GUILD_ID, user_id)
            if own is not None:
                if now_pt < SUBMISSIONS_CUTOFF_AT:
                    tail = (
                        "It stays sealed until **Jan 1, 2027 at 12:00 PM PT**, and you can update it "
                        "anytime with `/predict` until **Dec 31, 2026 at 11:59 PM PT**."
                    )
                else:
                    tail = (
                        "Submissions are sealed — the full board will be revealed on "
                        "**Jan 1, 2027 at 12:00 PM PT**."
                    )
                await self._reply_ephemeral(
                    interaction,
                    f"🔒 **Your locked-in 2027 prediction:**\n{_quote_block(own.prediction)}\n\n{tail}",
                )
            else:
                if now_pt < SUBMISSIONS_CUTOFF_AT:
                    await self._reply_ephemeral(
                        interaction,
                        "You haven't locked in a 2027 prediction yet!\n"
                        "Use `/predict prediction:<your prediction>` before **Dec 31, 2026 at 11:59 PM PT** "
                        "to seal yours in the time capsule.",
                    )
                else:
                    await self._reply_ephemeral(
                        interaction,
                        "You didn't lock in a 2027 prediction before the **Dec 31, 2026 at 11:59 PM PT** cutoff. "
                        "Check back on **Jan 1, 2027 at 12:00 PM PT** for the full board reveal!",
                    )
            return

        entries = self.store.list_predictions(MTS_GUILD_ID)
        if not entries:
            await self._reply_ephemeral(
                interaction,
                "No 2027 predictions were submitted to the time capsule.",
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        unseal_state = self.store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_UNSEAL)
        use_unseal = now_pt >= UNSEAL_AT or (unseal_state is not None and unseal_state.posted_at is not None)
        spec = UNSEAL_SPEC if use_unseal else ROUNDUP_SPEC

        pages, _ = await self._render_board_pages(entries, spec, allow_sample=False)
        batches = _batch_png_pages(pages, spec.filename_prefix)
        total_pages = len(pages)
        noun = "prediction" if len(entries) == 1 else "predictions"
        for batch_idx, (files, start_page, end_page) in enumerate(batches):
            if batch_idx == 0:
                content = f"🥂 **MTS 2027 Predictions Time Capsule** ({len(entries)} {noun})"
            else:
                content = f"*(continued — pages {start_page}–{end_page} of {total_pages})*"
            await self._reply_ephemeral(interaction, content, files=files)

    async def _run_scheduled_reveal(self, spec: RevealSpec, moment: datetime) -> bool:
        """Attempt to execute one scheduled reveal if due and unhandled. Returns True if handled now."""
        if moment < spec.due_at:
            return False
        existing = self.store.get_reveal_state(MTS_GUILD_ID, spec.reveal_key)
        if existing is not None and existing.is_handled:
            return False
        if not self.store.claim_reveal(MTS_GUILD_ID, spec.reveal_key, moment):
            return False

        entries = self.store.list_predictions(MTS_GUILD_ID)
        if not entries:
            self.store.mark_reveal_skipped(MTS_GUILD_ID, spec.reveal_key, moment)
            log.info("Skipped 2027 predictions reveal %s: 0 predictions", spec.reveal_key)
            return True

        sent_ids: list[int] = []
        try:
            channel = await self._resolve_general_channel()
            if channel is None:
                raise RuntimeError(f"MTS #general channel not found for {spec.reveal_key}")
            pages, _ = await self._render_board_pages(entries, spec, allow_sample=False)
            batches = _batch_png_pages(pages, spec.filename_prefix)
            total_pages = len(pages)
            for batch_idx, (files, start_page, end_page) in enumerate(batches):
                content = (
                    spec.caption
                    if batch_idx == 0
                    else f"*(continued — pages {start_page}–{end_page} of {total_pages})*"
                )
                sent = await channel.send(
                    content=content,
                    files=files,
                    allowed_mentions=NO_MENTIONS,
                )
                sent_ids.append(int(sent.id))
            self.store.mark_reveal_posted(MTS_GUILD_ID, spec.reveal_key, moment, sent_ids)
            log.info(
                "Posted 2027 predictions reveal %s message_ids=%s",
                spec.reveal_key,
                sent_ids,
            )
            return True
        except Exception:
            if sent_ids:
                log.exception(
                    "2027 predictions reveal %s partially posted (%s); marking posted to prevent duplicates",
                    spec.reveal_key,
                    sent_ids,
                )
                self.store.mark_reveal_posted(MTS_GUILD_ID, spec.reveal_key, moment, sent_ids)
                return True
            log.exception(
                "2027 predictions reveal %s failed; releasing claim for retry",
                spec.reveal_key,
            )
            self.store.release_reveal(MTS_GUILD_ID, spec.reveal_key)
            return False

    async def run_scheduler_tick(self, now: datetime | None = None) -> list[str]:
        """Check both scheduled reveals and fire any that are due and unhandled."""
        moment = as_la(now if now is not None else self._now())
        handled: list[str] = []
        for spec in SCHEDULED_REVEALS:
            if await self._run_scheduled_reveal(spec, moment):
                handled.append(spec.reveal_key)
        return handled

    @tasks.loop(seconds=60)
    async def scheduler_loop(self) -> None:
        try:
            await self.run_scheduler_tick()
        except Exception:
            log.exception("2027 predictions scheduler tick failed")

    @scheduler_loop.before_loop
    async def before_scheduler_loop(self) -> None:
        waiter = getattr(self.bot, "wait_until_ready", None)
        if callable(waiter):
            await waiter()

    @staticmethod
    def _format_reveal_line(spec: RevealSpec, state: RevealState | None) -> str:
        if state is None or (state.claimed_at is None and state.posted_at is None and not state.skipped):
            status = "pending"
        elif state.is_claimed_unconfirmed:
            assert state.claimed_at is not None
            status = (
                f"claimed but not confirmed posted (since {format_pt_timestamp(state.claimed_at)}; "
                f"use `!predictadmin reveal {spec.kind} force` if needed)"
            )
        elif state.skipped:
            status = "skipped (0 predictions)"
        else:
            assert state.posted_at is not None
            ids_str = ", ".join(str(mid) for mid in state.message_ids) if state.message_ids else "n/a"
            status = f"posted at {format_pt_timestamp(state.posted_at)} (msg ids: {ids_str})"
        return f"• **{spec.subtitle}** (`{spec.reveal_key}`): {status} — due **{spec.due_label}**"

    def _format_status(self) -> str:
        now_pt = self._now()
        count = self.store.count_predictions(MTS_GUILD_ID)
        window = (
            "OPEN (closes Dec 31, 2026 at 11:59 PM PT)"
            if now_pt < SUBMISSIONS_CUTOFF_AT
            else "SEALED (closed Jan 1, 2027 at 12:00 AM PT)"
        )
        roundup_state = self.store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_ROUNDUP)
        unseal_state = self.store.get_reveal_state(MTS_GUILD_ID, REVEAL_KEY_UNSEAL)
        lines = [
            "**2027 Predictions Time Capsule Status**",
            f"• Submissions: **{count}** — **{window}**",
            self._format_reveal_line(ROUNDUP_SPEC, roundup_state),
            self._format_reveal_line(UNSEAL_SPEC, unseal_state),
        ]
        return "\n".join(lines)

    @commands.group(
        name="predictadmin",
        hidden=True,
        invoke_without_command=True,
        case_insensitive=True,
    )
    @commands.is_owner()
    async def predictadmin(self, ctx: commands.Context, *, rest: str = "") -> None:
        """Owner-only controls for the 2027 Predictions Time Capsule."""
        if not await self._user_is_owner(ctx.author):
            return
        if (rest or "").strip() or getattr(ctx, "subcommand_passed", None):
            await ctx.reply(
                PREDICTADMIN_USAGE,
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return
        await ctx.reply(
            self._format_status(),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @predictadmin.command(name="status", hidden=True)
    @commands.is_owner()
    async def predictadmin_status(self, ctx: commands.Context) -> None:
        """Owner-only. Show prediction counts and scheduled reveal status."""
        if not await self._user_is_owner(ctx.author):
            return
        await ctx.reply(
            self._format_status(),
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )

    @predictadmin.command(name="preview", hidden=True)
    @commands.is_owner()
    async def predictadmin_preview(self, ctx: commands.Context, kind: str = "roundup") -> None:
        """Owner-only. Render and post a board preview in the current channel."""
        if not await self._user_is_owner(ctx.author):
            return
        mode = (kind or "roundup").strip().lower()
        spec = REVEAL_SPECS_BY_KIND.get(mode)
        if spec is None:
            await ctx.reply(
                "Usage: `!predictadmin preview [roundup|unseal]`.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        entries = self.store.list_predictions(MTS_GUILD_ID)
        pages, is_sample = await self._render_board_pages(entries, spec, allow_sample=True)
        if is_sample:
            caption = (
                f"**[SAMPLE PREVIEW — {spec.subtitle}]** "
                "No real predictions saved yet; showing placeholder entries. "
                "*(Reveal state unchanged.)*"
            )
        else:
            caption = (
                f"**[PREVIEW — {spec.subtitle}]** "
                f"Rendering {len(entries)} saved prediction(s). "
                "*(Reveal state unchanged.)*"
            )

        try:
            await self._send_board_to_channel(
                ctx.channel,
                pages,
                caption=caption,
                filename_prefix=f"preview_{spec.filename_prefix}",
            )
        except Exception as exc:
            log.exception("Predictions preview failed mode=%s", mode)
            await ctx.reply(
                f"Couldn't post preview: {exc}",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )

    @predictadmin.command(name="reveal", hidden=True)
    @commands.is_owner()
    async def predictadmin_reveal(
        self,
        ctx: commands.Context,
        kind: str = "",
        force_arg: str = "",
    ) -> None:
        """Owner-only. Manually post the roundup or unseal reveal to MTS #general."""
        if not await self._user_is_owner(ctx.author):
            return
        mode = (kind or "").strip().lower()
        spec = REVEAL_SPECS_BY_KIND.get(mode)
        force_clean = (force_arg or "").strip().lower()
        if spec is None or (force_clean and force_clean != "force"):
            await ctx.reply(
                "Usage: `!predictadmin reveal <roundup|unseal> [force]`.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        force = force_clean == "force"
        existing = self.store.get_reveal_state(MTS_GUILD_ID, spec.reveal_key)
        if not force and existing is not None:
            if existing.posted_at is not None:
                await ctx.reply(
                    f"The `{mode}` reveal was already posted at "
                    f"**{format_pt_timestamp(existing.posted_at)}**. "
                    f"Pass `!predictadmin reveal {mode} force` to repost it.",
                    mention_author=False,
                    allowed_mentions=NO_MENTIONS,
                )
                return
            if existing.skipped:
                await ctx.reply(
                    f"The `{mode}` reveal was already marked skipped (0 predictions). "
                    f"Pass `!predictadmin reveal {mode} force` to post it now.",
                    mention_author=False,
                    allowed_mentions=NO_MENTIONS,
                )
                return

        entries = self.store.list_predictions(MTS_GUILD_ID)
        if not entries:
            await ctx.reply(
                "There are 0 predictions saved — nothing to reveal.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        channel = await self._resolve_general_channel()
        if channel is None:
            await ctx.reply(
                "Couldn't find MTS #general to post the reveal.",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        moment = self._now()
        claimed = False
        if not force:
            claimed = self.store.claim_reveal(MTS_GUILD_ID, spec.reveal_key, moment)
            if not claimed:
                await ctx.reply(
                    f"The `{mode}` reveal is already claimed or posted. "
                    f"Pass `!predictadmin reveal {mode} force` to force repost.",
                    mention_author=False,
                    allowed_mentions=NO_MENTIONS,
                )
                return

        try:
            pages, _ = await self._render_board_pages(entries, spec, allow_sample=False)
            sent_ids = await self._send_board_to_channel(
                channel,
                pages,
                caption=spec.caption,
                filename_prefix=spec.filename_prefix,
            )
        except Exception as exc:
            if claimed:
                self.store.release_reveal(MTS_GUILD_ID, spec.reveal_key)
            log.exception("Manual predictions reveal failed mode=%s", mode)
            await ctx.reply(
                f"Couldn't post the `{mode}` reveal: {exc}",
                mention_author=False,
                allowed_mentions=NO_MENTIONS,
            )
            return

        self.store.mark_reveal_posted(MTS_GUILD_ID, spec.reveal_key, moment, sent_ids)
        ids_str = ", ".join(str(mid) for mid in sent_ids)
        await ctx.reply(
            f"Posted `{mode}` reveal to MTS #general ({len(pages)} page(s), message id(s): {ids_str}).",
            mention_author=False,
            allowed_mentions=NO_MENTIONS,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Predictions(bot))
