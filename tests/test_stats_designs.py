"""Dashboard designs render for a full fake week and for an empty one."""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import inspect

from PIL import Image, ImageDraw

from cogs.utils.stats_card import CARD_WIDTH, DEFAULT_CARD_DESIGN, CardNames, render_alltime_card, render_stats_card
from cogs.utils.stats_designs import DESIGN_SIZES, render_design
import cogs.utils.stats_designs._common as stats_common
from cogs.utils.stats_designs._common import (
    FOOTER,
    Canvas,
    Kpi,
    Row,
    bar_fill_width,
    draw_avatar,
    draw_heatmap,
    draw_kpi,
    font,
    format_activity_subtitle,
    format_voice_duration,
    heat_color,
    heat_geometry,
    metric_peak,
    prepare,
)
import cogs.utils.stats_designs.design_a as design_a
from cogs.utils.stats_designs.design_a import ALLTIME_SIZE as DESIGN_A_ALLTIME_SIZE
from cogs.utils.stats_designs.design_a import SIZE as DESIGN_A_SIZE
from cogs.utils.stats_designs.design_a import WIDTH as DESIGN_A_WIDTH
from cogs.utils.stats_designs.design_a import render_alltime
from cogs.utils.stats_store import DimCount, MemberCount, WeekPoint
from scripts.render_stats_designs import GUILD_NAME, build_preview

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _HiddenNames:
    """Any read of ``users`` fails. Renderers may use channels and emojis only."""

    def __init__(self, channels, emojis):
        self.channels = channels
        self.emojis = emojis

    @property
    def users(self):
        raise AssertionError("renderer read names.users")


class _Guard(dict):
    def get(self, key, default=None):
        if str(key) == "users":
            raise AssertionError("renderer read names.users")
        return dict.get(self, key, default)

    def __getitem__(self, key):
        if str(key) == "users":
            raise AssertionError("renderer read names.users")
        return dict.__getitem__(self, key)


def _open(payload: bytes) -> Image.Image:
    assert payload.startswith(PNG_MAGIC)
    image = Image.open(BytesIO(payload))
    image.load()
    assert image.mode == "RGB"
    assert image.size[0] > 0 and image.size[1] > 0
    return image


def test_default_design_constant_matches_card_width():
    assert DEFAULT_CARD_DESIGN == "A"
    assert CARD_WIDTH == DESIGN_A_WIDTH == DESIGN_SIZES["A"][0]
    assert DESIGN_SIZES["D"] == (1600, 900)


def test_each_design_renders_full_and_empty_pngs(tmp_path_factory):
    stats, names, empty = build_preview(tmp_path_factory.mktemp("designs") / "weekly_stats.sqlite3")
    assert stats.messages_last_week is not None
    assert stats.reactions_last_week is not None
    assert stats.voice_minutes_last_week is not None
    assert stats.imagegen_last_week is not None
    assert stats.active_members_last_week is not None
    assert stats.messages_weekly != stats.messages_last_week
    guarded = _Guard(channels=names.channels, emojis=names.emojis, users={7: "LeakUser7"})
    for key, size in DESIGN_SIZES.items():
        full = render_design(key, stats, names, GUILD_NAME, watermark="FAKE DATA")
        blank = render_design(key, empty, guarded, "Empty guild")
        full_image = _open(full)
        blank_image = _open(blank)
        assert full_image.size == size
        assert blank_image.size == size
        assert len(full) > 8000
        assert len(blank) > 8000
        assert full != blank
        if key == "D":
            assert full_image.size == (1600, 900)
            assert full_image.size[0] > full_image.size[1]
        else:
            assert full_image.size[0] >= 1280
            assert full_image.size[1] >= 1400


def test_missing_user_names_and_empty_stats_render_cleanly(tmp_path_factory):
    stats, names, empty = build_preview(tmp_path_factory.mktemp("hidden") / "weekly_stats.sqlite3")
    hidden = _HiddenNames(dict(names.channels), dict(names.emojis))
    no_users = CardNames(dict(names.channels), {}, dict(names.emojis))
    for key in DESIGN_SIZES:
        _open(render_design(key, stats, no_users, GUILD_NAME))
        _open(render_design(key, empty, hidden, GUILD_NAME))
    assert render_stats_card(empty, hidden, GUILD_NAME) == render_design("A", empty, hidden, GUILD_NAME)


