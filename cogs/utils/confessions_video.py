"""Content validation and privacy-preserving remuxing for confession video uploads."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ALLOWED_VIDEO_EXTENSIONS: tuple[str, ...] = (".mp4", ".mov", ".webm")
VIDEO_CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
}

MAX_VIDEO_BYTES = 25 * 1024 * 1024  # 25 MB hard ceiling
MAX_CONCURRENT_VIDEO_JOBS = 2
FFPROBE_TIMEOUT_SECONDS = 15.0
FFMPEG_TIMEOUT_SECONDS = 30.0
FFMPEG_FALLBACK_DIR = Path(r"C:\Program Files\ffmpeg\bin")

MP4_VIDEO_CODECS: frozenset[str] = frozenset({"h264", "hevc", "vp9", "av1", "mpeg4"})
MOV_ONLY_VIDEO_CODECS: frozenset[str] = frozenset({"prores"})
MOV_VIDEO_CODECS: frozenset[str] = MP4_VIDEO_CODECS | MOV_ONLY_VIDEO_CODECS
WEBM_VIDEO_CODECS: frozenset[str] = frozenset({"vp8", "vp9", "av1"})

MP4_AUDIO_CODECS: frozenset[str] = frozenset({"aac", "mp3", "opus", "flac", "ac3", "eac3"})
MOV_ONLY_AUDIO_CODECS: frozenset[str] = frozenset(
    {
        "pcm_s16le",
        "pcm_s16be",
        "pcm_s24le",
        "pcm_s24be",
        "pcm_f32le",
        "pcm_f32be",
        "alac",
    }
)
MOV_AUDIO_CODECS: frozenset[str] = MP4_AUDIO_CODECS | MOV_ONLY_AUDIO_CODECS
WEBM_AUDIO_CODECS: frozenset[str] = frozenset({"opus", "vorbis"})

_STILL_IMAGE_CODECS: frozenset[str] = frozenset(
    {"mjpeg", "png", "bmp", "webp", "gif", "tiff", "jpegls", "jpeg2000", "apng"}
)

_ISO_MOV_BRANDS: frozenset[bytes] = frozenset({b"qt  "})
_ISO_MP4_BRANDS: frozenset[bytes] = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso3",
        b"iso4",
        b"iso5",
        b"iso6",
        b"mp41",
        b"mp42",
        b"avc1",
        b"hev1",
        b"hvc1",
        b"av01",
        b"M4V ",
        b"m4v ",
        b"mp71",
        b"dash",
        b"msdh",
        b"msix",
        b"3gp4",
        b"3gp5",
        b"3gp6",
        b"3g2a",
    }
)
_ISO_REJECT_MAJOR_BRANDS: frozenset[bytes] = frozenset(
    {
        b"avif",
        b"avis",
        b"heic",
        b"heix",
        b"hevc",
        b"hevx",
        b"mif1",
        b"msf1",
        b"M4A ",
        b"M4B ",
        b"M4P ",
    }
)
_ISO_FIRST_BOX_TYPES: frozenset[bytes] = frozenset(
    {b"ftyp", b"moov", b"wide", b"mdat", b"free", b"skip", b"pnot"}
)

_FATAL_STDERR_MARKERS: tuple[str, ...] = (
    "partial file",
    "file ended prematurely",
    "moov atom not found",
    "invalid data found",
    "ebml header parsing failed",
    "truncated",
    "error reading header",
    "end of file",
    "read error",
    "could not find codec parameters",
)

_LOOP_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


class VideoProcessingError(ValueError):
    """Base error for rejected or failed video uploads."""

    def __init__(self, user_message: str, *, code: str = "invalid_video") -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.code = code


class VideoUnavailableError(VideoProcessingError):
    """Raised when ffmpeg or ffprobe cannot be found."""

    def __init__(self, user_message: str | None = None) -> None:
        super().__init__(
            user_message
            or "Video uploads are temporarily unavailable right now. Please try again later.",
            code="ffmpeg_unavailable",
        )


class VideoTooLargeError(VideoProcessingError):
    """Raised when input or cleaned video bytes exceed the effective upload limit."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message, code="video_too_large")


class VideoTimeoutError(VideoProcessingError):
    """Raised when ffprobe or ffmpeg exceeds its execution timeout."""

    def __init__(self, user_message: str | None = None) -> None:
        super().__init__(
            user_message
            or "Processing that video took too long. Please try a shorter or smaller clip.",
            code="video_timeout",
        )


