"""Pure-local Pillow renderer for Discord quote cards."""

from __future__ import annotations

import os
import re
import unicodedata
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

CARD_WIDTH = 1000
CARD_HEIGHT = 420
AVATAR_WIDTH = 480
AVATAR_SOLID_END = 40

TEXT_LEFT = 455
TEXT_RIGHT = 950
TEXT_WIDTH = TEXT_RIGHT - TEXT_LEFT
VERTICAL_MARGIN = 44

BG_COLOR = (20, 21, 24)
AVATAR_BACKDROP_COLOR = (36, 38, 44)
QUOTE_MARK_COLOR = (54, 57, 67)
QUOTE_TEXT_COLOR = (242, 243, 245)
AUTHOR_NAME_COLOR = (230, 232, 237)
META_TEXT_COLOR = (142, 146, 155)
ACCENT_RULE_COLOR = (74, 78, 90)

QUOTE_FONT_SIZES = (42, 38, 34, 30, 27, 24, 22)
AUTHOR_FONT_SIZE = 22
META_FONT_SIZE = 16
QUOTE_MARK_SIZE = 132

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ASSETS_FONTS_DIR = _PROJECT_ROOT / "assets" / "fonts"
_WIN_FONTS_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"

_SERIF_FONT_CANDIDATES = (
    _WIN_FONTS_DIR / "georgia.ttf",
    Path(r"C:\Windows\Fonts\georgia.ttf"),
    _WIN_FONTS_DIR / "georgiai.ttf",
    Path(r"C:\Windows\Fonts\georgiai.ttf"),
    _WIN_FONTS_DIR / "times.ttf",
    Path(r"C:\Windows\Fonts\times.ttf"),
    _ASSETS_FONTS_DIR / "Inter-Regular.ttf",
    _ASSETS_FONTS_DIR / "Inter-Medium.ttf",
    _WIN_FONTS_DIR / "segoeui.ttf",
    Path(r"C:\Windows\Fonts\arial.ttf"),
)

_SANS_SEMIBOLD_CANDIDATES = (
    _ASSETS_FONTS_DIR / "Inter-SemiBold.ttf",
    _ASSETS_FONTS_DIR / "Inter-Bold.ttf",
    _ASSETS_FONTS_DIR / "Inter-Medium.ttf",
    _WIN_FONTS_DIR / "seguisb.ttf",
    _WIN_FONTS_DIR / "segoeui.ttf",
    Path(r"C:\Windows\Fonts\arial.ttf"),
)

_SANS_REGULAR_CANDIDATES = (
    _ASSETS_FONTS_DIR / "Inter-Regular.ttf",
    _ASSETS_FONTS_DIR / "Inter-Medium.ttf",
    _WIN_FONTS_DIR / "segoeui.ttf",
    Path(r"C:\Windows\Fonts\arial.ttf"),
)

_EMOJI_FONT_CANDIDATES = (
    _WIN_FONTS_DIR / "seguiemj.ttf",
    Path(r"C:\Windows\Fonts\seguiemj.ttf"),
)

_CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_~]+):\d+>")
_EMOJI_JOINERS = frozenset("\u200d\ufe0f\ufe0e\u20e3")

_FONT_CACHE: dict[tuple[str, int], ImageFont.ImageFont] = {}
_EMOJI_FONT_CACHE: dict[int, ImageFont.ImageFont | None] = {}
_MEASURE_DRAW = ImageDraw.Draw(Image.new("RGB", (1, 1)))


def _load_font_from(
    candidates: tuple[Path, ...],
    size: int,
    cache_key: str,
) -> ImageFont.ImageFont:
    key = (cache_key, int(size))
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    for path in candidates:
        try:
            if path.is_file():
                font = ImageFont.truetype(str(path), int(size))
                _FONT_CACHE[key] = font
                return font
        except OSError:
            continue
    try:
        font = ImageFont.load_default(size=int(size))
    except TypeError:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _quote_font(size: int) -> ImageFont.ImageFont:
    return _load_font_from(_SERIF_FONT_CANDIDATES, size, "serif")


