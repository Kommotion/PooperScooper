"""Pooper Claus naughty list for Menaces to Sobriety.

Tracks count-only behavioral signals for Menace-roled members in MTS between
launch and Christmas Eve, posts a daily question each evening Dec 7 through
Christmas Eve, and reveals the top naughty Menaces (plus the suspiciously nice
lump-of-coal winner) on Christmas Eve at 5 PM America/Los_Angeles. Message text
is never logged or stored.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import discord
from discord.ext import commands, tasks

from cogs.grok import MENACE_ROLE_IDS, _has_menace_role
from cogs.updates import TEST_CHANNEL_ID
from cogs.utils.constants import DATA_DIR, PROJECT_ROOT
from cogs.utils.naughty_store import (
    ACTIVE_WINDOW_DAYS,
    BURST_MESSAGES,
    BURST_WINDOW_S,
    MANUAL_MAX_ABS_POINTS,
    MemberScore,
    NaughtyStore,
    as_la,
    count_naughty_emojis,
    is_late_night,
    is_naughty_reaction_emoji,
    la_day_iso,
)
from cogs.utils.naughty_words import count_profanity
from cogs.utils.stats_schedule import LA

log = logging.getLogger(__name__)

# Menaces to Sobriety.
MTS_GUILD_ID = 932057681307512922
# MTS #general, same channel id as cogs.candyhunt.MAIN_DROP_CHANNEL_ID.
MTS_GENERAL_CHANNEL_ID = 932057681307512924

REVEAL_MONTH = 12
REVEAL_DAY = 24
REVEAL_HOUR = 17  # 5 PM America/Los_Angeles

NAUGHTY_START_AT = datetime(2026, 12, 5, 10, 0, tzinfo=LA)
CHRISTMAS_AVATAR_PATH = PROJECT_ROOT / "assets" / "avatars" / "santa_shepherd.png"
CHRISTMAS_AVATAR_BACKUP_PATH = DATA_DIR / "christmas_avatar_backup.png"
MALFOID_REVERT_AVATAR_PATH = PROJECT_ROOT / "assets" / "avatars" / "malfoid_shepherd.gif"
AVATAR_REVERT_AT = datetime(2026, 12, 26, 10, 0, tzinfo=LA)

# Tuesday=1, Saturday=5.
TEASER_WEEKDAYS = frozenset({1, 5})
TEASER_HOUR = 19  # 7 PM America/Los_Angeles
TEASER_END_HOUR = 23  # 19:00 through 22:59 (no late catch-up)

QUESTION_FIRST_DAY = date(2026, 12, 7)
QUESTION_LAST_DAY = date(2026, 12, 24)
QUESTION_HOUR = 19  # 7 PM America/Los_Angeles
QUESTION_END_HOUR = 23  # 19:00 through 22:59 (no late catch-up)
QUESTION_EVE_HOUR = 10  # 10 AM America/Los_Angeles (Dec 24 only, before 5 PM reveal)
QUESTION_EVE_END_HOUR = 14  # 10:00 through 13:59 (no late catch-up)

FESTIVE_RED = discord.Colour(0xC41E3A)
FESTIVE_GREEN = discord.Colour(0x1E7B34)

_OWNER_COMMANDS = frozenset({
    "naughty",
    "naughty status",
    "naughty preview",
    "naughty pause",
    "naughty resume",
    "naughty avatar",
    "naughty add",
})

_MEMBER_ID_RE = re.compile(r"(?:<@!?(\d+)>|(\d+))")

_PLACE_TITLES: tuple[tuple[str, str], ...] = (
    ("🥇", "Pooper Claus's Favorite Menace"),
    ("🥈", "First Officer of the Naughty Sleigh"),
    ("🥉", "Honorary Chimney Menace"),
)

_RAP_SHEETS: dict[str, str] = {
    "profanity": "mostly sailor-grade potty-mouth energy",
    "late_night": "mostly 3 AM gremlin behavior",
    "burst": "mostly rapid-fire spam goblin chaos",
    "emoji": "mostly relentless skull-and-bird emoji menace",
}

# Prime length (11) so consecutive Tue/Sat teasers never repeat.
# Every line is intentionally vague: no names, no mentions, no scores, no counts.
TEASER_LINES: tuple[str, ...] = (
    "🎅 Pooper Claus has updated the Naughty List, and several of you should be nervous.",
    "🦌 The reindeer took one look at the Naughty List and locked the sleigh doors.",
    "🎄 Christmas Eve is approaching, and Pooper Claus remembers everything.",
    "❄️ The North Pole is running out of red ink and patience.",
    "🛷 Pooper Claus checked the list twice and did not smile once.",
    "📜 The list is getting longer. Pooper Claus is getting crankier.",
    "🔔 You are free to behave yourselves, though history suggests you won't.",
    "🕯️ Pooper Claus is watching the server with the quiet disappointment of a seasoned elf.",
    "☃️ Even the snowman outside the workshop is judging this server.",
    "🍪 Leave out cookies if you want, but Pooper Claus cannot be bribed.",
    "🎅 Pooper Claus knows exactly what you did last Tuesday.",
)

# Daily evening questions posted Dec 7 (item 1) through Dec 24 (item 18), 2026.
DAILY_QUESTIONS: tuple[str, ...] = (
    "Who in MTS is actually the monkey, and why?",
    "Who would you actually trust to help you build a PC, and who would lose the SSD screw in the carpet, buy a 355-piece kit, then say it was easy?",
    "Who in MTS is most likely to ping you 40 times for COD, then show up late because they were \"clippin my toe nails,\" and what's your evidence?",
    "Who is most likely to hit the chat with \"Wow no invite\" right after they said \"im down,\" and why?",
    "Who in MTS won't hop on unless their duo is there, who's the other half, and how bad does it get when they're apart?",
    "Who in MTS should never be handed a mic after a few drinks, and what's the evidence?",
    "Who in MTS is so conditioned to say HOOTY HOO when they drink that they'd almost say it on vacation, and who else is that cooked?",
    "Who in MTS is the most dramatic? Don't just say \"the boys.\" Name someone, and tell us why.",
    "There can only be one panda. So who is it, and why should the rest of us accept that?",
    "Who's got the longest gooning streak?",
    "Who in MTS is the worst at \"playing in secret,\" and how do they always get caught?",
    "Who's most likely to still be in chat between 2 and 5 AM, when Pooper Claus is definitely watching, and what's your proof?",
    "What's worse in MTS: getting pinged 40 times, a \"Wow no invite,\" getting caught playing in secret, or waiting an hour after \"give me like 10 mins\"? Make your case, or tell us something worse.",
    "Who do we thank, or blame, for Pooper Claus watching this server? Make your case.",
    "Who in this server talks the most game, and who actually has it? Be honest.",
    "Who in MTS would talk the most trash at a Christmas party, and why?",
    "Be honest: who's already locked in for Pooper Claus's Favorite Menace, and why?",
    "Christmas Eve, last tip: who's been on their best behavior just to stay off this list, and who have you been waiting all month to snitch on? Name names.",
)

# Spare questions kept on hand (not posted automatically by the scheduler).
SPARE_QUESTIONS: tuple[str, ...] = (
    "Has Queen actually been to Buc-ee's? Make your case.",
    "Who's most likely to have an \"angel moment\" and sip 36% like it's 20%, and what's the story?",
    "When is it legal to start Christmas in this server, and why?",
)


def reveal_moment_for(enabled_at: datetime) -> datetime:
    """Christmas Eve 5 PM LA of the year the naughty list was enabled."""
    local = as_la(enabled_at)
    return datetime(local.year, REVEAL_MONTH, REVEAL_DAY, REVEAL_HOUR, 0, 0, tzinfo=LA)


def reveal_cutoff_for(enabled_at: datetime) -> datetime:
    """Dec 26 00:00 LA of the enabled year; reveal does not post on or after this."""
    local = as_la(enabled_at)
    return datetime(local.year, REVEAL_MONTH, 26, 0, 0, 0, tzinfo=LA)


def should_post_teaser(now: datetime, enabled_at: datetime) -> bool:
    """True when ``now`` is in a valid Tue/Sat 19:00-22:59 LA teaser window."""
    local_now = as_la(now)
    launch_day = as_la(enabled_at).date()
    reveal_day = reveal_moment_for(enabled_at).date()
    today = local_now.date()
    if today <= launch_day or today >= reveal_day:
        return False
    if local_now.weekday() not in TEASER_WEEKDAYS:
        return False
    return TEASER_HOUR <= local_now.hour < TEASER_END_HOUR


def question_number_for_day(day: date | datetime | str) -> int | None:
    """Return 1..18 for Dec 7 through Dec 24, 2026 (LA date), else None."""
    target = date.fromisoformat(la_day_iso(day))
    if QUESTION_FIRST_DAY <= target <= QUESTION_LAST_DAY:
        return (target - QUESTION_FIRST_DAY).days + 1
    return None


def should_post_question(now: datetime) -> bool:
    """True when ``now`` is in a valid LA daily question window (Dec 7-23 19:00-22:59, Dec 24 10:00-13:59)."""
    local_now = as_la(now)
    today = local_now.date()
    if question_number_for_day(today) is None:
        return False
    if today == QUESTION_LAST_DAY:
        return QUESTION_EVE_HOUR <= local_now.hour < QUESTION_EVE_END_HOUR
    return QUESTION_HOUR <= local_now.hour < QUESTION_END_HOUR


def rank_reveal(
    scores: Mapping[int, MemberScore],
    *,
    reveal_day: date,
    eligible_ids: set[int] | frozenset[int] | None = None,
    active_window_days: int = ACTIVE_WINDOW_DAYS,
) -> tuple[list[MemberScore], MemberScore | None]:
    """Select the top 3 naughty members and the nicest lump-of-coal member.

    Eligibility requires ``last_active_day`` within ``active_window_days`` of
    ``reveal_day`` (and membership in ``eligible_ids`` when supplied).
    Top 3: weighted points desc, fewer active days, lower user id; points > 0.
    Nicest: among eligible members not in top 3, lowest points, more active days,
    lower user id; only awarded when at least 4 eligible members exist.
    """
    eligible: list[MemberScore] = []
    for entry in scores.values():
        if eligible_ids is not None and entry.user_id not in eligible_ids:
            continue
        if not entry.last_active_day:
            continue
        last_day = date.fromisoformat(entry.last_active_day)
        if (reveal_day - last_day).days > active_window_days:
            continue
        eligible.append(entry)

    naughty_sorted = sorted(
        eligible,
        key=lambda item: (-item.points, item.active_days, item.user_id),
    )
    top3 = [item for item in naughty_sorted if item.points > 0][:3]

    nicest: MemberScore | None = None
    if len(eligible) >= 4:
        top_ids = {item.user_id for item in top3}
        nice_candidates = [item for item in eligible if item.user_id not in top_ids]
        if nice_candidates:
            nice_candidates.sort(
                key=lambda item: (item.points, -item.active_days, item.user_id),
            )
            nicest = nice_candidates[0]
    return top3, nicest


def render_launch() -> tuple[str, discord.Embed]:
    """Render the festive launch announcement posted to MTS #general."""
    content = "🎅🎄 **Pooper Claus is coming to town.**"
    embed = discord.Embed(
        title="🎅 Pooper Claus Is Watching",
        description=(
            "Ho ho ho, Menaces! From now until **Christmas Eve**, Pooper Claus is keeping "
            "an eye on the server to see who's been naughty and who's been nice.\n\n"
            "He's making a list and checking it twice. On **Christmas Eve** he'll reveal it "
            "right here, and the best who stands out the most gets a prize from Kommotion. 🎁"
        ),
        colour=FESTIVE_RED,
    )
    embed.set_footer(text="He sees you when you're sleeping. He knows when you're awake.")
    return content, embed