def test_preview_week_follows_a_server_day(tmp_path_factory):
    stats, _names, _empty = build_preview(tmp_path_factory.mktemp("shape") / "weekly_stats.sqlite3")
    heat = stats.heatmap
    quiet = sum(heat[day][hour] for day in range(7) for hour in range(3, 9))
    peak = sum(heat[day][hour] for day in range(7) for hour in range(20, 23))
    assert peak > quiet * 3
    columns = [tuple(heat[day][hour] for day in range(7)) for hour in range(24)]
    assert len(set(columns)) >= 20
    weekend_afternoon = sum(heat[day][hour] for day in (5, 6) for hour in range(12, 18))
    weekday_afternoon = sum(heat[day][hour] for day in range(5) for hour in range(12, 18))
    assert weekend_afternoon / 2 > weekday_afternoon / 5
    late_weekend = sum(heat[day][hour] for day in (4, 5) for hour in (21, 22, 23))
    late_week = sum(heat[day][hour] for day in range(4) for hour in (21, 22, 23))
    assert late_weekend / 2 > late_week / 4

    voice = stats.voice_heatmap
    evening = sum(voice[day][hour] for day in range(7) for hour in (19, 20, 21, 22, 23, 0))
    morning = sum(voice[day][hour] for day in range(7) for hour in range(3, 12))
    afternoon = sum(voice[day][hour] for day in (5, 6) for hour in range(13, 18))
    assert evening > max(1, morning) * 3
    assert afternoon > 0

    image = stats.imagegen
    assert image.avg_seconds is not None and 25 <= image.avg_seconds <= 30
    assert image.success_rate is not None and 0.92 <= image.success_rate <= 0.96
    assert "krea2_identity_edit" in {row.key for row in image.models}
    assert any(row.weekly > 0 for row in image.resolutions)
    assert any(row.weekly > 0 for row in image.steps)


