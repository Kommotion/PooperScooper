"""Pure-local Pillow renderer for the MTS 2027 Predictions Time Capsule board."""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

# Layout constants.
BOARD_MARGIN_X = 48
BOARD_MARGIN_TOP = 38
BOARD_MARGIN_BOTTOM = 36
HEADER_HEIGHT = 132
GUILD_ICON_SIZE = 92
GUILD_ICON_RING_PAD = 3
GUILD_ICON_RING_WIDTH = 2
GUILD_ICON_TITLE_GAP = 16
GUILD_ICON_HEADER_EXTRA = GUILD_ICON_SIZE + GUILD_ICON_TITLE_GAP
SAMPLE_BANNER_HEIGHT = 40
FOOTER_HEIGHT = 54
GRID_GAP_X = 24
GRID_GAP_Y = 22

TILE_PAD_X = 22
TILE_PAD_TOP = 24
TILE_PAD_BOTTOM = 22
TILE_RADIUS = 16
AVATAR_SIZE = 50
AVATAR_TEXT_GAP = 14
TILE_HEADER_TO_BODY_GAP = 14

DEFAULT_MAX_PAGE_HEIGHT = 3000
MAX_PNG_BYTES = 7_500_000

TITLE_FONT_SIZE = 44
SUBTITLE_FONT_SIZE = 20
BANNER_FONT_SIZE = 16
NAME_FONT_SIZE = 20
BODY_FONT_SIZE = 18
BODY_LINE_HEIGHT = 25
FOOTER_FONT_SIZE = 16
INITIALS_FONT_SIZE = 20

# Festive NYE dark + champagne gold palette.
BG_TOP = (13, 15, 26)
BG_BOTTOM = (20, 23, 38)
BORDER_OUTER = (196, 158, 66)
BORDER_INNER = (74, 61, 34)
GOLD_BRIGHT = (246, 211, 112)
GOLD_MID = (212, 173, 78)
GOLD_SOFT = (158, 134, 82)
GOLD_DIVIDER = (88, 74, 42)
PIN_HIGHLIGHT = (255, 236, 168)

TILE_BG = (25, 29, 45)
TILE_BORDER = (82, 70, 44)
TILE_SHADOW = (8, 9, 16)
TILE_DIVIDER = (46, 51, 72)

NAME_COLOR = (246, 242, 232)
BODY_COLOR = (228, 232, 242)
SUBTITLE_COLOR = (214, 198, 156)
FOOTER_COLOR = (162, 168, 186)

SAMPLE_BANNER_BG = (66, 48, 18)
SAMPLE_BANNER_BORDER = (212, 173, 78)
SAMPLE_BANNER_TEXT = (255, 232, 164)

AVATAR_FALLBACK_COLORS: tuple[tuple[int, int, int], ...] = (
    (112, 64, 128),
    (52, 92, 136),
    (44, 114, 98),
    (138, 86, 46),
    (128, 56, 74),
    (74, 82, 146),
    (116, 98, 42),
    (56, 108, 122),
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ASSETS_FONTS_DIR = _PROJECT_ROOT / "assets" / "fonts"
_WIN_FONTS_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"

_BOLD_CANDIDATES = (
    _ASSETS_FONTS_DIR / "Inter-Bold.ttf",
    _ASSETS_FONTS_DIR / "Inter-SemiBold.ttf",
    _WIN_FONTS_DIR / "segoeuib.ttf",
    Path(r"C:\Windows\Fonts\arialbd.ttf"),
)

_SEMIBOLD_CANDIDATES = (
    _ASSETS_FONTS_DIR / "Inter-SemiBold.ttf",
    _ASSETS_FONTS_DIR / "Inter-Bold.ttf",
    _ASSETS_FONTS_DIR / "Inter-Medium.ttf",
    _WIN_FONTS_DIR / "seguisb.ttf",
    _WIN_FONTS_DIR / "segoeui.ttf",
    Path(r"C:\Windows\Fonts\arial.ttf"),
)

_REGULAR_CANDIDATES = (
    _ASSETS_FONTS_DIR / "Inter-Regular.ttf",
    _ASSETS_FONTS_DIR / "Inter-Medium.ttf",
    _WIN_FONTS_DIR / "segoeui.ttf",
    Path(r"C:\Windows\Fonts\arial.ttf"),
)

_EMOJI_CANDIDATES = (
    _WIN_FONTS_DIR / "seguiemj.ttf",
    Path(r"C:\Windows\Fonts\seguiemj.ttf"),
)

_CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_~]+):\d+>")
_EMOJI_JOINERS = frozenset("\u200d\ufe0f\ufe0e\u20e3")