@dataclass(frozen=True)
class CleanedVideo:
    """Validated and metadata-stripped video output ready for anonymous upload."""

    data: bytes
    ext: str
    format_name: str


def format_size_limit(limit_bytes: int) -> str:
    """Format a byte limit cleanly for user-facing error messages."""
    size = max(1, int(limit_bytes))
    if size >= 1024 * 1024:
        mb = size / (1024 * 1024)
        if abs(mb - round(mb)) < 1e-6:
            return f"{int(round(mb))} MB"
        return f"{mb:.1f} MB"
    if size >= 1024:
        kb = size / 1024
        if abs(kb - round(kb)) < 1e-6:
            return f"{int(round(kb))} KB"
        return f"{kb:.1f} KB"
    return f"{size} bytes"


def find_ffmpeg_binary(name: str) -> str | None:
    """Locate ffmpeg or ffprobe on PATH, falling back to C:\\Program Files\\ffmpeg\\bin."""
    found = shutil.which(name)
    if found:
        return found
    exe_name = (
        f"{name}.exe"
        if os.name == "nt" and not name.lower().endswith(".exe")
        else name
    )
    fallback = FFMPEG_FALLBACK_DIR / exe_name
    if fallback.is_file():
        return str(fallback)
    return None


def _subprocess_window_kwargs() -> dict[str, Any]:
    """Hide console windows for child processes on Windows."""
    if os.name != "nt":
        return {}
    creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
    return {
        "creationflags": creationflags,
        "startupinfo": startupinfo,
    }


def _cleanup_temp_dir(path: Path) -> None:
    """Remove a private temp directory, retrying briefly on Windows file lock release."""
    for attempt in range(4):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt < 3:
                time.sleep(0.05)
    shutil.rmtree(path, ignore_errors=True)


def _is_known_disallowed_prefix(data: bytes) -> bool:
    """Quickly reject obvious executables, archives, playlists, scripts, and audio-only files."""
    if len(data) < 12:
        return True
    head = data[:64]
    # Executables & scripts
    if head.startswith((b"MZ", b"\x7fELF", b"#!")):
        return True
    if head[:4] in {
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
    }:
        return True
    # Archives
    if head.startswith(
        (
            b"PK\x03\x04",
            b"PK\x05\x06",
            b"PK\x07\x08",
            b"Rar!\x1a\x07",
            b"7z\xbc\xaf\x27\x1c",
            b"\x1f\x8b",
            b"BZh",
            b"\xfd7zXZ\x00",
        )
    ):
        return True
    # Playlists, XML, HTML, text
    stripped_head = data[:256].lstrip()
    upper_head = stripped_head[:32].upper()
    if upper_head.startswith(
        (
            b"#EXTM3U",
            b"FFCONCAT VERSION",
            b"<?XML",
            b"<MPD",
            b"<HTML",
            b"<!DOCTYPE",
            b"<SVG",
        )
    ):
        return True
    # Audio-only / non-video containers
    if head.startswith((b"ID3", b"OggS", b"fLaC", b"RIFF")):
        return True
    return False


def _sniff_iso_bmff(data: bytes) -> str | None:
    """Validate top-level ISO BMFF (MP4 / MOV) box structure and brands.

    Returns 'mp4' or 'mov' on valid structure, or None if invalid or truncated.
    """
    total = len(data)
    if total < 16:
        return None

    offset = 0
    box_count = 0
    detected: str | None = None
    has_moov = False
    has_media = False

    while offset < total:
        box_count += 1
        if box_count > 512:
            return None
        if total - offset < 8:
            return None

        raw_size = int.from_bytes(data[offset : offset + 4], "big")
        box_type = data[offset + 4 : offset + 8]
        if any(b < 0x20 or b > 0x7E for b in box_type):
            return None

        if raw_size == 1:
            if total - offset < 16:
                return None
            size = int.from_bytes(data[offset + 8 : offset + 16], "big")
            if size < 16:
                return None
            header_len = 16
        elif raw_size == 0:
            size = total - offset
            header_len = 8
        elif raw_size < 8:
            return None
        else:
            size = raw_size
            header_len = 8

        if offset + size > total:
            return None

        if offset == 0:
            if box_type not in _ISO_FIRST_BOX_TYPES:
                return None
            if box_type == b"ftyp":
                if size < header_len + 8 or size > 4096:
                    return None
                major_brand = data[offset + header_len : offset + header_len + 4]
                compat_start = offset + header_len + 8
                compat_end = offset + size
                compat_brands = {
                    data[i : i + 4] for i in range(compat_start, compat_end - 3, 4)
                }
                if major_brand in _ISO_REJECT_MAJOR_BRANDS:
                    return None
                all_brands = compat_brands | {major_brand}
                if not (all_brands & (_ISO_MOV_BRANDS | _ISO_MP4_BRANDS)):
                    return None
                detected = "mov" if major_brand in _ISO_MOV_BRANDS else "mp4"
            else:
                detected = "mov"

        if box_type == b"moov":
            has_moov = True
        elif box_type in {b"mdat", b"moof"}:
            has_media = True

        offset += size

    if detected is None or not has_moov or not has_media:
        return None
    return detected