def _author_font(size: int) -> ImageFont.ImageFont:
    return _load_font_from(_SANS_SEMIBOLD_CANDIDATES, size, "sans_semibold")


def _meta_font(size: int) -> ImageFont.ImageFont:
    return _load_font_from(_SANS_REGULAR_CANDIDATES, size, "sans_regular")


def _emoji_font(size: int) -> ImageFont.ImageFont | None:
    size_int = int(size)
    if size_int in _EMOJI_FONT_CACHE:
        return _EMOJI_FONT_CACHE[size_int]
    for path in _EMOJI_FONT_CANDIDATES:
        try:
            if path.is_file():
                font = ImageFont.truetype(str(path), size_int)
                _EMOJI_FONT_CACHE[size_int] = font
                return font
        except (OSError, TypeError, ValueError):
            continue
    _EMOJI_FONT_CACHE[size_int] = None
    return None


def sanitize_quote_text(text: str) -> str:
    """Normalize line endings and replace custom Discord emoji tokens with :name:."""
    raw = str(text or "")
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    return _CUSTOM_EMOJI_RE.sub(r":\1:", normalized).strip()


def _is_emoji_char(char: str) -> bool:
    code = ord(char)
    if 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF:
        return True
    if 0x2300 <= code <= 0x23FF or 0x2B00 <= code <= 0x2BFF:
        return True
    if 0x1F1E6 <= code <= 0x1F1FF:
        return True
    return unicodedata.category(char) == "So" and code > 255


def _leading_emoji_cluster(text: str) -> str:
    """Return the emoji grapheme cluster at the start of text, or an empty string."""
    if not text:
        return ""
    if text[0] in "0123456789#*" and "\u20e3" in text[:3]:
        return text[: text.index("\u20e3") + 1]
    if not _is_emoji_char(text[0]):
        return ""
    end = 0
    for index, char in enumerate(text):
        code = ord(char)
        if (
            _is_emoji_char(char)
            or char in _EMOJI_JOINERS
            or 0x1F3FB <= code <= 0x1F3FF
        ):
            end = index + 1
            continue
        break
    return text[:end]


def _split_runs(text: str) -> list[tuple[str, bool]]:
    """Split text into contiguous (segment, is_emoji) runs."""
    runs: list[tuple[str, bool]] = []
    plain: list[str] = []

    def flush() -> None:
        if plain:
            runs.append(("".join(plain), False))
            plain.clear()

    index = 0
    while index < len(text):
        cluster = _leading_emoji_cluster(text[index:])
        if cluster:
            flush()
            runs.append((cluster, True))
            index += len(cluster)
            continue
        plain.append(text[index])
        index += 1
    flush()
    return runs


def _iter_clusters(text: str) -> list[str]:
    """Tokenize text into characters and whole emoji clusters for safe hard-breaking."""
    clusters: list[str] = []
    index = 0
    while index < len(text):
        cluster = _leading_emoji_cluster(text[index:])
        if cluster:
            clusters.append(cluster)
            index += len(cluster)
        else:
            clusters.append(text[index])
            index += 1
    return clusters


def measure_mixed_text(
    text: str,
    font: ImageFont.ImageFont,
    emoji_font: ImageFont.ImageFont | None = None,
) -> float:
    """Measure the rendered pixel width of text containing optional Unicode emoji."""
    if not text:
        return 0.0
    if emoji_font is None:
        return float(_MEASURE_DRAW.textlength(text, font=font))
    total = 0.0
    for segment, is_emoji in _split_runs(text):
        active_font = emoji_font if is_emoji else font
        total += float(_MEASURE_DRAW.textlength(segment, font=active_font))
    return total


