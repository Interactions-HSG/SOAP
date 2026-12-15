"""Turn a video into a handful of still images (needs the free tool ``ffmpeg``).

Only used for models that cannot read video directly.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def video_duration(path: Path) -> float | None:
    """Length of the video in seconds, or ``None`` if it cannot be determined."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return float(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def extract_frames(path: Path, count: int, out_dir: Path, max_width: int = 768) -> list[Path]:
    """Save ``count`` evenly spaced JPEG frames of ``path`` into ``out_dir``."""
    if not ffmpeg_available():
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = video_duration(path)
    if not duration or duration <= 0:
        timestamps = [0.0]
    else:
        timestamps = [duration * (index + 0.5) / count for index in range(count)]

    frames: list[Path] = []
    for index, timestamp in enumerate(timestamps, start=1):
        target = out_dir / f"{path.stem}_frame{index:02d}.jpg"
        command = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-ss", f"{timestamp:.2f}",
            "-i", str(path),
            "-frames:v", "1",
            "-vf", f"scale='min({max_width},iw)':-2",
            "-q:v", "4",
            str(target),
        ]  # fmt: skip
        try:
            subprocess.run(command, capture_output=True, timeout=120, check=True)
        except (OSError, subprocess.SubprocessError):
            continue
        if target.is_file() and target.stat().st_size > 0:
            frames.append(target)
    return frames
