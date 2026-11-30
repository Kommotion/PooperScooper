"""Design A. Dark analytics dashboard in the Grafana / Vercel style."""

from __future__ import annotations

from cogs.utils.stats_designs._common import (
    EMPTY,
    Canvas,
    chart_donut,
    chart_stacked,
    chart_trends,
    Row,
    draw_heat_legend,
    draw_heatmap,
    draw_hour_bars,
    draw_kpi,
    draw_legend,
    draw_member_rows,
    draw_metric_rows,
    draw_watermark,
    fit,
    font,
    fmt,
    hsplit,
    model_colors,
    outcome_segments,
    percent,
    prepare,
    row_bar_max,
    seconds,
    vsplit,
)

WIDTH = 1440
M = 24
G = 12
HEADER = 100
KPI_H = 122
CHART_H = 430
HEAT_H = 268
MEMBERS_H = 412
MID_H = 312
LOW_H = 336
FOOT = 20
ALLTIME_HEIGHT = M + HEADER + G + KPI_H + G + CHART_H + G + HEAT_H + G + MEMBERS_H + G + MID_H + G + MID_H + G + LOW_H + G + FOOT + M
HEIGHT = ALLTIME_HEIGHT - LOW_H - G
SIZE = (WIDTH, HEIGHT)
ALLTIME_SIZE = (WIDTH, ALLTIME_HEIGHT)

BG = (9, 11, 16)
PANEL = (18, 22, 32)
BORDER = (42, 49, 66)
INK = (244, 245, 247)
MUTED = (148, 156, 172)
ACCENT = (129, 140, 248)
GOLD = (251, 191, 36)
CYAN = (34, 211, 238)
GOOD = (52, 211, 153)
BAD = (248, 113, 113)
TRACK = (32, 38, 54)
# Zero is a dark navy cell. The ramp starts at teal so a count of 1 is not the empty color.
HEAT = [(26, 40, 68), (14, 92, 112), (16, 156, 150), (48, 214, 196), (186, 236, 96)]
MODELS = [(129, 140, 248), (34, 211, 238), (167, 139, 250), (52, 211, 153), (251, 191, 36), (251, 113, 133)]
OUTCOMES = {"kept": GOOD, "regen": ACCENT, "edit": CYAN, "error": BAD}


def _panel(canvas: Canvas, box) -> None:
    canvas.rounded(box, 14, PANEL, outline=BORDER, width=1)


def _rows(canvas, box, rows, title, color, **extra) -> None:
    options = dict(
        title=title,
        title_font=font("semibold", 15),
        label_font=font("regular", 14),
        value_font=font("medium", 13),
        ink=INK,
        muted=MUTED,
        bar=color,
        track=TRACK,
        title_fill=INK,
        bar_height=8,
        min_row=22,
        max_row=34,
        show_all_time=False,
    )
    options.update(extra)
    draw_metric_rows(canvas, box, rows, **options)


def _member_rows(canvas, box, rows, title, color, **extra) -> None:
    options = dict(
        title=title,
        title_font=font("semibold", 15),
        name_font=font("medium", 14),
        value_font=font("semibold", 14),
        rank_font=font("semibold", 13),
        sub_font=font("regular", 11),
        meta_font=font("regular", 14),
        ink=INK,
        muted=MUTED,
        bar=color,
        track=TRACK,
        border=BORDER,
        title_fill=INK,
        medal_colors=(GOLD, (192, 198, 210), (205, 127, 50)),
        pad=14,
        avatar_size=28,
        bar_height=7,
    )
    options.update(extra)
    draw_member_rows(canvas, box, rows, **options)