def _hard_break_word(
    word: str,
    font: ImageFont.ImageFont,
    max_width: int,
    emoji_font: ImageFont.ImageFont | None = None,
) -> list[str]:
    """Break an overlong single word into chunks that each fit within max_width."""
    chunks: list[str] = []
    current = ""
    for cluster in _iter_clusters(word):
        candidate = current + cluster
        if current and measure_mixed_text(candidate, font, emoji_font) > max_width:
            chunks.append(current)
            current = cluster
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def wrap_quote_text(
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    *,
    emoji_font: ImageFont.ImageFont | None = None,
) -> list[str]:
    """Word-wrap quote text within max_width, preserving explicit newlines and breaking long words."""
    max_width = max(1, int(max_width))
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = normalized.split("\n")
    lines: list[str] = []

    for paragraph in paragraphs:
        if not paragraph.strip():
            lines.append("")
            continue
        words = paragraph.split()
        current = ""
        for word in words:
            candidate = f"{current} {word}" if current else word
            if measure_mixed_text(candidate, font, emoji_font) <= max_width:
                current = candidate
                continue

            if current:
                lines.append(current)
                current = ""

            if measure_mixed_text(word, font, emoji_font) <= max_width:
                current = word
            else:
                broken = _hard_break_word(word, font, max_width, emoji_font)
                lines.extend(broken[:-1])
                current = broken[-1] if broken else ""

        if current:
            lines.append(current)

    return lines or [""]


def _fit_single_line(
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    *,
    emoji_font: ImageFont.ImageFont | None = None,
    ellipsis: str = "…",
    force_ellipsis: bool = False,
) -> str:
    """Truncate a single line with an ellipsis so it fits within max_width."""
    if not force_ellipsis and measure_mixed_text(text, font, emoji_font) <= max_width:
        return text
    clusters = _iter_clusters(text.rstrip() if force_ellipsis else text)
    while clusters:
        candidate = "".join(clusters).rstrip() + ellipsis
        if measure_mixed_text(candidate, font, emoji_font) <= max_width:
            return candidate
        clusters.pop()
    return ellipsis


def _truncate_lines(
    lines: list[str],
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
    *,
    emoji_font: ImageFont.ImageFont | None = None,
) -> list[str]:
    ellipsis = "…"
    if max_lines <= 0:
        return [ellipsis]
    if len(lines) <= max_lines:
        return lines
    kept = list(lines[:max_lines])
    last = kept[-1].rstrip()
    if not last:
        kept[-1] = ellipsis
        return kept
    kept[-1] = _fit_single_line(
        last,
        font,
        max_width,
        emoji_font=emoji_font,
        ellipsis=ellipsis,
        force_ellipsis=True,
    )
    return kept


def _emoji_draw_y(
    y: float,
    cluster: str,
    text_font: ImageFont.ImageFont,
    emoji_font: ImageFont.ImageFont,
) -> float:
    try:
        text_box = text_font.getbbox("Ag")
        emoji_box = emoji_font.getbbox(cluster)
        text_mid = (text_box[1] + text_box[3]) / 2.0
        emoji_mid = (emoji_box[1] + emoji_box[3]) / 2.0
        return y + (text_mid - emoji_mid)
    except (OSError, ValueError, TypeError):
        return float(y)


def _draw_mixed_line(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: ImageFont.ImageFont,
    fill: tuple[int, int, int],
    *,
    emoji_font: ImageFont.ImageFont | None = None,
) -> None:
    if not text:
        return
    if emoji_font is None:
        draw.text((x, y), text, font=font, fill=fill)
        return

    cursor_x = float(x)
    for segment, is_emoji in _split_runs(text):
        if is_emoji:
            try:
                ey = _emoji_draw_y(y, segment, font, emoji_font)
                draw.text(
                    (cursor_x, ey),
                    segment,
                    font=emoji_font,
                    fill=fill,
                    embedded_color=True,
                )
                cursor_x += float(draw.textlength(segment, font=emoji_font))
                continue
            except Exception:
                pass
        draw.text((cursor_x, y), segment, font=font, fill=fill)
        cursor_x += float(draw.textlength(segment, font=font))