def _read_ebml_vint(
    data: bytes,
    pos: int,
    *,
    mask_marker: bool = True,
    max_width: int = 8,
) -> tuple[int, int, bool] | None:
    if pos >= len(data):
        return None
    first = data[pos]
    if first == 0:
        return None
    width = 1
    mask = 0x80
    while (first & mask) == 0:
        width += 1
        mask >>= 1
        if width > max_width:
            return None
    if pos + width > len(data):
        return None

    value = first & (mask - 1) if mask_marker else first
    for idx in range(1, width):
        value = (value << 8) | data[pos + idx]

    is_unknown = mask_marker and value == ((1 << (7 * width)) - 1)
    return value, pos + width, is_unknown


def _sniff_webm(data: bytes) -> bool:
    """Validate EBML header (DocType == 'webm') and top-level Segment bounds."""
    total = len(data)
    if total < 24 or not data.startswith(b"\x1a\x45\xdf\xa3"):
        return False

    hdr_len_info = _read_ebml_vint(data, 4, mask_marker=True, max_width=8)
    if hdr_len_info is None:
        return False
    header_size, header_start, is_unknown = hdr_len_info
    if is_unknown or header_size <= 0 or header_size > 4096:
        return False
    header_end = header_start + header_size
    if header_end > total:
        return False

    # Walk EBML header elements looking for DocType (0x42 0x82)
    doc_type: bytes | None = None
    pos = header_start
    elem_count = 0
    while pos < header_end:
        elem_count += 1
        if elem_count > 64:
            return False
        id_info = _read_ebml_vint(data, pos, mask_marker=False, max_width=4)
        if id_info is None:
            return False
        elem_id, after_id, _ = id_info
        size_info = _read_ebml_vint(data, after_id, mask_marker=True, max_width=8)
        if size_info is None:
            return False
        elem_size, payload_start, elem_unknown = size_info
        if elem_unknown or payload_start + elem_size > header_end:
            return False
        if elem_id == 0x4282:
            doc_type = data[payload_start : payload_start + elem_size].rstrip(b"\x00")
        pos = payload_start + elem_size

    if doc_type != b"webm":
        return False

    # Must be followed by EBML Segment ID (0x18 0x53 0x80 0x67)
    if total - header_end < 5:
        return False
    if data[header_end : header_end + 4] != b"\x18\x53\x80\x67":
        return False
    seg_info = _read_ebml_vint(data, header_end + 4, mask_marker=True, max_width=8)
    if seg_info is None:
        return False
    seg_size, seg_data_start, seg_unknown = seg_info
    if seg_data_start >= total:
        return False
    if not seg_unknown and (seg_size <= 0 or seg_data_start + seg_size > total):
        return False
    return True


def sniff_video_container(data: bytes) -> str | None:
    """Sniff container type strictly from content bytes.

    Returns 'mp4', 'mov', or 'webm' if the bytes match an allowed container structure,
    or None otherwise.
    """
    if not data or _is_known_disallowed_prefix(data):
        return None
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm" if _sniff_webm(data) else None
    return _sniff_iso_bmff(data)


def _stderr_has_fatal_marker(stderr_text: str) -> bool:
    lowered = (stderr_text or "").lower()
    return any(marker in lowered for marker in _FATAL_STDERR_MARKERS)