def _members_band(canvas: Canvas, y: int, view, active_color) -> None:
    active_box, voice_box = hsplit((M, y, WIDTH - M, y + MEMBERS_H), [1, 1], G)
    _panel(canvas, active_box)
    _panel(canvas, voice_box)
    _member_rows(
        canvas,
        active_box,
        view.top_active_members,
        "MOST ACTIVE",
        active_color,
        meta="messages + reactions",
        empty="No activity yet",
    )
    _member_rows(
        canvas,
        voice_box,
        view.top_voice_members,
        "MOST TIME IN VOICE",
        CYAN,
        meta="voice time",
        empty="No voice time yet",
    )


def _breakdown(canvas: Canvas, box, pairs, title, color, *, min_row: int = 18, max_row: int = 24) -> None:
    rows = [Row(str(label), int(value), int(value)) for label, value in pairs]
    _rows(
        canvas,
        box,
        rows,
        title,
        color,
        pad=12,
        min_row=min_row,
        max_row=max_row,
        show_all_time=False,
        show_columns=False,
        bar_height=6,
        title_font=font("semibold", 13),
        label_font=font("regular", 12),
        value_font=font("medium", 12),
    )


def _trend_panel(canvas: Canvas, box, view, accent, *, title: str | None = None) -> None:
    _panel(canvas, box)
    tx0, ty0, tx1, ty1 = box
    heading = title or ("WEEKLY TREND" if accent == GOLD else "12-WEEK TREND")
    title_face = font("semibold", 15)
    canvas.text((tx0 + 16, ty0 + 14), heading, title_face, INK)
    title_w = int(canvas.draw.textlength(heading, font=title_face))
    sub_x = tx0 + 16 + title_w + 14
    canvas.text(
        (sub_x, ty0 + 16),
        "each line scaled to its own peak",
        font("regular", 12),
        MUTED,
        max_width=max(40, tx1 - 16 - sub_x),
    )
    series = [
        (view.history_messages or [0], ACCENT),
        (view.history_reactions or [0], (251, 113, 133)),
        (view.history_members or [0], GOLD),
    ]
    chart = chart_trends(series, (max(1, tx1 - tx0 - 32), max(1, ty1 - ty0 - 78)), PANEL, BORDER)
    canvas.paste(chart, (tx0 + 16, ty0 + 42))
    legend = (("Messages", ACCENT), ("Reactions", (251, 113, 133)), ("Active members", GOLD))
    axis_font = font("medium", 12)
    legend_y = ty1 - 28
    left_label = view.trend_left
    right_label = view.trend_right
    left_w = int(canvas.draw.textlength(left_label, font=axis_font)) if left_label else 0
    right_w = int(canvas.draw.textlength(right_label, font=axis_font)) if right_label else 0
    if left_label:
        canvas.text((tx0 + 16, legend_y), left_label, axis_font, MUTED)
    if right_label:
        canvas.text((tx1 - 16, legend_y), right_label, axis_font, MUTED, anchor="rt")
    cursor = tx0 + 16 + (left_w + 18 if left_label else 0)
    right_limit = tx1 - 16 - (right_w + 18 if right_label else 0)
    for label, color in legend:
        label_w = int(canvas.draw.textlength(label, font=axis_font))
        if cursor + 18 + label_w > right_limit:
            break
        canvas.rounded((cursor, legend_y, cursor + 12, legend_y + 12), 2, color)
        canvas.text((cursor + 18, legend_y), label, axis_font, MUTED)
        cursor += 18 + label_w + 22