def _make_placeholder_avatar() -> Image.Image:
    """Create a neutral grayscale portrait placeholder when avatar bytes are unavailable."""
    gray = Image.new("L", (AVATAR_WIDTH, CARD_HEIGHT), 48)
    draw = ImageDraw.Draw(gray)
    for y in range(CARD_HEIGHT):
        shade = int(58 - (y / CARD_HEIGHT) * 20)
        draw.line([(0, y), (AVATAR_WIDTH, y)], fill=shade)

    cx = int(AVATAR_WIDTH * 0.42)
    head_r = 66
    head_cy = 152
    draw.ellipse(
        (cx - head_r, head_cy - head_r, cx + head_r, head_cy + head_r),
        fill=94,
    )
    draw.ellipse(
        (cx - 135, head_cy + head_r + 18, cx + 135, CARD_HEIGHT + 120),
        fill=84,
    )
    return gray


def _prepare_grayscale_avatar(avatar_bytes: bytes | None) -> Image.Image:
    """Load avatar bytes into a fitted grayscale image, falling back to a neutral placeholder."""
    if not avatar_bytes:
        return _make_placeholder_avatar()
    try:
        with Image.open(BytesIO(avatar_bytes)) as opened:
            opened.load()
            if opened.mode in ("RGBA", "LA") or (
                opened.mode == "P" and "transparency" in opened.info
            ):
                rgba = opened.convert("RGBA")
                backdrop = Image.new("RGBA", rgba.size, AVATAR_BACKDROP_COLOR + (255,))
                composited = Image.alpha_composite(backdrop, rgba).convert("RGB")
                gray = composited.convert("L")
            else:
                gray = opened.convert("L")
            return ImageOps.fit(
                gray,
                (AVATAR_WIDTH, CARD_HEIGHT),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.45),
            )
    except Exception:
        return _make_placeholder_avatar()


def _make_horizontal_fade_mask(width: int, height: int, solid_end: int) -> Image.Image:
    """Build an L-mode alpha gradient: fully opaque on the left, fully transparent on the right."""
    row = Image.new("L", (width, 1), 0)
    pixels = row.load()
    fade_span = max(1, width - 1 - solid_end)
    for x in range(width):
        if x <= solid_end:
            alpha = 255
        elif x >= width - 1:
            alpha = 0
        else:
            t = (x - solid_end) / fade_span
            alpha = int(round(255 * ((1.0 - t) ** 1.65)))
        pixels[x, 0] = max(0, min(255, alpha))
    return row.resize((width, height), resample=Image.Resampling.NEAREST)