_FONT_CACHE: dict[tuple[str, int], ImageFont.ImageFont] = {}
_EMOJI_FONT_CACHE: dict[int, ImageFont.ImageFont | None] = {}
_MEASURE_DRAW = ImageDraw.Draw(Image.new("RGB", (1, 1)))


@dataclass(frozen=True)
class BoardEntry:
    """One prediction card to render on the board."""

    user_id: int
    display_name: str
    prediction: str
    avatar_bytes: bytes | None = None


@dataclass(frozen=True)
class _PreparedTile:
    entry: BoardEntry
    clean_name: str
    wrapped_lines: list[str]
    height: int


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


def _bold_font(size: int) -> ImageFont.ImageFont:
    return _load_font_from(_BOLD_CANDIDATES, size, "inter_bold")


def _semibold_font(size: int) -> ImageFont.ImageFont:
    return _load_font_from(_SEMIBOLD_CANDIDATES, size, "inter_semibold")


def _regular_font(size: int) -> ImageFont.ImageFont:
    return _load_font_from(_REGULAR_CANDIDATES, size, "inter_regular")


def _emoji_font(size: int) -> ImageFont.ImageFont | None:
    size_int = int(size)
    if size_int in _EMOJI_FONT_CACHE:
        return _EMOJI_FONT_CACHE[size_int]
    for path in _EMOJI_CANDIDATES:
        try:
            if path.is_file():
                font = ImageFont.truetype(str(path), size_int)
                _EMOJI_FONT_CACHE[size_int] = font
                return font
        except (OSError, TypeError, ValueError):
            continue
    _EMOJI_FONT_CACHE[size_int] = None
    return None


def sanitize_text(text: str) -> str:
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


def _strip_unsupported_emoji(text: str) -> str:
    """When no emoji font is available, strip emoji clusters so tofu boxes are avoided."""
    kept: list[str] = []
    for segment, is_emoji in _split_runs(text):
        if not is_emoji:
            kept.append(segment)
    return "".join(kept)


def measure_mixed_text(
    text: str,
    font: ImageFont.ImageFont,
    emoji_font: ImageFont.ImageFont | None = None,
) -> float:
    if not text:
        return 0.0
    if emoji_font is None:
        cleaned = _strip_unsupported_emoji(text)
        return float(_MEASURE_DRAW.textlength(cleaned, font=font))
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


def wrap_text(
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    *,
    emoji_font: ImageFont.ImageFont | None = None,
) -> list[str]:
    """Word-wrap text within ``max_width`` without truncating; breaks overlong words cleanly."""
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
) -> str:
    if measure_mixed_text(text, font, emoji_font) <= max_width:
        return text
    clusters = _iter_clusters(text)
    while clusters:
        candidate = "".join(clusters).rstrip() + ellipsis
        if measure_mixed_text(candidate, font, emoji_font) <= max_width:
            return candidate
        clusters.pop()
    return ellipsis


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
        cleaned = _strip_unsupported_emoji(text)
        if cleaned:
            draw.text((x, y), cleaned, font=font, fill=fill)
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
                continue
        draw.text((cursor_x, y), segment, font=font, fill=fill)
        cursor_x += float(draw.textlength(segment, font=font))


def choose_columns(count: int) -> int:
    """Choose a balanced column count (1-4) for the given number of entries."""
    if count <= 1:
        return 1
    if count == 2:
        return 2
    if count <= 8:
        return 3
    return 4