def render_teaser(day: date | datetime | str, launch_day: date | datetime | str) -> str:
    """Deterministically pick a vague festive teaser line for ``day``."""
    target = date.fromisoformat(la_day_iso(day))
    launch = date.fromisoformat(la_day_iso(launch_day))
    span = (target - launch).days
    if span <= 0:
        count = 0
    else:
        full_weeks, rem = divmod(span, 7)
        count = full_weeks * len(TEASER_WEEKDAYS) + sum(
            1 for offset in range(1, rem + 1) if (launch.weekday() + offset) % 7 in TEASER_WEEKDAYS
        )
    return TEASER_LINES[(count - 1) % len(TEASER_LINES)]


def render_question(number: int) -> str:
    """Render daily question ``number`` (1..18) as a three-line plain message."""
    if isinstance(number, bool) or not isinstance(number, int) or not (1 <= number <= len(DAILY_QUESTIONS)):
        raise ValueError(f"Question number must be between 1 and {len(DAILY_QUESTIONS)}, got {number!r}")
    return "\n".join(
        (
            "\U0001F385 **Pooper Claus is taking tips for his naughty or nice list.**",
            DAILY_QUESTIONS[number - 1],
            "*Snitching counts as nice. Probably.*",
        )
    )


def render_reveal(
    ranked: Sequence[MemberScore],
    nicest: MemberScore | None,
    names: Mapping[int, str] | None = None,
    mention: bool = True,
) -> tuple[str, discord.Embed]:
    """Render the Christmas Eve naughty list reveal message and embed."""
    name_map = names or {}

    def format_user(uid: int) -> str:
        if mention:
            return f"<@{uid}>"
        display = name_map.get(uid)
        label = str(display) if display else str(uid)
        return f"**{label}**"

    winners = list(ranked)[:3]
    mention_ids = [entry.user_id for entry in winners]
    if nicest is not None and nicest.user_id not in mention_ids:
        mention_ids.append(nicest.user_id)

    if mention and mention_ids:
        mentions_str = " ".join(f"<@{uid}>" for uid in mention_ids)
        content = f"🎅🎄 **The Pooper Claus Naughty List is in!** {mentions_str}"
    else:
        content = "🎅🎄 **The Pooper Claus Naughty List is in!**"

    embed = discord.Embed(
        title="🎅 Pooper Claus's Christmas Eve Naughty List",
        colour=FESTIVE_GREEN,
    )

    if not winners:
        embed.description = (
            "Wait a minute... somehow nobody made the Naughty List this year?! "
            "Pooper Claus is deeply suspicious, but Merry Christmas anyway, Menaces! 🎄"
        )
    else:
        embed.description = (
            "The elves finished tallying the chaos, the reindeer signed off on the paperwork, "
            "and Pooper Claus has spoken. Here are this year's most certified Menaces:"
        )
        for index, entry in enumerate(winners):
            medal, title = _PLACE_TITLES[index]
            rap_sheet = _RAP_SHEETS.get(entry.dominant_signal(), "pure festive menace energy")
            lines = [f"{format_user(entry.user_id)} — *{rap_sheet}*"]
            if index == 0:
                lines.append("🎁 Wins a Discord profile decoration, hand-delivered by Kommotion.")
            embed.add_field(
                name=f"{medal} #{index + 1} — {title}",
                value="\n".join(lines),
                inline=False,
            )

    if nicest is not None:
        embed.add_field(
            name="🪨 Lump of Coal Award — Suspiciously Nice",
            value=(
                f"{format_user(nicest.user_id)} receives an official **lump of coal** for being "
                "suspiciously well-behaved in a server literally called Menaces to Sobriety."
            ),
            inline=False,
        )

    embed.set_footer(text="Merry Christmas, Menaces! • Only tallies were kept, never message text.")
    return content, embed


