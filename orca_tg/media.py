"""Choosing the Bot API method for a file, and shrinking videos that are over
the upload limit with ffmpeg."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

MB = 1024 * 1024
PHOTO_LIMIT = 10 * MB  # sendPhoto
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
VOICE_EXT = {".ogg", ".oga", ".opus"}
AUDIO_EXT = {".mp3", ".m4a", ".flac", ".wav", ".aac"}
ANIMATION_EXT = {".gif"}

# kind -> (Bot API method, multipart field name)
METHODS = {
    "photo": ("sendPhoto", "photo"),
    "video": ("sendVideo", "video"),
    "animation": ("sendAnimation", "animation"),
    "voice": ("sendVoice", "voice"),
    "audio": ("sendAudio", "audio"),
    "document": ("sendDocument", "document"),
}


class MediaError(Exception):
    pass


def detect_kind(path: Path) -> str:
    ext = path.suffix.lower()
    size = path.stat().st_size
    if ext in PHOTO_EXT:
        return "photo" if size <= PHOTO_LIMIT else "document"
    if ext in VIDEO_EXT:
        return "video"
    if ext in ANIMATION_EXT:
        return "animation"
    if ext in VOICE_EXT:
        return "voice"
    if ext in AUDIO_EXT:
        return "audio"
    return "document"


def _duration(path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        ).stdout
        return float(json.loads(out)["format"]["duration"])
    except Exception:
        return None


def prepare_video(path: Path, limit_bytes: int, workdir: Path | None = None) -> Path:
    """Return a path Telegram accepts as a streamable video under ``limit_bytes``.

    MP4 files under the limit are sent as they are. Anything else is
    re-encoded to H.264/AAC MP4 at 720p, CRF 28 then 32; if that is still too
    big, the bitrate is derived from the duration as a last resort.
    """
    size = path.stat().st_size
    if path.suffix.lower() == ".mp4" and size <= limit_bytes:
        return path
    if not shutil.which("ffmpeg"):
        if size <= limit_bytes:
            return path
        raise MediaError(f"{path.name} is {size / MB:.1f} MB (limit {limit_bytes / MB:.0f} MB) and ffmpeg is missing")
    workdir = Path(workdir or tempfile.mkdtemp(prefix="orca-tg-video-"))
    out = workdir / (path.stem + ".tg.mp4")
    scale = "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2"
    attempts: list[list[str]] = [["-crf", "28"], ["-crf", "32"]]
    duration = _duration(path)
    if duration:
        kbps = max(int(limit_bytes * 8 * 0.9 / duration / 1000) - 96, 150)
        attempts.append(["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k"])
    for quality in attempts:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf", scale, "-c:v", "libx264", "-preset", "veryfast",
               *quality, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out)]
        log.info("re-encoding %s (%s)", path.name, " ".join(quality))
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise MediaError(f"ffmpeg failed on {path.name}: {proc.stderr.strip()[-300:]}")
        if out.stat().st_size <= limit_bytes:
            return out
    raise MediaError(f"{path.name} is still over {limit_bytes / MB:.0f} MB after compression; send a shorter clip")