def _parse_positive_duration(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def _select_streams_and_target(
    probe: dict[str, Any],
    *,
    container_kind: str,
) -> tuple[int, int | None, str, str]:
    """Validate ffprobe metadata and choose (video_idx, audio_idx, out_format, out_ext)."""
    fmt_info = probe.get("format")
    streams = probe.get("streams")
    if not isinstance(fmt_info, dict) or not isinstance(streams, list) or not streams:
        raise VideoProcessingError(
            "That file isn't a valid video. Supported formats: `.mp4`, `.mov`, `.webm`.",
            code="malformed_probe",
        )

    fmt_names = {
        part.strip().lower()
        for part in str(fmt_info.get("format_name") or "").split(",")
        if part.strip()
    }
    if container_kind == "webm":
        if not (fmt_names & {"webm", "matroska"}):
            raise VideoProcessingError(
                "That file isn't a valid WebM video.",
                code="format_mismatch",
            )
    else:
        if not (fmt_names & {"mov", "mp4"}):
            raise VideoProcessingError(
                "That file isn't a valid MP4 or MOV video.",
                code="format_mismatch",
            )

    fmt_tags = fmt_info.get("tags") if isinstance(fmt_info.get("tags"), dict) else {}
    major_brand = str(fmt_tags.get("major_brand") or "").strip().lower()
    is_mov_input = container_kind == "mov" or major_brand == "qt"

    if container_kind == "webm":
        allowed_video = WEBM_VIDEO_CODECS
        allowed_audio = WEBM_AUDIO_CODECS
    elif is_mov_input:
        allowed_video = MOV_VIDEO_CODECS
        allowed_audio = MOV_AUDIO_CODECS
    else:
        allowed_video = MP4_VIDEO_CODECS
        allowed_audio = MP4_AUDIO_CODECS

    real_video_candidates: list[dict[str, Any]] = []
    audio_streams_any = False
    allowed_audio_candidates: list[dict[str, Any]] = []

    for stream in streams:
        if not isinstance(stream, dict):
            continue
        idx = stream.get("index")
        if not isinstance(idx, int) or idx < 0:
            continue
        codec_type = str(stream.get("codec_type") or "").lower()
        codec_name = str(stream.get("codec_name") or "").lower()
        disposition = stream.get("disposition") if isinstance(stream.get("disposition"), dict) else {}

        if codec_type == "video":
            if (
                disposition.get("attached_pic")
                or disposition.get("timed_thumbnails")
                or disposition.get("still_image")
            ):
                continue
            if codec_name in _STILL_IMAGE_CODECS:
                continue
            width = stream.get("width")
            height = stream.get("height")
            if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
                continue
            real_video_candidates.append(stream)
        elif codec_type == "audio":
            audio_streams_any = True
            if codec_name in allowed_audio:
                allowed_audio_candidates.append(stream)

    if not real_video_candidates:
        if audio_streams_any:
            raise VideoProcessingError(
                "Audio-only files aren't supported. Please upload a valid video (`.mp4`, `.mov`, `.webm`).",
                code="audio_only",
            )
        raise VideoProcessingError(
            "That file isn't a valid video. Supported formats: `.mp4`, `.mov`, `.webm`.",
            code="no_video_stream",
        )

    # Prefer default video stream; otherwise first eligible video stream
    selected_video = next(
        (
            s
            for s in real_video_candidates
            if isinstance(s.get("disposition"), dict) and s["disposition"].get("default") == 1
        ),
        real_video_candidates[0],
    )
    video_codec = str(selected_video.get("codec_name") or "").lower()
    if video_codec not in allowed_video:
        raise VideoProcessingError(
            "That video codec isn't supported. Please upload a standard `.mp4`, `.mov`, or `.webm` video.",
            code="unsupported_video_codec",
        )

    # Verify finite positive duration if reported by format or video stream
    raw_fmt_dur = fmt_info.get("duration")
    raw_vid_dur = selected_video.get("duration")
    if raw_fmt_dur is not None and _parse_positive_duration(raw_fmt_dur) is None:
        raise VideoProcessingError(
            "That video appears malformed or empty.",
            code="invalid_duration",
        )
    if raw_vid_dur is not None and _parse_positive_duration(raw_vid_dur) is None:
        raise VideoProcessingError(
            "That video appears malformed or empty.",
            code="invalid_duration",
        )

    selected_audio: dict[str, Any] | None = None
    if allowed_audio_candidates:
        selected_audio = next(
            (
                s
                for s in allowed_audio_candidates
                if isinstance(s.get("disposition"), dict) and s["disposition"].get("default") == 1
            ),
            allowed_audio_candidates[0],
        )

    audio_idx = int(selected_audio["index"]) if selected_audio is not None else None
    audio_codec = (
        str(selected_audio.get("codec_name") or "").lower()
        if selected_audio is not None
        else None
    )

    if container_kind == "webm":
        out_format, out_ext = "webm", ".webm"
    elif video_codec in MP4_VIDEO_CODECS and (
        audio_codec is None or audio_codec in MP4_AUDIO_CODECS
    ):
        out_format, out_ext = "mp4", ".mp4"
    else:
        out_format, out_ext = "mov", ".mov"

    return int(selected_video["index"]), audio_idx, out_format, out_ext


def clean_video_bytes(
    data: bytes,
    *,
    max_bytes: int = MAX_VIDEO_BYTES,
    ffprobe_timeout: float = FFPROBE_TIMEOUT_SECONDS,
    ffmpeg_timeout: float = FFMPEG_TIMEOUT_SECONDS,
) -> CleanedVideo:
    """Validate video bytes by content and remux into a clean, metadata-free container.

    Never returns original uncleaned bytes. Always cleans up temporary files.
    """
    effective_max = min(MAX_VIDEO_BYTES, int(max_bytes))
    if effective_max < 1:
        raise VideoTooLargeError("That video exceeds this server's upload limit.")

    if not data:
        raise VideoProcessingError("The uploaded video file was empty.", code="empty_video")
    if len(data) > effective_max:
        raise VideoTooLargeError(
            f"That video is too large. Maximum file size is {format_size_limit(effective_max)}."
        )

    container_kind = sniff_video_container(data)
    if container_kind is None:
        raise VideoProcessingError(
            "That file isn't a valid video. Supported formats: `.mp4`, `.mov`, `.webm`.",
            code="invalid_container",
        )

    ffprobe_bin = find_ffmpeg_binary("ffprobe")
    ffmpeg_bin = find_ffmpeg_binary("ffmpeg")
    if not ffprobe_bin or not ffmpeg_bin:
        log.warning("Confessions video processing unavailable: ffmpeg/ffprobe not found")
        raise VideoUnavailableError()

    input_demuxer = "matroska" if container_kind == "webm" else "mov"
    window_kwargs = _subprocess_window_kwargs()

    tmpdir = Path(tempfile.mkdtemp(prefix="pooperscooper_vid_"))
    try:
        try:
            os.chmod(tmpdir, 0o700)
        except OSError:
            pass

        in_path = tmpdir / "input.bin"
        in_path.write_bytes(data)

        probe_cmd: list[str] = [
            ffprobe_bin,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            input_demuxer,
        ]
        if input_demuxer == "mov":
            probe_cmd.extend(["-enable_drefs", "0"])
        probe_cmd.extend(
            [
                "-show_format",
                "-show_streams",
                "-show_chapters",
                "-of",
                "json",
                str(in_path),
            ]
        )

        try:
            probe_proc = subprocess.run(
                probe_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=ffprobe_timeout,
                shell=False,
                check=False,
                **window_kwargs,
            )
        except subprocess.TimeoutExpired as exc:
            log.warning("Confessions ffprobe timed out")
            raise VideoTimeoutError() from exc
        except OSError as exc:
            log.warning("Confessions ffprobe failed to start: %s", type(exc).__name__)
            raise VideoUnavailableError() from exc

        probe_stderr = (probe_proc.stderr or b"").decode("utf-8", errors="replace")
        if probe_proc.returncode != 0 or _stderr_has_fatal_marker(probe_stderr):
            raise VideoProcessingError(
                "That file isn't a valid video. Supported formats: `.mp4`, `.mov`, `.webm`.",
                code="ffprobe_failed",
            )

        try:
            probe_json = json.loads((probe_proc.stdout or b"").decode("utf-8", errors="strict"))
        except Exception as exc:
            raise VideoProcessingError(
                "That file isn't a valid video. Supported formats: `.mp4`, `.mov`, `.webm`.",
                code="ffprobe_bad_json",
            ) from exc

        if not isinstance(probe_json, dict):
            raise VideoProcessingError(
                "That file isn't a valid video. Supported formats: `.mp4`, `.mov`, `.webm`.",
                code="ffprobe_bad_json",
            )

        video_idx, audio_idx, out_format, out_ext = _select_streams_and_target(
            probe_json,
            container_kind=container_kind,
        )

        out_path = tmpdir / f"output{out_ext}"
        remux_cmd: list[str] = [
            ffmpeg_bin,
            "-nostdin",
            "-y",
            "-xerror",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-err_detect",
            "explode",
            "-f",
            input_demuxer,
        ]
        if input_demuxer == "mov":
            remux_cmd.extend(["-enable_drefs", "0"])
        remux_cmd.extend(
            [
                "-i",
                str(in_path),
                "-map",
                f"0:{video_idx}",
            ]
        )
        if audio_idx is not None:
            remux_cmd.extend(["-map", f"0:{audio_idx}"])
        remux_cmd.extend(
            [
                "-sn",
                "-dn",
                "-c",
                "copy",
                "-map_metadata",
                "-1",
                "-map_metadata:s",
                "-1",
                "-map_chapters",
                "-1",
                "-fflags",
                "+bitexact",
                "-flags:v",
                "+bitexact",
            ]
        )
        if audio_idx is not None:
            remux_cmd.extend(["-flags:a", "+bitexact"])
        if out_format in {"mp4", "mov"}:
            remux_cmd.extend(["-movflags", "+faststart"])
        remux_cmd.extend(["-f", out_format, str(out_path)])

        try:
            remux_proc = subprocess.run(
                remux_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=ffmpeg_timeout,
                shell=False,
                check=False,
                **window_kwargs,
            )
        except subprocess.TimeoutExpired as exc:
            log.warning("Confessions ffmpeg remux timed out")
            raise VideoTimeoutError() from exc
        except OSError as exc:
            log.warning("Confessions ffmpeg failed to start: %s", type(exc).__name__)
            raise VideoUnavailableError() from exc

        remux_stderr = (remux_proc.stderr or b"").decode("utf-8", errors="replace")
        if remux_proc.returncode != 0 or _stderr_has_fatal_marker(remux_stderr):
            log.warning("Confessions ffmpeg remux failed (rc=%s)", remux_proc.returncode)
            raise VideoProcessingError(
                "Couldn't process that video. Please try a different `.mp4`, `.mov`, or `.webm` file.",
                code="ffmpeg_failed",
            )

        if not out_path.is_file():
            raise VideoProcessingError(
                "Couldn't process that video. Please try a different `.mp4`, `.mov`, or `.webm` file.",
                code="empty_output",
            )

        out_size = out_path.stat().st_size
        if out_size <= 0:
            raise VideoProcessingError(
                "Couldn't process that video. Please try a different `.mp4`, `.mov`, or `.webm` file.",
                code="empty_output",
            )
        if out_size > effective_max:
            raise VideoTooLargeError(
                f"That video is too large after processing. Maximum file size is {format_size_limit(effective_max)}."
            )

        cleaned_bytes = out_path.read_bytes()
        if not cleaned_bytes or len(cleaned_bytes) > effective_max:
            raise VideoTooLargeError(
                f"That video is too large after processing. Maximum file size is {format_size_limit(effective_max)}."
            )

        return CleanedVideo(data=cleaned_bytes, ext=out_ext, format_name=out_format)
    finally:
        _cleanup_temp_dir(tmpdir)


def _get_default_semaphore(loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
    sem = _LOOP_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_VIDEO_JOBS)
        _LOOP_SEMAPHORES[loop] = sem
    return sem


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


async def clean_video_bytes_async(
    data: bytes,
    *,
    max_bytes: int = MAX_VIDEO_BYTES,
    semaphore: asyncio.Semaphore | None = None,
    ffprobe_timeout: float = FFPROBE_TIMEOUT_SECONDS,
    ffmpeg_timeout: float = FFMPEG_TIMEOUT_SECONDS,
) -> CleanedVideo:
    """Run clean_video_bytes in a worker thread with bounded concurrency.

    The concurrency slot stays held until the worker thread actually finishes,
    even if the awaiting coroutine is cancelled.
    """
    loop = asyncio.get_running_loop()
    sem = semaphore if semaphore is not None else _get_default_semaphore(loop)
    await sem.acquire()

    def _worker() -> CleanedVideo:
        try:
            return clean_video_bytes(
                data,
                max_bytes=max_bytes,
                ffprobe_timeout=ffprobe_timeout,
                ffmpeg_timeout=ffmpeg_timeout,
            )
        finally:
            try:
                loop.call_soon_threadsafe(sem.release)
            except RuntimeError:
                pass

    try:
        fut = loop.run_in_executor(None, _worker)
    except BaseException:
        sem.release()
        raise

    fut.add_done_callback(_consume_future_exception)
    return await asyncio.shield(fut)