def _canvas_width_for_columns(columns: int) -> int:
    if columns <= 1:
        return 860
    if columns == 2:
        return 1040
    if columns == 3:
        return 1360
    return 1680


def extract_initials(display_name: str) -> str:
    """Extract 1-2 uppercase ASCII/letter initials from a display name."""
    cleaned = sanitize_text(display_name)
    tokens = [part for part in re.split(r"[\s._\-/|]+", cleaned) if part]
    letters: list[str] = []
    for token in tokens:
        for ch in token:
            if ch.isalnum() and not _is_emoji_char(ch):
                letters.append(ch.upper())
                break
        if len(letters) >= 2:
            break
    if not letters:
        for ch in cleaned:
            if ch.isalnum() and not _is_emoji_char(ch):
                letters.append(ch.upper())
                if len(letters) >= 2:
                    break
    return "".join(letters[:2]) or "?"


def _fallback_color(user_id: int, display_name: str) -> tuple[int, int, int]:
    digest = hashlib.sha256(f"{user_id}:{display_name}".encode("utf-8")).digest()
    return AVATAR_FALLBACK_COLORS[digest[0] % len(AVATAR_FALLBACK_COLORS)]


def _circle_mask(size: int) -> Image.Image:
    scale = 4
    big = Image.new("L", (size * scale, size * scale), 0)
    ImageDraw.Draw(big).ellipse((0, 0, size * scale - 1, size * scale - 1), fill=255)
    return big.resize((size, size), resample=Image.Resampling.LANCZOS)