def render_quote_card(
    quote_text: str,
    display_name: str,
    handle: str,
    channel_name: str,
    avatar_bytes: bytes | None,
) -> bytes:
    """Render a 1000x420 dark quote card PNG and return raw PNG bytes."""
    canvas = Image.new("RGBA", (CARD_WIDTH, CARD_HEIGHT), BG_COLOR + (255,))

    # Grayscale avatar on the left with smooth horizontal fade into the dark background.
    gray_avatar = _prepare_grayscale_avatar(avatar_bytes)
    avatar_rgba = gray_avatar.convert("RGBA")
    fade_mask = _make_horizontal_fade_mask(AVATAR_WIDTH, CARD_HEIGHT, AVATAR_SOLID_END)
    avatar_rgba.putalpha(fade_mask)
    canvas.alpha_composite(avatar_rgba, dest=(0, 0))

    draw = ImageDraw.Draw(canvas)

    cleaned_quote = sanitize_quote_text(quote_text) or "…"
    author_font = _author_font(AUTHOR_FONT_SIZE)
    meta_font = _meta_font(META_FONT_SIZE)
    author_emoji_font = _emoji_font(AUTHOR_FONT_SIZE)
    meta_emoji_font = _emoji_font(META_FONT_SIZE)

    clean_display = str(display_name or "Unknown").strip() or "Unknown"
    clean_handle = str(handle or "unknown").strip().lstrip("@") or "unknown"
    clean_channel = str(channel_name or "unknown").strip().lstrip("#") or "unknown"

    author_line = _fit_single_line(
        f"— {clean_display}",
        author_font,
        TEXT_WIDTH,
        emoji_font=author_emoji_font,
    )
    meta_line = _fit_single_line(
        f"@{clean_handle} • #{clean_channel}",
        meta_font,
        TEXT_WIDTH,
        emoji_font=meta_emoji_font,
    )

    attribution_gap = 24
    rule_height = 2
    rule_gap = 12
    author_line_h = 28
    meta_line_h = 22
    attribution_total_h = attribution_gap + rule_height + rule_gap + author_line_h + 4 + meta_line_h
    usable_h = CARD_HEIGHT - (2 * VERTICAL_MARGIN)
    max_quote_h = max(40, usable_h - attribution_total_h)

    chosen_size = QUOTE_FONT_SIZES[-1]
    chosen_font = _quote_font(chosen_size)
    chosen_emoji_font = _emoji_font(chosen_size)
    chosen_line_h = int(round(chosen_size * 1.32))
    chosen_lines: list[str] = []

    for size in QUOTE_FONT_SIZES:
        font = _quote_font(size)
        efont = _emoji_font(size)
        line_h = int(round(size * 1.32))
        wrapped = wrap_quote_text(cleaned_quote, font, TEXT_WIDTH, emoji_font=efont)
        if len(wrapped) * line_h <= max_quote_h:
            chosen_size = size
            chosen_font = font
            chosen_emoji_font = efont
            chosen_line_h = line_h
            chosen_lines = wrapped
            break
    else:
        chosen_lines = wrap_quote_text(
            cleaned_quote,
            chosen_font,
            TEXT_WIDTH,
            emoji_font=chosen_emoji_font,
        )
        max_lines = max(1, max_quote_h // chosen_line_h)
        chosen_lines = _truncate_lines(
            chosen_lines,
            chosen_font,
            TEXT_WIDTH,
            max_lines,
            emoji_font=chosen_emoji_font,
        )

    quote_block_h = len(chosen_lines) * chosen_line_h
    total_block_h = quote_block_h + attribution_total_h
    top_y = max(VERTICAL_MARGIN, int((CARD_HEIGHT - total_block_h) / 2))

    # Decorative opening quotation mark behind the top-left of the quote area.
    quote_mark_font = _quote_font(QUOTE_MARK_SIZE)
    mark_x = TEXT_LEFT - 26
    mark_y = max(4, top_y - 68)
    draw.text((mark_x, mark_y), "“", font=quote_mark_font, fill=QUOTE_MARK_COLOR)

    cursor_y = top_y
    for line in chosen_lines:
        if line:
            _draw_mixed_line(
                draw,
                TEXT_LEFT,
                cursor_y,
                line,
                chosen_font,
                QUOTE_TEXT_COLOR,
                emoji_font=chosen_emoji_font,
            )
        cursor_y += chosen_line_h

    rule_y = cursor_y + attribution_gap
    draw.rectangle(
        (TEXT_LEFT, rule_y, TEXT_LEFT + 38, rule_y + rule_height),
        fill=ACCENT_RULE_COLOR,
    )

    author_y = rule_y + rule_height + rule_gap
    _draw_mixed_line(
        draw,
        TEXT_LEFT,
        author_y,
        author_line,
        author_font,
        AUTHOR_NAME_COLOR,
        emoji_font=author_emoji_font,
    )

    meta_y = author_y + author_line_h + 4
    _draw_mixed_line(
        draw,
        TEXT_LEFT,
        meta_y,
        meta_line,
        meta_font,
        META_TEXT_COLOR,
        emoji_font=meta_emoji_font,
    )

    output = BytesIO()
    canvas.convert("RGB").save(output, format="PNG")
    return output.getvalue()