def _sample_reveal_data() -> tuple[list[MemberScore], MemberScore, dict[int, str]]:
    """Fallback sample standings for ``!naughty preview reveal`` before live data exists."""
    ranked = [
        MemberScore(user_id=100001, profanity=18, late_night=6, burst=4, emoji=9, points=41, active_days=10, last_active_day="2026-12-23"),
        MemberScore(user_id=100002, profanity=5, late_night=15, burst=2, emoji=4, points=28, active_days=9, last_active_day="2026-12-23"),
        MemberScore(user_id=100003, profanity=4, late_night=3, burst=7, emoji=2, points=23, active_days=8, last_active_day="2026-12-22"),
    ]
    nicest = MemberScore(
        user_id=100004,
        profanity=0,
        late_night=0,
        burst=0,
        emoji=0,
        points=0,
        active_days=12,
        last_active_day="2026-12-23",
    )
    names = {
        100001: "Sample Menace One",
        100002: "Sample Night Owl",
        100003: "Sample Spam Goblin",
        100004: "Sample Angel",
    }
    return ranked, nicest, names


def _command_is_naughty(command: object) -> bool:
    qualified = getattr(command, "qualified_name", None)
    return isinstance(qualified, str) and qualified in _OWNER_COMMANDS


@dataclass(frozen=True)
class LaunchResult:
    status: str  # "launched", "already_launched", "already_paused", "no_channel", "failed"
    message_id: int | None = None
    error: Exception | None = None