def _make_initials_avatar(user_id: int, display_name: str, size: int = AVATAR_SIZE) -> Image.Image:
    """Render a circular initials fallback avatar."""
    bg = _fallback_color(user_id, display_name)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    circle = Image.new("RGBA", (size, size), bg + (255,))
    circle.putalpha(_circle_mask(size))
    img.alpha_composite(circle)

    draw = ImageDraw.Draw(img)
    initials = extract_initials(display_name)
    font = _bold_font(INITIALS_FONT_SIZE if len(initials) == 2 else INITIALS_FONT_SIZE + 2)
    bbox = draw.textbbox((0, 0), initials, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (size - tw) / 2.0 - bbox[0]
    ty = (size - th) / 2.0 - bbox[1]
    draw.text((tx, ty), initials, font=font, fill=(250, 246, 236, 255))
    return img


def _prepare_circular_avatar(
    avatar_bytes: bytes | None,
    user_id: int,
    display_name: str,
    size: int = AVATAR_SIZE,
) -> Image.Image:
    """Decode avatar bytes into a circular RGBA image, falling back to initials on any error."""
    if not avatar_bytes:
        return _make_initials_avatar(user_id, display_name, size)
    try:
        with Image.open(BytesIO(avatar_bytes)) as opened:
            opened.load()
            if opened.mode in ("RGBA", "LA") or (
                opened.mode == "P" and "transparency" in opened.info
            ):
                rgba = opened.convert("RGBA")
                backdrop = Image.new("RGBA", rgba.size, TILE_BG + (255,))
                rgb = Image.alpha_composite(backdrop, rgba).convert("RGB")
            else:
                rgb = opened.convert("RGB")
            fitted = ImageOps.fit(
                rgb,
                (size, size),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            ).convert("RGBA")
            fitted.putalpha(_circle_mask(size))
            return fitted
    except Exception:
        return _make_initials_avatar(user_id, display_name, size)


def _prepare_guild_icon(
    icon_bytes: bytes | None,
    size: int = GUILD_ICON_SIZE,
) -> Image.Image | None:
    """Decode guild icon bytes into an anti-aliased circular RGBA badge with a gold ring."""
    if not icon_bytes:
        return None
    try:
        with Image.open(BytesIO(icon_bytes)) as opened:
            opened.load()
            if opened.mode in ("RGBA", "LA") or (
                opened.mode == "P" and "transparency" in opened.info
            ):
                rgba = opened.convert("RGBA")
                backdrop = Image.new("RGBA", rgba.size, BG_TOP + (255,))
                rgb = Image.alpha_composite(backdrop, rgba).convert("RGB")
            else:
                rgb = opened.convert("RGB")
            fitted = ImageOps.fit(
                rgb,
                (size, size),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            ).convert("RGBA")
            fitted.putalpha(_circle_mask(size))
    except Exception:
        return None

    ring_pad = GUILD_ICON_RING_PAD
    ring_width = GUILD_ICON_RING_WIDTH
    badge_size = size + ring_pad * 2
    scale = 4
    ring_hi = Image.new("RGBA", (badge_size * scale, badge_size * scale), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(ring_hi)
    outer_pad = (ring_pad - ring_width) * scale
    rdraw.ellipse(
        (
            outer_pad,
            outer_pad,
            badge_size * scale - 1 - outer_pad,
            badge_size * scale - 1 - outer_pad,
        ),
        outline=GOLD_MID + (255,),
        width=ring_width * scale,
    )
    ring = ring_hi.resize((badge_size, badge_size), resample=Image.Resampling.LANCZOS)

    badge = Image.new("RGBA", (badge_size, badge_size), (0, 0, 0, 0))
    badge.alpha_composite(fitted, dest=(ring_pad, ring_pad))
    badge.alpha_composite(ring)
    return badge


def _draw_background(
    width: int,
    height: int,
    *,
    header_height: int = HEADER_HEIGHT,
) -> Image.Image:
    """Create a deep midnight vertical gradient canvas with subtle gold NYE sparkles."""
    col = Image.new("RGB", (1, height))
    pixels = col.load()
    span = max(1, height - 1)
    for y in range(height):
        t = y / span
        r = int(round(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t))
        g = int(round(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t))
        b = int(round(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t))
        pixels[0, y] = (r, g, b)
    base = col.resize((width, height), resample=Image.Resampling.NEAREST).convert("RGBA")

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Deterministic subtle gold sparkles in the header zone and corners.
    sparkle_seeds = [
        (0.06, 0.25, 4, 95),
        (0.11, 0.62, 2, 70),
        (0.17, 0.34, 3, 85),
        (0.24, 0.18, 2, 65),
        (0.76, 0.20, 2, 65),
        (0.83, 0.38, 3, 85),
        (0.89, 0.60, 2, 70),
        (0.94, 0.26, 4, 95),
        (0.04, 0.78, 2, 55),
        (0.96, 0.74, 2, 55),
    ]
    header_band_h = BOARD_MARGIN_TOP + header_height
    for fx, fy, radius, alpha in sparkle_seeds:
        cx = int(width * fx)
        cy = int(header_band_h * fy)
        odraw.ellipse(
            (cx - radius, cy - radius, cx + radius, cy + radius),
            fill=(246, 211, 112, alpha),
        )
        if radius >= 3:
            arm = radius * 3
            odraw.line([(cx - arm, cy), (cx + arm, cy)], fill=(246, 211, 112, alpha // 2), width=1)
            odraw.line([(cx, cy - arm), (cx, cy + arm)], fill=(246, 211, 112, alpha // 2), width=1)

    base.alpha_composite(overlay)
    return base


def _draw_board_frame(draw: ImageDraw.ImageDraw, width: int, height: int) -> None:
    """Draw a double-line champagne gold frame around the board."""
    draw.rounded_rectangle(
        (14, 14, width - 15, height - 15),
        radius=20,
        outline=BORDER_OUTER,
        width=2,
    )
    draw.rounded_rectangle(
        (22, 22, width - 23, height - 23),
        radius=15,
        outline=BORDER_INNER,
        width=1,
    )


def _draw_header(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    width: int,
    *,
    subtitle: str,
    is_sample: bool,
    guild_icon: Image.Image | None = None,
    header_height: int = HEADER_HEIGHT,
) -> int:
    """Draw the NYE gold header and optional sample preview banner. Returns bottom y."""
    logo_offset = 0
    if guild_icon is not None:
        icon_x = (width - guild_icon.width) // 2
        icon_y = BOARD_MARGIN_TOP - GUILD_ICON_RING_PAD
        canvas.alpha_composite(guild_icon, dest=(icon_x, icon_y))
        logo_offset = GUILD_ICON_HEADER_EXTRA

    title_text = "MTS 2027 PREDICTIONS"
    title_font = _bold_font(TITLE_FONT_SIZE)
    subtitle_font = _semibold_font(SUBTITLE_FONT_SIZE)
    subtitle_emoji_font = _emoji_font(SUBTITLE_FONT_SIZE)

    title_w = measure_mixed_text(title_text, title_font)
    title_x = (width - title_w) / 2.0
    title_y = BOARD_MARGIN_TOP + 6 + logo_offset
    # Subtle drop shadow for depth.
    draw.text((title_x + 2, title_y + 2), title_text, font=title_font, fill=(7, 8, 14))
    draw.text((title_x, title_y), title_text, font=title_font, fill=GOLD_BRIGHT)

    # Subtitle line.
    sub_clean = sanitize_text(subtitle) or "New Year's Day Roundup"
    sub_w = measure_mixed_text(sub_clean, subtitle_font, subtitle_emoji_font)
    sub_x = (width - sub_w) / 2.0
    sub_y = title_y + TITLE_FONT_SIZE + 12
    _draw_mixed_line(
        draw,
        sub_x,
        sub_y,
        sub_clean,
        subtitle_font,
        SUBTITLE_COLOR,
        emoji_font=subtitle_emoji_font,
    )

    # Gold divider rule with centered diamond accent.
    rule_y = sub_y + SUBTITLE_FONT_SIZE + 22
    rule_left = BOARD_MARGIN_X + 20
    rule_right = width - BOARD_MARGIN_X - 20
    cx = width // 2
    draw.line([(rule_left, rule_y), (cx - 16, rule_y)], fill=GOLD_DIVIDER, width=2)
    draw.line([(cx + 16, rule_y), (rule_right, rule_y)], fill=GOLD_DIVIDER, width=2)
    diamond = [(cx, rule_y - 6), (cx + 7, rule_y), (cx, rule_y + 6), (cx - 7, rule_y)]
    draw.polygon(diamond, fill=GOLD_MID)

    bottom_y = BOARD_MARGIN_TOP + header_height
    if is_sample:
        banner_top = bottom_y
        banner_bottom = banner_top + SAMPLE_BANNER_HEIGHT - 8
        banner_left = BOARD_MARGIN_X
        banner_right = width - BOARD_MARGIN_X
        draw.rounded_rectangle(
            (banner_left, banner_top, banner_right, banner_bottom),
            radius=10,
            fill=SAMPLE_BANNER_BG,
            outline=SAMPLE_BANNER_BORDER,
            width=1,
        )
        banner_text = "SAMPLE PREVIEW — PLACEHOLDER ENTRIES (NO REAL PREDICTIONS YET)"
        banner_font = _bold_font(BANNER_FONT_SIZE)
        bw = measure_mixed_text(banner_text, banner_font)
        bx = (width - bw) / 2.0
        by = banner_top + (banner_bottom - banner_top - BANNER_FONT_SIZE) / 2.0 - 1
        draw.text((bx, by), banner_text, font=banner_font, fill=SAMPLE_BANNER_TEXT)
        bottom_y += SAMPLE_BANNER_HEIGHT + 8

    return bottom_y


def _prepare_tiles(entries: Sequence[BoardEntry], tile_width: int) -> list[_PreparedTile]:
    name_font = _semibold_font(NAME_FONT_SIZE)
    name_emoji_font = _emoji_font(NAME_FONT_SIZE)
    body_font = _regular_font(BODY_FONT_SIZE)
    body_emoji_font = _emoji_font(BODY_FONT_SIZE)

    name_max_w = max(40, tile_width - (2 * TILE_PAD_X) - AVATAR_SIZE - AVATAR_TEXT_GAP)
    body_max_w = max(40, tile_width - (2 * TILE_PAD_X))

    prepared: list[_PreparedTile] = []
    for entry in entries:
        raw_name = sanitize_text(entry.display_name) or f"User {entry.user_id}"
        clean_name = _fit_single_line(
            raw_name,
            name_font,
            name_max_w,
            emoji_font=name_emoji_font,
        )
        raw_pred = sanitize_text(entry.prediction) or "…"
        lines = wrap_text(raw_pred, body_font, body_max_w, emoji_font=body_emoji_font)
        body_h = len(lines) * BODY_LINE_HEIGHT
        tile_h = (
            TILE_PAD_TOP
            + AVATAR_SIZE
            + TILE_HEADER_TO_BODY_GAP
            + body_h
            + TILE_PAD_BOTTOM
        )
        prepared.append(
            _PreparedTile(
                entry=entry,
                clean_name=clean_name,
                wrapped_lines=lines,
                height=tile_h,
            )
        )
    return prepared


def _paginate_rows(
    tiles: list[_PreparedTile],
    columns: int,
    *,
    overhead_height: int,
    max_page_height: int,
) -> list[list[tuple[list[_PreparedTile], int]]]:
    """Split tiles into rows and group rows into pages bounded by ``max_page_height``."""
    rows: list[tuple[list[_PreparedTile], int]] = []
    for idx in range(0, len(tiles), columns):
        chunk = tiles[idx : idx + columns]
        row_h = max(tile.height for tile in chunk)
        rows.append((chunk, row_h))

    if not rows:
        return [[]]

    pages: list[list[tuple[list[_PreparedTile], int]]] = []
    current_page: list[tuple[list[_PreparedTile], int]] = []
    current_rows_h = 0

    for row in rows:
        row_h = row[1]
        added_h = row_h if not current_page else (GRID_GAP_Y + row_h)
        if current_page and (overhead_height + current_rows_h + added_h) > max_page_height:
            pages.append(current_page)
            current_page = [row]
            current_rows_h = row_h
        else:
            current_page.append(row)
            current_rows_h += added_h

    if current_page:
        pages.append(current_page)
    return pages


def _draw_tile(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    tile: _PreparedTile,
    x: int,
    y: int,
    width: int,
    height: int,
) -> None:
    name_font = _semibold_font(NAME_FONT_SIZE)
    name_emoji_font = _emoji_font(NAME_FONT_SIZE)
    body_font = _regular_font(BODY_FONT_SIZE)
    body_emoji_font = _emoji_font(BODY_FONT_SIZE)

    # Drop shadow.
    draw.rounded_rectangle(
        (x + 3, y + 4, x + width + 3, y + height + 4),
        radius=TILE_RADIUS,
        fill=TILE_SHADOW,
    )
    # Card surface & subtle gold border.
    draw.rounded_rectangle(
        (x, y, x + width, y + height),
        radius=TILE_RADIUS,
        fill=TILE_BG,
        outline=TILE_BORDER,
        width=1,
    )
    # Subtle corkboard gold pushpin dot centered near top edge.
    pin_cx = x + width // 2
    pin_cy = y + 9
    draw.ellipse((pin_cx - 4, pin_cy - 4, pin_cx + 4, pin_cy + 4), fill=GOLD_MID)
    draw.ellipse((pin_cx - 2, pin_cy - 2, pin_cx + 1, pin_cy + 1), fill=PIN_HIGHLIGHT)

    # Circular avatar with thin gold ring.
    avatar_x = x + TILE_PAD_X
    avatar_y = y + TILE_PAD_TOP
    draw.ellipse(
        (
            avatar_x - 2,
            avatar_y - 2,
            avatar_x + AVATAR_SIZE + 2,
            avatar_y + AVATAR_SIZE + 2,
        ),
        outline=GOLD_MID,
        width=2,
    )
    avatar_img = _prepare_circular_avatar(
        tile.entry.avatar_bytes,
        tile.entry.user_id,
        tile.entry.display_name,
        AVATAR_SIZE,
    )
    canvas.alpha_composite(avatar_img, dest=(avatar_x, avatar_y))

    # Member display name vertically centered next to avatar.
    name_x = avatar_x + AVATAR_SIZE + AVATAR_TEXT_GAP
    name_y = avatar_y + (AVATAR_SIZE - NAME_FONT_SIZE) / 2.0 - 2
    _draw_mixed_line(
        draw,
        name_x,
        name_y,
        tile.clean_name,
        name_font,
        NAME_COLOR,
        emoji_font=name_emoji_font,
    )

    # Subtle separator line under card header.
    sep_y = avatar_y + AVATAR_SIZE + 7
    draw.line(
        [(x + TILE_PAD_X, sep_y), (x + width - TILE_PAD_X, sep_y)],
        fill=TILE_DIVIDER,
        width=1,
    )

    # Wrapped prediction text.
    body_x = x + TILE_PAD_X
    body_y = avatar_y + AVATAR_SIZE + TILE_HEADER_TO_BODY_GAP
    for line in tile.wrapped_lines:
        if line:
            _draw_mixed_line(
                draw,
                body_x,
                body_y,
                line,
                body_font,
                BODY_COLOR,
                emoji_font=body_emoji_font,
            )
        body_y += BODY_LINE_HEIGHT


def _draw_footer(
    draw: ImageDraw.ImageDraw,
    width: int,
    footer_y: int,
    *,
    footer_note: str,
    page_num: int,
    total_pages: int,
    total_entries: int,
    is_sample: bool,
) -> None:
    footer_font = _regular_font(FOOTER_FONT_SIZE)
    footer_bold = _semibold_font(FOOTER_FONT_SIZE)
    footer_emoji_font = _emoji_font(FOOTER_FONT_SIZE)

    left_x = BOARD_MARGIN_X
    right_x = width - BOARD_MARGIN_X
    draw.line([(left_x, footer_y), (right_x, footer_y)], fill=GOLD_DIVIDER, width=1)

    text_y = footer_y + 14
    label_parts: list[str] = []
    if is_sample:
        label_parts.append("SAMPLE PREVIEW")
    if footer_note:
        label_parts.append(sanitize_text(footer_note))
    elif not is_sample:
        noun = "prediction" if total_entries == 1 else "predictions"
        label_parts.append(f"Menaces to Sobriety • {total_entries} {noun}")

    left_text = " • ".join(label_parts)
    if total_pages > 1:
        page_label = f"Page {page_num}/{total_pages}"
        page_w = measure_mixed_text(page_label, footer_bold)
        max_left_w = max(60, int(right_x - left_x - page_w - 24))
        fitted_left = _fit_single_line(left_text, footer_font, max_left_w, emoji_font=footer_emoji_font)
        _draw_mixed_line(
            draw,
            left_x,
            text_y,
            fitted_left,
            footer_font,
            FOOTER_COLOR,
            emoji_font=footer_emoji_font,
        )
        draw.text((right_x - page_w, text_y), page_label, font=footer_bold, fill=GOLD_BRIGHT)
    else:
        max_left_w = max(60, int(right_x - left_x))
        fitted_left = _fit_single_line(left_text, footer_font, max_left_w, emoji_font=footer_emoji_font)
        lw = measure_mixed_text(fitted_left, footer_font, footer_emoji_font)
        _draw_mixed_line(
            draw,
            (width - lw) / 2.0,
            text_y,
            fitted_left,
            footer_font,
            FOOTER_COLOR,
            emoji_font=footer_emoji_font,
        )


def _render_single_page(
    rows: list[tuple[list[_PreparedTile], int]],
    *,
    columns: int,
    width: int,
    tile_width: int,
    subtitle: str,
    footer_note: str,
    page_num: int,
    total_pages: int,
    total_entries: int,
    is_sample: bool,
    guild_icon: Image.Image | None = None,
    header_height: int = HEADER_HEIGHT,
) -> bytes:
    banner_extra = (SAMPLE_BANNER_HEIGHT + 8) if is_sample else 0
    if rows:
        grid_h = sum(row_h for _, row_h in rows) + GRID_GAP_Y * (len(rows) - 1)
    else:
        grid_h = 120

    total_height = (
        BOARD_MARGIN_TOP
        + header_height
        + banner_extra
        + 12
        + grid_h
        + 24
        + FOOTER_HEIGHT
        + BOARD_MARGIN_BOTTOM
    )

    canvas = _draw_background(width, total_height, header_height=header_height)
    draw = ImageDraw.Draw(canvas)
    _draw_board_frame(draw, width, total_height)

    content_top = (
        _draw_header(
            canvas,
            draw,
            width,
            subtitle=subtitle,
            is_sample=is_sample,
            guild_icon=guild_icon,
            header_height=header_height,
        )
        + 12
    )

    if not rows:
        empty_font = _semibold_font(22)
        msg = "No 2027 predictions were submitted."
        mw = measure_mixed_text(msg, empty_font)
        draw.text(((width - mw) / 2.0, content_top + 40), msg, font=empty_font, fill=SUBTITLE_COLOR)
    else:
        cursor_y = content_top
        for row_tiles, row_h in rows:
            # Center partial final rows cleanly if fewer tiles than columns, or left-align?
            # Left-align keeps grid columns aligned vertically across all rows.
            for col_idx, tile in enumerate(row_tiles):
                tx = BOARD_MARGIN_X + col_idx * (tile_width + GRID_GAP_X)
                _draw_tile(canvas, draw, tile, tx, cursor_y, tile_width, row_h)
            cursor_y += row_h + GRID_GAP_Y

    footer_y = total_height - BOARD_MARGIN_BOTTOM - FOOTER_HEIGHT
    _draw_footer(
        draw,
        width,
        footer_y,
        footer_note=footer_note,
        page_num=page_num,
        total_pages=total_pages,
        total_entries=total_entries,
        is_sample=is_sample,
    )

    out = BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


def render_predictions_board(
    entries: Sequence[BoardEntry],
    *,
    subtitle: str = "New Year's Day Roundup",
    footer_note: str = "",
    is_sample: bool = False,
    max_page_height: int = DEFAULT_MAX_PAGE_HEIGHT,
    guild_icon_bytes: bytes | None = None,
) -> list[bytes]:
    """Render prediction cards into one or more NYE-styled PNG pages."""
    entry_list = list(entries)
    columns = choose_columns(len(entry_list))
    width = _canvas_width_for_columns(columns)
    usable_w = width - (2 * BOARD_MARGIN_X) - GRID_GAP_X * (columns - 1)
    tile_width = max(240, usable_w // columns)

    guild_icon = _prepare_guild_icon(guild_icon_bytes)
    header_height = HEADER_HEIGHT + (GUILD_ICON_HEADER_EXTRA if guild_icon is not None else 0)

    prepared = _prepare_tiles(entry_list, tile_width)
    banner_extra = (SAMPLE_BANNER_HEIGHT + 8) if is_sample else 0
    overhead_h = (
        BOARD_MARGIN_TOP
        + header_height
        + banner_extra
        + 12
        + 24
        + FOOTER_HEIGHT
        + BOARD_MARGIN_BOTTOM
    )
    effective_max_h = max(overhead_h + 260, int(max_page_height))

    pages_rows = _paginate_rows(
        prepared,
        columns,
        overhead_height=overhead_h,
        max_page_height=effective_max_h,
    )

    # If any rendered page ever exceeds MAX_PNG_BYTES and has >1 row, tighten page height and re-paginate.
    while True:
        total_pages = len(pages_rows)
        rendered = [
            _render_single_page(
                page_rows,
                columns=columns,
                width=width,
                tile_width=tile_width,
                subtitle=subtitle,
                footer_note=footer_note,
                page_num=idx + 1,
                total_pages=total_pages,
                total_entries=len(entry_list),
                is_sample=is_sample,
                guild_icon=guild_icon,
                header_height=header_height,
            )
            for idx, page_rows in enumerate(pages_rows)
        ]
        if all(len(png) <= MAX_PNG_BYTES for png in rendered):
            return rendered
        if all(len(page_rows) <= 1 for page_rows in pages_rows):
            return rendered
        effective_max_h = max(overhead_h + 260, int(effective_max_h * 0.75))
        pages_rows = _paginate_rows(
            prepared,
            columns,
            overhead_height=overhead_h,
            max_page_height=effective_max_h,
        )