def _image_panel(canvas: Canvas, box, view, scope: str = "weekly") -> None:
    _panel(canvas, box)
    if scope == "all_time":
        x0, y0, x1, y1 = box
        pad = 16
        canvas.text((x0 + pad, y0 + 12), "IMAGE GENERATION", font("semibold", 15), INK)
        canvas.text((x0 + pad, y0 + 38), f"{view.image_runs:,}", font("bold", 32), INK)
        runs_cap = f"runs · since {view.imagegen_since}" if view.imagegen_since else "runs"
        canvas.text((x0 + pad, y0 + 74), runs_cap, font("medium", 13), MUTED, max_width=(x1 - x0) // 2)
        canvas.text((x1 - pad, y0 + 46), seconds(view.avg_seconds), font("bold", 24), CYAN, anchor="rt")
        avg_cap = f"avg time · since {view.image_timed_since}" if view.image_timed_since else "avg time"
        canvas.text((x1 - pad, y0 + 74), avg_cap, font("medium", 13), MUTED, anchor="rt", max_width=(x1 - x0) // 2)
        positive_models = [(str(label), int(count)) for label, count in (view.models or ()) if int(count) > 0]
        models_used = len({label for label, _ in positive_models})
        total_model_runs = sum(count for _, count in positive_models)
        val_font = font("semibold", 16)
        cells = hsplit((x0 + pad, y0 + 98, x1 - pad, y0 + 140), [0.9, 2.1], 10)
        canvas.text((cells[0][0], cells[0][1] + 2), "MODELS USED", font("medium", 11), MUTED, max_width=cells[0][2] - cells[0][0])
        canvas.text((cells[0][0], cells[0][1] + 18), f"{models_used:,}", val_font, INK, max_width=cells[0][2] - cells[0][0])
        top_cell = cells[1]
        canvas.text((top_cell[0], top_cell[1] + 2), "TOP MODEL", font("medium", 11), MUTED, max_width=top_cell[2] - top_cell[0])
        if positive_models and total_model_runs > 0:
            top_label, top_count = max(positive_models, key=lambda item: item[1])
            share_suffix = f" {round(100 * top_count / total_model_runs)}%"
            suffix_w = int(canvas.draw.textlength(share_suffix, font=val_font)) + 2
            fitted_label = fit(top_label, val_font, max(20, (top_cell[2] - top_cell[0]) - suffix_w))
            top_value = f"{fitted_label}{share_suffix}"
        else:
            top_value = "—"
        canvas.text((top_cell[0], top_cell[1] + 18), top_value, val_font, INK)
        if not view.resolutions and not view.steps:
            canvas.text(((x0 + x1) / 2, (y0 + 144 + y1 - 8) / 2), EMPTY, font("regular", 14), MUTED, anchor="mm")
            return
        if view.image_timed_since:
            canvas.text(
                (x0 + pad, y0 + 146),
                f"Breakdowns since {view.image_timed_since}",
                font("regular", 11),
                MUTED,
                max_width=x1 - x0 - 2 * pad,
            )
            detail_top = y0 + 162
        else:
            detail_top = y0 + 146
        left, right = hsplit((x0, detail_top, x1, y1), [1.15, 1], 0)
        _breakdown(canvas, left, view.resolutions, "RESOLUTION", CYAN, min_row=22, max_row=56)
        _breakdown(canvas, right, [(f"{name} steps", count) for name, count in view.steps], "STEPS", ACCENT, min_row=22, max_row=56)
        return
    summary, detail = vsplit(box, [198, 114], 0)
    x0, y0, x1, y1 = summary
    pad = 16
    canvas.text((x0 + pad, y0 + 12), "IMAGE GENERATION", font("semibold", 15), INK)
    canvas.text((x0 + pad, y0 + 38), percent(view.success_rate), font("bold", 32), INK)
    canvas.text((x0 + pad, y0 + 74), "success", font("medium", 13), MUTED)
    canvas.text((x1 - pad, y0 + 46), seconds(view.avg_seconds), font("bold", 24), CYAN, anchor="rt")
    canvas.text((x1 - pad, y0 + 74), "avg time", font("medium", 13), MUTED, anchor="rt")
    bar = (x0 + pad, y0 + 98, x1 - pad, y0 + 128)
    segments = outcome_segments(view, OUTCOMES)
    if sum(value for value, _color in segments) <= 0:
        canvas.text((x0 + pad, y0 + 104), EMPTY, font("regular", 14), MUTED)
    else:
        image = chart_stacked(segments, (max(1, bar[2] - bar[0]), max(1, bar[3] - bar[1])), PANEL)
        canvas.paste(image, (bar[0], bar[1]))
    stats = (
        ("Kept", view.kept, GOOD),
        ("Regen", view.regenerated, ACCENT),
        ("Edited", view.edited, CYAN),
        ("Errors", view.image_errors, BAD),
    )
    cells = hsplit((x0 + pad, y0 + 136, x1 - pad, y1 - 4), [1, 1, 1, 1], 8)
    for cell, (label, value, color) in zip(cells, stats):
        canvas.text((cell[0], cell[1] + 2), label.upper(), font("medium", 11), MUTED, max_width=cell[2] - cell[0])
        canvas.text((cell[0], cell[1] + 18), f"{value:,}", font("semibold", 16), color, max_width=cell[2] - cell[0])
    left, right = hsplit(detail, [1.15, 1], 0)
    _breakdown(canvas, left, view.resolutions, "RESOLUTION", CYAN)
    _breakdown(canvas, right, [(f"{name} steps", count) for name, count in view.steps], "STEPS", ACCENT)


def _voice_panel(canvas: Canvas, box, view, scope: str = "weekly") -> None:
    _panel(canvas, box)
    all_time = scope == "all_time"
    head_h = 94 if all_time and view.tracking_since else 78
    body_h = 228 - head_h
    head, body, hours = vsplit(box, [head_h, body_h, 84], 0)
    canvas.text((head[0] + 16, head[1] + 14), "VOICE", font("semibold", 15), INK)
    canvas.text((head[0] + 16, head[1] + 40), f"{view.voice_minutes:,} min", font("bold", 24), INK)
    suffix = "h all time" if all_time else "h this week"
    canvas.text(
        (head[2] - 16, head[1] + 48),
        f"{view.voice_minutes / 60:.1f} {suffix}",
        font("medium", 13),
        MUTED,
        anchor="rt",
        max_width=head[2] - head[0] - 180,
    )
    if all_time and view.tracking_since:
        canvas.text(
            (head[0] + 16, head[1] + 70),
            f"tracking since {view.tracking_since}",
            font("regular", 12),
            MUTED,
            max_width=head[2] - head[0] - 32,
        )
    metric = "all_time" if all_time else "weekly"
    if view.voice_channels:
        _rows(
            canvas,
            (body[0], body[1] - 8, body[2], body[3]),
            view.voice_channels,
            "Channels",
            CYAN,
            metric=metric,
            pad=12,
            min_row=22,
        )
    else:
        canvas.text(((body[0] + body[2]) / 2, (body[1] + body[3]) / 2), EMPTY, font("regular", 14), MUTED, anchor="mm")
    canvas.text((hours[0] + 16, hours[1] + 2), "HOURS (PT)", font("medium", 11), MUTED)
    draw_hour_bars(
        canvas,
        (hours[0] + 16, hours[1] + 20, hours[2] - 16, hours[3] - 14),
        view.voice_by_hour,
        CYAN,
        TRACK,
        colors=HEAT,
    )


def _donut_panel(canvas: Canvas, box, models, *, meta: str | None = None) -> None:
    _panel(canvas, box)
    x0, y0, x1, y1 = box
    title_w = (x1 - x0) - 32
    if meta:
        meta_font = font("regular", 14)
        meta_w = int(canvas.draw.textlength(meta, font=meta_font)) + 8
        canvas.text((x1 - 16, y0 + 14), meta, meta_font, MUTED, anchor="rt")
        title_w -= meta_w
    canvas.text((x0 + 16, y0 + 14), "MODEL MIX", font("semibold", 15), INK, max_width=max(20, title_w))
    body_top = y0 + 42
    body_bottom = y1 - 12
    legend_w = 168
    size = min(body_bottom - body_top, max(96, (x1 - x0) - 36 - legend_w))
    top = body_top + max(0, (body_bottom - body_top - size) // 2)
    colors = model_colors(len(models), MODELS)
    donut = chart_donut([value for _name, value in models], colors, size, PANEL)
    canvas.paste(donut, (x0 + 12, top))
    count = max(1, len(models))
    draw_legend(
        canvas,
        (x0 + 22 + size, top, x1 - 14, top + size),
        [(name, value, colors[index]) for index, (name, value) in enumerate(models)],
        font("regular", 14),
        INK,
        MUTED,
        row_h=size / count,
    )


def _render_card(view, scope: str, *, watermark: str | None = None) -> bytes:
    all_time = scope == "all_time"
    accent = GOLD if all_time else ACCENT
    metric = "all_time" if all_time else "weekly"

    size = ALLTIME_SIZE if all_time else SIZE
    canvas = Canvas(size, BG)
    mark_bg = (48, 36, 16) if all_time else (28, 34, 48)
    mark_border = GOLD if all_time else BORDER
    mark = draw_watermark(canvas, watermark, font("semibold", 12), INK, mark_bg, mark_border, margin=M)
    limit = mark[0] - 16
    eyebrow = "ALL TIME" if all_time else "THIS WEEK"
    right_head = f"since {view.earliest}" if all_time else view.week
    right_fill = GOLD if all_time else MUTED
    canvas.text((M, M + 6), eyebrow, font("medium", 13), accent)
    canvas.text((limit, M + 8), right_head, font("medium", 15), right_fill, anchor="rt", max_width=max(80, limit - M - 200))
    canvas.text((M, M + 36), view.guild, font("bold", 34), INK, max_width=WIDTH - 2 * M)
    canvas.draw.line(
        (M, M + HEADER - 10, WIDTH - M, M + HEADER - 10),
        fill=GOLD if all_time else BORDER,
        width=3 if all_time else 1,
    )

    y = M + HEADER + G
    tiles = hsplit((M, y, WIDTH - M, y + KPI_H), [1, 1, 1, 1, 1], G)
    for tile, kpi in zip(tiles, view.kpis):
        _panel(canvas, tile)
        draw_kpi(
            canvas,
            tile,
            kpi,
            label_font=font("medium", 12),
            value_font=font("bold", 30),
            delta_font=font("semibold", 14),
            ink=INK,
            muted=MUTED,
            up=GOOD,
            down=BAD,
            accent=accent,
        )

    y += KPI_H + G
    trend, channels = hsplit((M, y, WIDTH - M, y + CHART_H), [1.35, 1], G)
    _trend_panel(canvas, trend, view, accent, title="WEEKLY TREND" if all_time else "12-WEEK TREND")
    _panel(canvas, channels)
    _rows(
        canvas,
        channels,
        view.top_channels,
        "TOP CHANNELS",
        accent,
        meta="all time" if all_time else "messages",
        metric=metric,
    )

    y += CHART_H + G
    heat = (M, y, WIDTH - M, y + HEAT_H)
    _panel(canvas, heat)
    peak = max((value for row in view.heatmap for value in row), default=0)
    legend_left = draw_heat_legend(canvas, (WIDTH - M - 16, y + 24), HEAT, peak, font("medium", 12), MUTED)
    heat_title = "BUSIEST HOURS  ·  ALL TIME  ·  PT" if all_time else "BUSIEST HOURS  ·  PT"
    canvas.text((M + 16, y + 14), heat_title, font("semibold", 15), INK, max_width=max(80, legend_left - (M + 24)))
    draw_heatmap(
        canvas,
        (M + 16, y + 46, WIDTH - M - 16, y + HEAT_H - 12),
        view.heatmap,
        HEAT,
        font("medium", 12),
        MUTED,
        gutter_left=46,
        gutter_bottom=22,
        empty_font=font("regular", 14),
        empty_fill=MUTED,
    )

    y += HEAT_H + G
    _members_band(canvas, y, view, accent)

    y += MEMBERS_H + G
    if all_time:
        reactions, emojis, commands = hsplit((M, y, WIDTH - M, y + MID_H), [1, 1, 1], G)
        mid_panels = (reactions, emojis, commands)
    else:
        reactions, commands = hsplit((M, y, WIDTH - M, y + MID_H), [1, 1], G)
        mid_panels = (reactions, commands)
    for box in mid_panels:
        _panel(canvas, box)
    _rows(
        canvas,
        reactions,
        view.reactions,
        "MOST USED EMOJIS",
        (251, 113, 133),
        metric=metric,
        pad=12,
        min_row=20,
        max_row=40,
    )
    if all_time:
        _rows(
            canvas,
            emojis,
            view.least_emojis,
            "LEAST-USED EMOJIS",
            GOLD,
            metric=metric,
            pad=12,
            min_row=18,
            max_row=40,
            bar_scale=row_bar_max(view.reactions, metric),
        )
    _rows(
        canvas,
        commands,
        view.top_commands,
        "TOP BOT COMMANDS",
        CYAN,
        metric=metric,
        meta=f"{view.commands_total:,} total",
    )

    y += MID_H + G
    image, donut, voice = hsplit((M, y, WIDTH - M, y + MID_H), [1.15, 1.05, 1.15], G)
    models = fold_imagegen_models(view.models) if all_time else view.models
    _image_panel(canvas, image, view, scope=scope)
    _donut_panel(canvas, donut, models, meta="all time" if all_time else None)
    _voice_panel(canvas, voice, view, scope=scope)

    if all_time:
        y += MID_H + G
        quiet, least_commands = hsplit((M, y, WIDTH - M, y + LOW_H), [1, 1], G)
        for box in (quiet, least_commands):
            _panel(canvas, box)
        _rows(
            canvas,
            quiet,
            view.bottom_channels,
            "QUIET CHANNELS",
            (167, 139, 250),
            metric=metric,
            bar_scale=row_bar_max(view.top_channels, metric),
        )
        _rows(
            canvas,
            least_commands,
            view.bottom_commands,
            "LEAST-USED COMMANDS",
            GOLD,
            metric=metric,
            max_row=56,
            bar_scale=row_bar_max(view.top_commands, metric),
        )

    canvas.text((M, size[1] - M), "Counts only. Message text and prompts are not stored.", font("regular", 12), MUTED, anchor="lb")
    return canvas.png()


def render(stats, names, guild_name: str, *, watermark: str | None = None) -> bytes:
    view = prepare(stats, names, guild_name, least_metric="weekly")
    return _render_card(view, "weekly", watermark=watermark)


def fold_imagegen_models(pairs) -> list[tuple[str, int]]:
    """Top five all-time models, then one other row. Unknown stays its own line."""
    named: list[tuple[str, int]] = []
    unknown = 0
    for label, count in pairs or ():
        value = int(count)
        if value <= 0:
            continue
        text = str(label)
        if text == "unknown":
            unknown += value
        else:
            named.append((text, value))
    ranked = list(named)
    if unknown > 0:
        ranked.append(("unknown", unknown))
    ranked.sort(key=lambda item: item[1], reverse=True)
    top = ranked[:5]
    other = 0
    unknown_outside = 0
    folded: list[tuple[str, int]] = []
    for label, value in top:
        if label == "unknown":
            folded.append(("unknown", value))
        else:
            folded.append((label, value))
    for label, value in ranked[5:]:
        if label == "unknown":
            unknown_outside += value
        else:
            other += value
    if other > 0:
        folded.append(("other", other))
    if unknown_outside > 0:
        folded.append(("unknown", unknown_outside))
    return folded


def render_alltime(stats, names, guild_name: str, *, watermark: str | None = None) -> bytes:
    """All-time dashboard. Gold header so it is not the weekly card."""
    view = prepare(stats, names, guild_name, scope="all_time")
    return _render_card(view, "all_time", watermark=watermark)