class NaughtyList(commands.Cog):
    """Pooper Claus naughty list tracking, daily questions, reveal, and owner controls."""

    def __init__(
        self,
        bot: commands.Bot,
        *,
        store: NaughtyStore | None = None,
        db_path: str | Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
        avatar_path: str | Path | None = None,
        avatar_backup_path: str | Path | None = None,
        revert_avatar_path: str | Path | None = None,
    ) -> None:
        self.bot = bot
        self._owns_store = store is None
        self.store = store if store is not None else NaughtyStore(db_path)
        self._now_fn = now_fn
        self.avatar_path = Path(CHRISTMAS_AVATAR_PATH if avatar_path is None else avatar_path)
        self.avatar_backup_path = Path(
            CHRISTMAS_AVATAR_BACKUP_PATH if avatar_backup_path is None else avatar_backup_path
        )
        self.revert_avatar_path = Path(
            MALFOID_REVERT_AVATAR_PATH if revert_avatar_path is None else revert_avatar_path
        )
        self._avatar_missing_logged = False
        self._revert_avatar_missing_logged = False
        # user_id -> deque of recent Unix timestamps for burst detection only.
        self._bursts: dict[int, deque[float]] = {}

    def _now(self) -> datetime:
        if self._now_fn is not None:
            return as_la(self._now_fn())
        return datetime.now(LA)

    async def cog_load(self) -> None:
        self._start_loops()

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
            log.exception("NaughtyList owner check failed")
            return False

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if not _command_is_naughty(getattr(ctx, "command", None)):
            log.error("NaughtyList command failed", exc_info=error)
            return
        if isinstance(error, commands.CheckFailure):
            return
        log.error("NaughtyList command failed", exc_info=error)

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
                log.warning("NaughtyList could not fetch channel %s", channel_id)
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

    def _scoring_active(self, moment: datetime) -> bool:
        state = self.store.state(MTS_GUILD_ID)
        if state is None or state.enabled_at is None or state.paused:
            return False
        if state.revealed_at is not None:
            return False
        return as_la(moment) < reveal_moment_for(state.enabled_at)

    def _member_is_eligible(self, member: object) -> bool:
        if member is None:
            return False
        if getattr(member, "bot", False) or getattr(member, "system", False):
            return False
        user_id = getattr(member, "id", None)
        if user_id is None:
            return False
        if not _has_menace_role(member):
            return False
        return True

    def _record_burst(self, user_id: int, timestamp: float) -> bool:
        window = self._bursts.setdefault(int(user_id), deque())
        cutoff = timestamp - BURST_WINDOW_S
        while window and window[0] < cutoff:
            window.popleft()
        window.append(timestamp)
        if len(window) >= BURST_MESSAGES:
            window.clear()
            return True
        return False

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        guild = getattr(message, "guild", None)
        if guild is None or getattr(guild, "id", None) != MTS_GUILD_ID:
            return
        if getattr(message, "webhook_id", None):
            return
        author = getattr(message, "author", None)
        when = getattr(message, "created_at", None) or self._now()
        local_when = as_la(when)
        if not self._scoring_active(local_when):
            return
        if not self._member_is_eligible(author):
            return
        user_id = int(author.id)
        day = local_when.date()
        self.store.touch_active(MTS_GUILD_ID, user_id, day)

        content = getattr(message, "content", "") or ""
        profanity_hits = count_profanity(content)
        if profanity_hits > 0:
            self.store.add_signal(MTS_GUILD_ID, user_id, day, "profanity", profanity_hits)
        if is_late_night(local_when):
            self.store.add_signal(MTS_GUILD_ID, user_id, day, "late_night", 1)
        if self._record_burst(user_id, local_when.timestamp()):
            self.store.add_signal(MTS_GUILD_ID, user_id, day, "burst", 1)
        emoji_hits = count_naughty_emojis(content)
        if emoji_hits > 0:
            self.store.add_signal(MTS_GUILD_ID, user_id, day, "emoji", emoji_hits)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        guild_id = getattr(payload, "guild_id", None)
        if guild_id != MTS_GUILD_ID:
            return
        local_now = self._now()
        if not self._scoring_active(local_now):
            return
        emoji = getattr(payload, "emoji", None)
        if not is_naughty_reaction_emoji(emoji):
            return
        user_id = getattr(payload, "user_id", None)
        member = getattr(payload, "member", None)
        if member is None and user_id is not None:
            guild = self._guild(MTS_GUILD_ID)
            getter = getattr(guild, "get_member", None) if guild is not None else None
            if callable(getter):
                member = getter(int(user_id))
        if not self._member_is_eligible(member):
            return
        uid = int(getattr(member, "id", user_id))
        day = local_now.date()
        self.store.touch_active(MTS_GUILD_ID, uid, day)
        self.store.add_signal(MTS_GUILD_ID, uid, day, "emoji", 1)

    def _standings_for_day(self, ref_day: date) -> tuple[list[MemberScore], MemberScore | None, dict[int, str]]:
        all_scores = self.store.scores(MTS_GUILD_ID)
        guild = self._guild(MTS_GUILD_ID)
        eligible_ids: set[int] = set()
        names: dict[int, str] = {}
        getter = getattr(guild, "get_member", None) if guild is not None else None
        for uid in all_scores:
            member = getter(uid) if callable(getter) else None
            if not self._member_is_eligible(member):
                continue
            eligible_ids.add(uid)
            display = (
                getattr(member, "display_name", None)
                or getattr(member, "global_name", None)
                or getattr(member, "name", None)
                or str(uid)
            )
            names[uid] = str(display)
        ranked, nicest = rank_reveal(
            all_scores,
            reveal_day=ref_day,
            eligible_ids=eligible_ids,
        )
        return ranked, nicest, names

    async def apply_avatar(self) -> bool:
        """Snapshot the global avatar and apply the Santa avatar. At most once."""
        state = self.store.state(MTS_GUILD_ID)
        if state is None or state.enabled_at is None:
            return False
        if state.avatar_apply_attempted or state.avatar_applied:
            return False
        if not self.avatar_path.is_file():
            if not self._avatar_missing_logged:
                self._avatar_missing_logged = True
                log.warning(
                    "Naughty list Christmas avatar missing path=%s; skipping avatar swap",
                    self.avatar_path,
                )
            return False
        user = getattr(self.bot, "user", None)
        edit = getattr(user, "edit", None)
        if not callable(edit):
            log.info("Naughty list avatar apply skipped reason=no_user")
            return False
        avatar = getattr(user, "avatar", None)
        had = avatar is not None
        backup_str: str | None = None
        if had:
            try:
                raw = await avatar.read()
            except Exception:
                log.exception("Naughty list avatar snapshot failed")
                return False
            try:
                self.avatar_backup_path.parent.mkdir(parents=True, exist_ok=True)
                self.avatar_backup_path.write_bytes(raw)
            except Exception:
                log.exception("Naughty list avatar backup write failed")
                return False
            backup_str = str(self.avatar_backup_path)
        try:
            png = self.avatar_path.read_bytes()
        except Exception:
            log.exception("Naughty list avatar read failed")
            return False
        if not self.store.claim_avatar_apply(MTS_GUILD_ID):
            return False
        try:
            await edit(avatar=png)
        except Exception:
            log.exception("Naughty list avatar apply failed")
            return False
        self.store.note_avatar_applied(
            MTS_GUILD_ID,
            had_global_avatar=had,
            backup=backup_str,
        )
        log.info("Applied naughty list Christmas avatar")
        return True

    async def revert_avatar(self) -> bool:
        """Switch to the Malfoid (no Christmas hats) avatar. At most once."""
        state = self.store.state(MTS_GUILD_ID)
        if state is None or not state.avatar_applied or state.avatar_revert_attempted:
            return False
        user = getattr(self.bot, "user", None)
        edit = getattr(user, "edit", None)
        if not callable(edit):
            log.info("Naughty list avatar revert skipped reason=no_user")
            return False
        if not self.revert_avatar_path.is_file():
            if not self._revert_avatar_missing_logged:
                self._revert_avatar_missing_logged = True
                log.warning(
                    "Naughty list Malfoid revert avatar missing path=%s; skipping avatar switch",
                    self.revert_avatar_path,
                )
            return False
        try:
            data = self.revert_avatar_path.read_bytes()
        except OSError:
            if not self._revert_avatar_missing_logged:
                self._revert_avatar_missing_logged = True
                log.warning(
                    "Naughty list Malfoid revert avatar unreadable path=%s; skipping avatar switch",
                    self.revert_avatar_path,
                )
            return False
        if not self.store.claim_avatar_revert(MTS_GUILD_ID):
            return False
        try:
            await edit(avatar=data)
        except Exception:
            log.exception("Naughty list Malfoid revert avatar switch failed")
            return False
        log.info("Switched naughty list avatar to Malfoid (no Christmas hats)")
        return True

    async def _do_launch(self, now: datetime | None = None) -> LaunchResult:
        """Idempotently enable scoring, post the launch announcement, and apply the Christmas avatar."""
        state = self.store.state(MTS_GUILD_ID)
        if state is not None and state.enabled_at is not None:
            return LaunchResult("already_paused" if state.paused else "already_launched")
        channel = await self._resolve_general_channel()
        if channel is None:
            log.warning("Naughty list launch skipped: MTS #general not found")
            return LaunchResult("no_channel")
        moment = as_la(now if now is not None else self._now())
        if not self.store.claim_launch(MTS_GUILD_ID, moment):
            current = self.store.state(MTS_GUILD_ID)
            return LaunchResult("already_paused" if (current and current.paused) else "already_launched")
        content, embed = render_launch()
        try:
            sent = await channel.send(
                content=content,
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as exc:
            self.store.reset_launch(MTS_GUILD_ID)
            log.exception("Naughty list launch post failed")
            return LaunchResult("failed", error=exc)
        message_id = int(sent.id)
        self.store.set_launch_message(MTS_GUILD_ID, message_id)
        log.info("Launched naughty list message_id=%s", message_id)
        if moment < AVATAR_REVERT_AT:
            await self.apply_avatar()
        return LaunchResult("launched", message_id=message_id)

    async def run_scheduler_tick(self, now: datetime | None = None) -> str | None:
        """Run one scheduler check for auto-launch, avatar swap/revert, reveal, and daily questions."""
        moment = as_la(now if now is not None else self._now())
        state = self.store.state(MTS_GUILD_ID)

        if state is None or state.enabled_at is None:
            if moment >= NAUGHTY_START_AT and moment.date() == NAUGHTY_START_AT.date():
                result = await self._do_launch(moment)
                if result.status == "launched":
                    return "launch"
            return None

        avatar_action: str | None = None
        if moment >= AVATAR_REVERT_AT:
            if state.avatar_applied and not state.avatar_revert_attempted:
                if await self.revert_avatar():
                    avatar_action = "avatar_revert"
        elif not state.avatar_apply_attempted:
            if await self.apply_avatar():
                avatar_action = "avatar_apply"

        if state.paused or state.revealed_at is not None:
            return avatar_action

        reveal_at = reveal_moment_for(state.enabled_at)
        cutoff = reveal_cutoff_for(state.enabled_at)

        if reveal_at <= moment < cutoff:
            if not self.store.claim_reveal(MTS_GUILD_ID, moment):
                return avatar_action
            try:
                channel = await self._resolve_general_channel()
                if channel is None:
                    raise RuntimeError("MTS #general channel not found for naughty list reveal")
                ranked, nicest, names = self._standings_for_day(reveal_at.date())
                content, embed = render_reveal(ranked, nicest, names)
                sent = await channel.send(
                    content=content,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
                )
                self.store.set_reveal_message(MTS_GUILD_ID, int(sent.id))
                log.info("Posted naughty list reveal message_id=%s", sent.id)
                return "reveal"
            except Exception:
                log.exception("Naughty list reveal failed; releasing claim for retry")
                self.store.release_reveal(MTS_GUILD_ID)
                return avatar_action

        if should_post_question(moment):
            today = moment.date()
            number = question_number_for_day(today)
            if number is None:
                return avatar_action
            channel = await self._resolve_general_channel()
            if channel is None:
                log.warning("Naughty list question skipped on %s: #general not found", today.isoformat())
                return avatar_action
            if not self.store.claim_teaser(MTS_GUILD_ID, today):
                return avatar_action
            body = render_question(number)
            try:
                sent = await channel.send(
                    content=body,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                self.store.set_teaser_message(MTS_GUILD_ID, today, int(sent.id))
                log.info(
                    "Posted naughty list question number=%s day=%s message_id=%s",
                    number,
                    today.isoformat(),
                    sent.id,
                )
                return "question"
            except Exception:
                log.exception("Naughty list question post failed on %s", today.isoformat())
                return avatar_action

        return avatar_action

    @tasks.loop(seconds=60)
    async def scheduler_loop(self) -> None:
        try:
            await self.run_scheduler_tick()
        except Exception:
            log.exception("Naughty list scheduler tick failed")

    @scheduler_loop.before_loop
    async def before_scheduler_loop(self) -> None:
        waiter = getattr(self.bot, "wait_until_ready", None)
        if callable(waiter):
            await waiter()

    async def launch(self, ctx: commands.Context) -> None:
        """Enable scoring and post the launch announcement to MTS #general."""
        if not await self._user_is_owner(ctx.author):
            return
        result = await self._do_launch()
        if result.status == "already_paused":
            await ctx.reply(
                "The naughty list was already launched and is currently paused. "
                "Use `!naughty resume` to resume scoring.",
                mention_author=False,
            )
            return
        if result.status == "already_launched":
            await ctx.reply("The naughty list was already launched.", mention_author=False)
            return
        if result.status == "no_channel":
            await ctx.reply("Couldn't find MTS #general.", mention_author=False)
            return
        if result.status == "failed":
            await ctx.reply(f"Couldn't post the naughty list launch: {result.error}", mention_author=False)
            return
        await ctx.reply(f"Pooper Claus naughty list is live ({result.message_id}).", mention_author=False)

    def _format_status(self) -> str:
        state = self.store.state(MTS_GUILD_ID)
        enabled_str = state.enabled_at.isoformat() if state and state.enabled_at else "not enabled"
        paused_str = "yes" if state and state.paused else "no"
        revealed_str = state.revealed_at.isoformat() if state and state.revealed_at else "not revealed"
        now = self._now()
        all_scores = self.store.scores(MTS_GUILD_ID)
        guild = self._guild(MTS_GUILD_ID)
        getter = getattr(guild, "get_member", None) if guild is not None else None

        def label_for(uid: int) -> str:
            member = getter(uid) if callable(getter) else None
            if member is not None:
                name = (
                    getattr(member, "display_name", None)
                    or getattr(member, "global_name", None)
                    or getattr(member, "name", None)
                )
                if name:
                    return f"{name} (`{uid}`)"
            return f"`{uid}`"

        ordered = sorted(
            all_scores.values(),
            key=lambda item: (-item.points, item.active_days, item.user_id),
        )[:10]

        lines = [
            "**Pooper Claus Naughty List Status**",
            f"enabled_at: `{enabled_str}`",
            f"paused: `{paused_str}`",
            f"revealed_at: `{revealed_str}`",
            "",
            "**Top 10:**",
        ]
        if not ordered:
            lines.append("_(no scores yet)_")
        else:
            for idx, entry in enumerate(ordered, start=1):
                lines.append(
                    f"{idx}. {label_for(entry.user_id)} — **{entry.points} pts** "
                    f"(prof={entry.profanity}, late={entry.late_night}, "
                    f"burst={entry.burst}, emoji={entry.emoji}, manual={entry.manual}, days={entry.active_days})"
                )

        _ranked, nicest, _names = self._standings_for_day(now.date())
        lines.append("")
        if nicest is not None:
            lines.append(
                f"**Nicest candidate:** {label_for(nicest.user_id)} — "
                f"{nicest.points} pts, {nicest.active_days} active days"
            )
        else:
            lines.append("**Nicest candidate:** _(need at least 4 eligible members)_")
        return "\n".join(lines)[:1950]

    def _format_avatar_state(self) -> str:
        state = self.store.state(MTS_GUILD_ID)
        apply_attempted = bool(state and state.avatar_apply_attempted)
        applied = bool(state and state.avatar_applied)
        had_global = bool(state and state.had_global_avatar)
        backup = state.avatar_backup if state and state.avatar_backup else "none"
        revert_attempted = bool(state and state.avatar_revert_attempted)
        avatar_exists = self.avatar_path.is_file()
        lines = [
            "**Pooper Claus Avatar State**",
            f"avatar_file_exists: `{avatar_exists}` (`{self.avatar_path}`)",
            f"avatar_apply_attempted: `{apply_attempted}`",
            f"avatar_applied: `{applied}`",
            f"had_global_avatar: `{had_global}`",
            f"avatar_backup: `{backup}`",
            f"avatar_revert_attempted: `{revert_attempted}`",
            f"revert_at: `{AVATAR_REVERT_AT.isoformat()}`",
        ]
        return "\n".join(lines)

    @commands.group(name="naughty", hidden=True, invoke_without_command=True)
    @commands.is_owner()
    async def naughty(self, ctx: commands.Context) -> None:
        """Owner-only controls for the Pooper Claus naughty list."""
        if not await self._user_is_owner(ctx.author):
            return
        await ctx.reply(
            "Subcommands: `status`, `preview launch|teaser|reveal|question [n]`, `pause`, `resume`, `avatar`, `add <member> <points> <reason>`.",
            mention_author=False,
        )

    @naughty.command(name="status", hidden=True)
    @commands.is_owner()
    async def naughty_status(self, ctx: commands.Context) -> None:
        """Owner-only. DM current naughty list standings without posting in guild channels."""
        if not await self._user_is_owner(ctx.author):
            return
        report = self._format_status()
        try:
            await ctx.author.send(report, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not DM naughty list status to owner %s", getattr(ctx.author, "id", None))
            await ctx.reply("Couldn't DM you the status.", mention_author=False)

    @naughty.command(name="preview", hidden=True)
    @commands.is_owner()
    async def naughty_preview(self, ctx: commands.Context, kind: str = "", n: str = "") -> None:
        """Owner-only. Post a launch, teaser, reveal, or question preview to the test channel."""
        if not await self._user_is_owner(ctx.author):
            return
        mode = (kind or "").strip().lower()
        if mode not in {"launch", "teaser", "reveal", "question"}:
            await ctx.reply(
                "Use `!naughty preview launch|teaser|reveal|question [n]`.",
                mention_author=False,
            )
            return
        question_num: int | None = None
        if mode == "question":
            raw_n = ("" if n is None else str(n)).strip()
            if raw_n:
                try:
                    parsed = int(raw_n)
                except ValueError:
                    await ctx.reply(
                        f"Use `!naughty preview question [1-{len(DAILY_QUESTIONS)}]`.",
                        mention_author=False,
                    )
                    return
                if not (1 <= parsed <= len(DAILY_QUESTIONS)):
                    await ctx.reply(
                        f"Use `!naughty preview question [1-{len(DAILY_QUESTIONS)}]`.",
                        mention_author=False,
                    )
                    return
                question_num = parsed
            else:
                question_num = question_number_for_day(as_la(self._now()).date()) or 1
        channel = await self._resolve_channel(TEST_CHANNEL_ID)
        if channel is None:
            await ctx.reply("Couldn't find the test channel.", mention_author=False)
            return
        silent = discord.AllowedMentions.none()
        try:
            if mode == "launch":
                content, embed = render_launch()
                sent = await channel.send(content=content, embed=embed, allowed_mentions=silent)
            elif mode == "teaser":
                today = as_la(self._now()).date()
                state = self.store.state(MTS_GUILD_ID)
                launch_day = state.enabled_at if state is not None and state.enabled_at is not None else today
                line = render_teaser(today, launch_day)
                sent = await channel.send(content=line, allowed_mentions=silent)
            elif mode == "question":
                assert question_num is not None
                body = render_question(question_num)
                sent = await channel.send(content=body, allowed_mentions=silent)
            else:
                ranked, nicest, names = self._standings_for_day(self._now().date())
                if not ranked and nicest is None:
                    ranked, nicest, names = _sample_reveal_data()
                content, embed = render_reveal(ranked, nicest, names, mention=False)
                sent = await channel.send(content=content, embed=embed, allowed_mentions=silent)
        except Exception as exc:
            log.exception("Naughty list preview failed mode=%s", mode)
            await ctx.reply(f"Couldn't post the preview: {exc}", mention_author=False)
            return
        await ctx.reply(f"Posted naughty {mode} preview ({sent.id}).", mention_author=False)

    @naughty.command(name="pause", hidden=True)
    @commands.is_owner()
    async def naughty_pause(self, ctx: commands.Context) -> None:
        """Owner-only. Pause naughty list scoring while keeping stored counts."""
        if not await self._user_is_owner(ctx.author):
            return
        self.store.disable(MTS_GUILD_ID)
        log.info("Paused naughty list scoring")
        await ctx.reply(
            "Paused naughty list scoring (counts kept).",
            mention_author=False,
        )

    @naughty.command(name="resume", hidden=True)
    @commands.is_owner()
    async def naughty_resume(self, ctx: commands.Context) -> None:
        """Owner-only. Resume paused naughty list scoring without posting in guild channels."""
        if not await self._user_is_owner(ctx.author):
            return
        state = self.store.state(MTS_GUILD_ID)
        if state is None or state.enabled_at is None:
            await ctx.reply(
                "The naughty list hasn't been launched yet.",
                mention_author=False,
            )
            return
        self.store.resume(MTS_GUILD_ID)
        log.info("Resumed naughty list scoring")
        await ctx.reply(
            "Resumed naughty list scoring.",
            mention_author=False,
        )

    @naughty.command(name="avatar", hidden=True)
    @commands.is_owner()
    async def naughty_avatar(self, ctx: commands.Context) -> None:
        """Owner-only. Reply with the Christmas avatar swap state without making changes."""
        if not await self._user_is_owner(ctx.author):
            return
        await ctx.reply(
            self._format_avatar_state(),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @naughty.command(name="add", hidden=True)
    @commands.is_owner()
    async def naughty_add(
        self,
        ctx: commands.Context,
        member: str = "",
        points: str = "",
        *,
        reason: str = "",
    ) -> None:
        """Owner-only. Manually add or subtract naughty list points for an eligible member."""
        if not await self._user_is_owner(ctx.author):
            return
        silent = discord.AllowedMentions.none()
        match = _MEMBER_ID_RE.fullmatch((member or "").strip())
        if match is None:
            await ctx.reply(
                "Usage: `!naughty add <member> <points> <reason>`.",
                mention_author=False,
                allowed_mentions=silent,
            )
            return
        member_id = int(match.group(1) or match.group(2))
        guild = self._guild(MTS_GUILD_ID)
        getter = getattr(guild, "get_member", None) if guild is not None else None
        target = getter(member_id) if callable(getter) else None
        if target is None:
            await ctx.reply(
                f"Couldn't find member `{member_id}` in MTS.",
                mention_author=False,
                allowed_mentions=silent,
            )
            return
        if not self._member_is_eligible(target):
            await ctx.reply(
                "That member is not an eligible Menace.",
                mention_author=False,
                allowed_mentions=silent,
            )
            return

        raw_points = (points or "").strip()
        try:
            pts = int(raw_points)
        except ValueError:
            await ctx.reply(
                f"Points must be a nonzero integer between -{MANUAL_MAX_ABS_POINTS} and {MANUAL_MAX_ABS_POINTS}.",
                mention_author=False,
                allowed_mentions=silent,
            )
            return
        if pts == 0 or abs(pts) > MANUAL_MAX_ABS_POINTS:
            await ctx.reply(
                f"Points must be nonzero and between -{MANUAL_MAX_ABS_POINTS} and {MANUAL_MAX_ABS_POINTS}.",
                mention_author=False,
                allowed_mentions=silent,
            )
            return

        cleaned_reason = (reason or "").strip()
        if not cleaned_reason:
            await ctx.reply(
                "Usage: `!naughty add <member> <points> <reason>` (reason is required).",
                mention_author=False,
                allowed_mentions=silent,
            )
            return

        try:
            self.store.add_manual(
                MTS_GUILD_ID,
                int(target.id),
                pts,
                cleaned_reason,
                source="command",
            )
        except ValueError as exc:
            await ctx.reply(str(exc), mention_author=False, allowed_mentions=silent)
            return

        log.info(
            "Added manual naughty points guild_id=%s user_id=%s points=%s",
            MTS_GUILD_ID,
            target.id,
            pts,
        )
        all_scores = self.store.scores(MTS_GUILD_ID)
        entry = all_scores.get(int(target.id))
        total = entry.points if entry is not None else pts
        display_name = (
            getattr(target, "display_name", None)
            or getattr(target, "global_name", None)
            or getattr(target, "name", None)
            or str(target.id)
        )
        reply_text = f"Added {pts:+d} manual points for **{display_name}** (new total: {total} pts)."
        if entry is None or entry.active_days == 0 or entry.last_active_day is None:
            reply_text += " Note: they will not appear in the reveal until they have been active."
        await ctx.reply(reply_text, mention_author=False, allowed_mentions=silent)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(NaughtyList(bot))