def test_heatmap_cells_stay_discrete_and_zero_is_darker():
    stops = [(20, 28, 48), (16, 90, 110), (20, 170, 160), (80, 220, 190), (190, 240, 100)]
    assert heat_color(0, 40, stops) == stops[0]
    assert heat_color(1, 40, stops) != stops[0]
    grid = [[0] * 24 for _ in range(7)]
    grid[0][2] = 1
    grid[0][4] = 40
    grid[3][8] = 12
    box = (8, 8, 892, 312)
    canvas = Canvas((900, 320), (9, 11, 16))
    draw_heatmap(canvas, box, grid, stops, font("medium", 14), (160, 168, 184), gutter_left=52, gutter_bottom=28, gap=3)
    origin_x, origin_y, cell_w, cell_h, gap = heat_geometry(box, gutter_left=52, gutter_bottom=28, gap=3)

    def pixel(day: int, hour: int):
        left = origin_x + hour * (cell_w + gap)
        top = origin_y + day * (cell_h + gap)
        return canvas.image.getpixel((left + cell_w // 2, top + cell_h // 2))[:3]

    assert pixel(0, 0) != pixel(0, 2)
    assert pixel(0, 2) != pixel(0, 4)
    gap_x = origin_x + cell_w + gap // 2
    gap_y = origin_y + cell_h // 2
    assert canvas.image.getpixel((gap_x, gap_y))[:3] == (9, 11, 16)


def test_short_lists_share_the_long_list_scale():
    top = [Row("/imagegen", 92, 140), Row("/play", 71, 137)]
    bottom = [Row("!sync", 1, 4), Row("!statscard", 2, 8)]
    peak = metric_peak(bottom, "weekly", metric_peak(top, "weekly"))
    assert peak == 92
    assert bar_fill_width(2, peak, 200) < 20
    assert bar_fill_width(92, peak, 200) == 200
    reactions = [Row("joy", 180, 440)]
    rare = [Row(":kekw:", 14, 62)]
    emoji_peak = metric_peak(rare, "all_time", metric_peak(reactions, "all_time"))
    assert emoji_peak == 440
    assert bar_fill_width(62, emoji_peak, 200) < 40


def test_weekly_and_alltime_cards_are_distinct_pngs(tmp_path_factory):
    stats, names, empty = build_preview(tmp_path_factory.mktemp("split") / "weekly_stats.sqlite3")
    hidden = _HiddenNames(names.channels, names.emojis)
    weekly = _open(render_stats_card(stats, names, GUILD_NAME))
    same = _open(render_design("A", stats, names, GUILD_NAME))
    assert list(weekly.getdata()) == list(same.getdata())
    alltime = _open(render_alltime_card(stats, names, GUILD_NAME))
    blank = _open(render_alltime(empty, hidden, "Empty guild"))
    assert weekly.size == DESIGN_A_SIZE == (1440, 2108)
    assert alltime.size == blank.size == DESIGN_A_ALLTIME_SIZE == (1440, 2456)
    assert weekly.size != alltime.size
    assert list(weekly.getdata()) != list(alltime.getdata())
    # Header rule: indigo border on the weekly card, gold on the all-time card.
    assert weekly.getpixel((40, 114))[:3] != alltime.getpixel((40, 114))[:3]
    assert alltime.getpixel((40, 114))[0] > alltime.getpixel((40, 114))[2]
    render_alltime(empty, _Guard(channels=names.channels, emojis=names.emojis, users={7: "LeakUser7"}), "Empty guild")


def test_card_names_mapping_is_not_required_for_users(tmp_path_factory):
    _stats, names, empty = build_preview(tmp_path_factory.mktemp("guard") / "weekly_stats.sqlite3")
    guarded = _Guard({"channels": names.channels, "emojis": names.emojis, "users": {7: "LeakUser7"}})
    for key in DESIGN_SIZES:
        _open(render_design(key, empty, guarded, "Empty guild"))
        _open(render_design(key, empty, CardNames(names.channels, {7: "LeakUser7"}, names.emojis), "Empty guild"))


def _tiny_avatar_png(color: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (32, 32), color)
    ImageDraw.Draw(img).ellipse((4, 4, 28, 28), fill=(255, 255, 255))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_format_voice_duration():
    assert format_voice_duration(0) == "0m"
    assert format_voice_duration(42) == "42m"
    assert format_voice_duration(60) == "1h 00m"
    assert format_voice_duration(185) == "3h 05m"
    assert format_voice_duration(60005) == "1,000h 05m"


def test_design_a_member_leaderboards_weekly_and_alltime(tmp_path_factory, monkeypatch):
    stats, names, _empty = build_preview(tmp_path_factory.mktemp("members") / "weekly_stats.sqlite3")
    active = tuple(
        MemberCount(100 + i, 500 - i * 35, 100 - i * 8, 200 - i * 15)
        for i in range(10)
    )
    voice = tuple(
        MemberCount(200 + i, 30 - i * 2, 10 - i, 305 - i * 28)
        for i in range(10)
    )
    alltime_active = tuple(
        MemberCount(m.user_id, m.messages * 10, m.reactions * 10, m.voice_minutes * 10)
        for m in active
    )
    alltime_voice = tuple(
        MemberCount(m.user_id, m.messages * 5, m.reactions * 5, m.voice_minutes * 12)
        for m in voice
    )
    populated = replace(
        stats,
        top_active_members=active,
        top_active_members_all_time=alltime_active,
        top_voice_members=voice,
        top_voice_members_all_time=alltime_voice,
    )
    no_members = replace(
        stats,
        top_active_members=(),
        top_active_members_all_time=(),
        top_voice_members=(),
        top_voice_members_all_time=(),
    )
    users = {
        100: "🔥 Commander Shepard ⭐",
        101: "ExtremelyLongNicknameThatDefinitelyNeedsAnEllipsisToFitInThePanel12345",
        102: "Ada",
        103: "Mina",
        104: "Jax 🍕 Party",
        105: "Kaelen",
        106: "Sora",
        107: "Bramble",
        108: "Vex",
        # 109 intentionally omitted -> "Former member"
        200: "VoiceLeader",
        201: "LongVoiceNicknameThatAlsoGetsTruncatedCleanlyWithoutClipping12345",
        202: "🎤 Singer",
        203: "Niko",
        204: "Pip",
        205: "Wren",
        206: "Rowan",
        207: "Ash",
        208: "Lark",
        209: "Fern",
    }
    avatars = {
        100: _tiny_avatar_png((80, 120, 220)),
        101: _tiny_avatar_png((200, 80, 120)),
        102: b"corrupt-avatar-bytes",
        200: _tiny_avatar_png((40, 180, 190)),
        202: _tiny_avatar_png((220, 170, 60)),
    }
    card_names = CardNames(names.channels, users, names.emojis, avatars)

    weekly_png = render_stats_card(populated, card_names, GUILD_NAME)
    alltime_png = render_alltime_card(populated, card_names, GUILD_NAME)
    empty_members_weekly = render_stats_card(no_members, card_names, GUILD_NAME)
    empty_members_alltime = render_alltime_card(no_members, card_names, GUILD_NAME)

    assert _open(weekly_png).size == DESIGN_A_SIZE
    assert _open(alltime_png).size == DESIGN_A_ALLTIME_SIZE
    assert _open(empty_members_weekly).size == DESIGN_A_SIZE
    assert _open(empty_members_alltime).size == DESIGN_A_ALLTIME_SIZE
    assert weekly_png != empty_members_weekly
    assert alltime_png != empty_members_alltime

    # Also exercise emoji-to-Unicode-name fallback when no emoji font is available.
    monkeypatch.setattr(stats_common, "emoji_glyph", lambda _cluster, _size: None)
    fallback_weekly = render_stats_card(populated, card_names, GUILD_NAME)
    assert _open(fallback_weekly).size == DESIGN_A_SIZE


def test_draw_avatar_photo_monogram_and_corrupt():
    bg = (18, 22, 32)
    canvas = Canvas((120, 40), bg)
    draw_avatar(canvas, (4, 6, 32, 34), _tiny_avatar_png((220, 60, 60)), "Ada", 1)
    draw_avatar(canvas, (44, 6, 72, 34), None, "Ada", 2)
    draw_avatar(canvas, (84, 6, 112, 34), b"not-an-image", "🔥", 3)
    # Corners of each 28x28 avatar box stay background (circular crop).
    assert canvas.image.getpixel((4, 6))[:3] == bg
    assert canvas.image.getpixel((44, 6))[:3] == bg
    assert canvas.image.getpixel((84, 6))[:3] == bg
    # Centers are drawn (not background).
    assert canvas.image.getpixel((18, 20))[:3] != bg
    assert canvas.image.getpixel((58, 20))[:3] != bg
    assert canvas.image.getpixel((98, 20))[:3] != bg


def test_design_a_footer_copy():
    expected = "Counts only. Message text and prompts are not stored."
    assert FOOTER == expected
    source = inspect.getsource(design_a)
    assert expected in source
    assert "Aggregate counts only." not in source


def test_prepare_weekly_and_alltime_view_plumbing(tmp_path):
    from datetime import date, timedelta

    base_stats, names, _empty = build_preview(tmp_path / "weekly_stats.sqlite3")
    start = date(2026, 8, 10)
    history = tuple(
        WeekPoint(
            week_start=start + timedelta(weeks=idx),
            messages=100 + idx,
            reactions=20 + idx,
            active_members=10 + idx,
            commands=5 + idx,
        )
        for idx in range(15)
    )
    image = replace(
        base_stats.imagegen,
        avg_seconds_all_time=6.25,
        resolutions_all_time=(DimCount("1024x1024", 0, 12), DimCount("832x1216", 3, 8)),
        steps_all_time=(DimCount("20", 0, 15),),
    )
    stats = replace(
        base_stats,
        week_start=history[-1].week_start,
        earliest_week=start,
        live_since=date(2026, 11, 19),
        imagegen_since=date(2025, 5, 1),
        active_members_all_time=87,
        week_history=history,
        imagegen=image,
    )

    weekly_view = prepare(stats, names, GUILD_NAME, scope="weekly")
    assert len(weekly_view.history_messages) == 12
    assert len(weekly_view.history_reactions) == 12
    assert len(weekly_view.history_members) == 12
    assert weekly_view.history_messages[0] == 103
    assert weekly_view.history_messages[-1] == 114
    assert weekly_view.trend_left == "Aug 31, 2026"
    assert weekly_view.trend_right == weekly_view.week
    assert weekly_view.commands_total == stats.commands_weekly
    assert weekly_view.voice_minutes == stats.voice_minutes
    assert weekly_view.image_timed_since == ""

    alltime_view = prepare(stats, names, GUILD_NAME, scope="all_time")
    assert len(alltime_view.history_messages) == 15
    assert alltime_view.trend_left == alltime_view.earliest
    assert alltime_view.trend_right == alltime_view.week
    assert alltime_view.commands_total == stats.commands_all_time
    assert alltime_view.voice_minutes == stats.voice_minutes_all_time
    assert alltime_view.voice_all_time == stats.voice_minutes_all_time
    assert alltime_view.avg_seconds == 6.25
    assert alltime_view.resolutions == [("1024x1024", 12), ("832x1216", 8)]
    assert alltime_view.steps == [("20", 15)]
    assert alltime_view.image_runs == image.generation_count_all_time
    assert alltime_view.image_timed_since == alltime_view.tracking_since
    assert [kpi.label for kpi in alltime_view.kpis] == [
        "Messages",
        "Reactions",
        "Active members",
        "Voice minutes",
        "Image gens",
    ]
    assert all(kpi.hide_delta and kpi.delta == "" for kpi in alltime_view.kpis)
    assert [kpi.current for kpi in alltime_view.kpis] == [
        stats.messages_all_time,
        stats.reactions_all_time,
        87,
        stats.voice_minutes_all_time,
        image.generation_count_all_time,
    ]
    assert [kpi.caption for kpi in alltime_view.kpis] == [
        "since Aug 10, 2026",
        "since Aug 10, 2026",
        "unique members, all time",
        "tracking since Nov 19, 2026",
        "since May 1, 2025",
    ]

    no_img_since = prepare(replace(stats, imagegen_since=None), names, GUILD_NAME, scope="all_time")
    assert no_img_since.kpis[4].caption == "tracking since Nov 19, 2026"


def test_draw_kpi_caption_rendering():
    def render_tile(kpi: Kpi) -> bytes:
        canvas = Canvas((220, 100), (24, 28, 40))
        draw_kpi(
            canvas,
            (0, 0, 220, 100),
            kpi,
            label_font=font("medium", 12),
            value_font=font("bold", 28),
            delta_font=font("semibold", 13),
            ink=(240, 240, 240),
            muted=(150, 155, 165),
            up=(100, 200, 120),
            down=(220, 100, 100),
            accent=(230, 150, 70),
        )
        return canvas.png()

    no_cap = render_tile(Kpi("Messages", 1234, None, hide_delta=True))
    with_cap = render_tile(Kpi("Messages", 1234, None, hide_delta=True, caption="since Jan 10, 2022"))
    long_cap = render_tile(
        Kpi("Messages", 1234, None, hide_delta=True, caption="a very long caption that should truncate cleanly")
    )
    assert with_cap != no_cap
    assert long_cap != no_cap

    # Existing KPIs with a delta and no caption render identically.
    with_delta_a = render_tile(Kpi("Messages", 1234, 1000))
    with_delta_b = render_tile(Kpi("Messages", 1234, 1000, caption="ignored"))
    assert with_delta_a == with_delta_b


def test_design_a_shared_layout_weekly_and_alltime(tmp_path, monkeypatch):
    from datetime import date, timedelta

    base_stats, names, _empty = build_preview(tmp_path / "weekly_stats.sqlite3")
    start = date(2026, 8, 10)
    history = tuple(
        WeekPoint(
            week_start=start + timedelta(weeks=idx),
            messages=200 + idx * 30,
            reactions=40 + idx * 5,
            active_members=15 + idx,
            commands=10 + idx,
        )
        for idx in range(15)
    )
    image = replace(
        base_stats.imagegen,
        avg_seconds_all_time=21.5,
        resolutions_all_time=(DimCount("1024x1024", 4, 50), DimCount("832x1216", 2, 20)),
        steps_all_time=(DimCount("28", 4, 45), DimCount("8", 2, 25)),
    )
    populated = replace(
        base_stats,
        week_start=history[-1].week_start,
        earliest_week=start,
        live_since=date(2026, 11, 19),
        imagegen_since=date(2025, 5, 1),
        active_members_all_time=99,
        week_history=history,
        imagegen=image,
    )

    assert len(prepare(populated, names, GUILD_NAME, scope="weekly").kpis) == 5
    assert len(prepare(populated, names, GUILD_NAME, scope="all_time").kpis) == 5

    weekly_img = _open(render_stats_card(populated, names, GUILD_NAME))
    alltime_img = _open(render_alltime_card(populated, names, GUILD_NAME))
    assert weekly_img.size == DESIGN_A_SIZE
    assert alltime_img.size == DESIGN_A_ALLTIME_SIZE

    # All-time render with no image timing and no voice data still succeeds.
    no_timing_or_voice = replace(
        populated,
        voice_minutes_all_time=0,
        top_voice_channels_all_time=(),
        voice_heatmap_all_time=None,
        imagegen=replace(
            image,
            avg_seconds_all_time=None,
            resolutions_all_time=(),
            steps_all_time=(),
        ),
    )
    empty_subpanels_img = _open(render_alltime_card(no_timing_or_voice, names, GUILD_NAME))
    assert empty_subpanels_img.size == DESIGN_A_ALLTIME_SIZE

    # Dead channels panel is present on weekly and absent on all-time.
    assert populated.dead_channels
    assert prepare(populated, names, GUILD_NAME, scope="all_time").dead_channels == []

    seen_titles: list[tuple[str, str]] = []
    real_rows = design_a._rows

    def spy_rows(canvas, box, rows, title, color, **extra):
        seen_titles.append((extra.get("metric", "weekly"), title))
        return real_rows(canvas, box, rows, title, color, **extra)

    monkeypatch.setattr(design_a, "_rows", spy_rows)
    _open(render_stats_card(populated, names, GUILD_NAME))
    weekly_titles = [t for _m, t in seen_titles]
    seen_titles.clear()
    _open(render_alltime_card(populated, names, GUILD_NAME))
    alltime_titles = [t for _m, t in seen_titles]

    for omitted in ("LEAST-USED EMOJIS", "QUIET CHANNELS", "DEAD CHANNELS", "LEAST-USED COMMANDS"):
        assert omitted not in weekly_titles
    assert "DEAD CHANNELS" not in alltime_titles
    for alltime_only in ("LEAST-USED EMOJIS", "QUIET CHANNELS", "LEAST-USED COMMANDS"):
        assert alltime_only in alltime_titles
    assert "12-WEEK TREND" != "WEEKLY TREND"
    for shared in ("TOP CHANNELS", "MOST USED EMOJIS", "TOP BOT COMMANDS"):
        assert shared in weekly_titles
        assert shared in alltime_titles


def test_format_activity_subtitle_and_prepare(tmp_path):
    assert format_activity_subtitle(15289, 12) == "15,289 msgs · 12 reacts"
    assert format_activity_subtitle(15289, 0) == "15,289 msgs"
    assert format_activity_subtitle(0, 12) == "12 reacts"
    assert format_activity_subtitle(0, 0) == ""

    base_stats, names, _empty = build_preview(tmp_path / "preview.sqlite3")
    stats = replace(
        base_stats,
        top_active_members=(
            MemberCount(user_id=1, messages=15289, reactions=12, voice_minutes=0),
            MemberCount(user_id=2, messages=15289, reactions=0, voice_minutes=0),
            MemberCount(user_id=3, messages=0, reactions=12, voice_minutes=0),
        ),
    )
    view = prepare(stats, names, GUILD_NAME, scope="weekly")
    assert [row.subtitle for row in view.top_active_members] == [
        "15,289 msgs · 12 reacts",
        "15,289 msgs",
        "12 reacts",
    ]
