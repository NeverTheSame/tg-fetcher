"""Video processing helpers: ffmpeg keyframe sampling + audio extraction.

We do NOT transcribe here. Audio is returned as raw bytes so it can be base64-
encoded and sent to a multimodal model (Gemini 2.5 Flash via OpenRouter) that
ingests audio + images + text in a single chat-completions call.

All work is CPU/IO-blocking, so callers should wrap with asyncio.to_thread.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

log = logging.getLogger(__name__)


FRAME_WIDTH = 720
DEFAULT_FRAME_COUNT = 6
AUDIO_BITRATE = "48k"
AUDIO_SR = 16000
AUDIO_FORMAT = "mp3"
# Gemini accepts up to ~9.5h of audio; we cap to keep base64 payloads sane.
MAX_AUDIO_BYTES = 12 * 1024 * 1024  # 12 MB mp3 ≈ 30+ minutes mono @48k


@dataclass
class VideoArtifacts:
    duration_s: float | None
    frames: list[bytes]            # JPEG bytes, ordered by time
    audio_bytes: bytes | None      # raw mp3 bytes, ready to base64-encode
    audio_format: str              # "mp3" (matches what we asked ffmpeg for)
    workdir: str                   # temp dir caller is responsible to clean


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _probe_duration(path: str) -> float | None:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "csv=p=0",
                path,
            ],
            stderr=subprocess.STDOUT,
            timeout=20,
        )
        s = out.decode().strip()
        return float(s) if s else None
    except Exception:  # noqa: BLE001
        log.exception("ffprobe duration failed")
        return None


def _sample_frames(video_path: str, count: int, workdir: str) -> list[bytes]:
    duration = _probe_duration(video_path) or 0.0
    if duration <= 0:
        out_pattern = os.path.join(workdir, "frame_%03d.jpg")
        try:
            subprocess.check_call(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-i", video_path,
                    "-vf", f"thumbnail,scale={FRAME_WIDTH}:-1",
                    "-frames:v", str(count),
                    out_pattern,
                ],
                timeout=120,
            )
        except Exception:  # noqa: BLE001
            log.exception("ffmpeg thumbnail extraction failed")
            return []
    else:
        margin = max(0.5, duration * 0.05)
        usable = max(duration - 2 * margin, 0.0)
        if count <= 1 or usable <= 0:
            times = [duration / 2]
        else:
            step = usable / (count - 1)
            times = [margin + i * step for i in range(count)]

        for idx, ts in enumerate(times):
            out_path = os.path.join(workdir, f"frame_{idx:03d}.jpg")
            try:
                subprocess.check_call(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-ss", f"{ts:.2f}",
                        "-i", video_path,
                        "-frames:v", "1",
                        "-vf", f"scale={FRAME_WIDTH}:-1",
                        "-q:v", "5",
                        out_path,
                    ],
                    timeout=30,
                )
            except Exception:  # noqa: BLE001
                log.warning("ffmpeg frame extraction failed at ts=%.2f", ts)

    frames: list[bytes] = []
    for name in sorted(os.listdir(workdir)):
        if not name.startswith("frame_") or not name.endswith(".jpg"):
            continue
        with open(os.path.join(workdir, name), "rb") as fh:
            frames.append(fh.read())
    return frames


def _extract_audio(video_path: str, workdir: str) -> bytes | None:
    out_path = os.path.join(workdir, f"audio.{AUDIO_FORMAT}")
    try:
        subprocess.check_call(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", video_path,
                "-vn",
                "-ac", "1",
                "-ar", str(AUDIO_SR),
                "-b:a", AUDIO_BITRATE,
                out_path,
            ],
            timeout=180,
        )
    except Exception:  # noqa: BLE001
        log.exception("ffmpeg audio extraction failed")
        return None
    if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        return None
    size = os.path.getsize(out_path)
    if size > MAX_AUDIO_BYTES:
        log.warning("Audio %d bytes exceeds cap %d; skipping", size, MAX_AUDIO_BYTES)
        return None
    with open(out_path, "rb") as fh:
        return fh.read()


def process_video_blocking(
    video_bytes: bytes, frame_count: int = DEFAULT_FRAME_COUNT
) -> VideoArtifacts:
    """Write video to temp dir, sample frames, extract audio bytes."""
    workdir = tempfile.mkdtemp(prefix="tgf_ig_")
    video_path = os.path.join(workdir, "video.mp4")
    with open(video_path, "wb") as fh:
        fh.write(video_bytes)

    duration = _probe_duration(video_path)

    if not ffmpeg_available():
        log.error("ffmpeg/ffprobe not installed; skipping frame & audio extraction")
        return VideoArtifacts(
            duration_s=duration, frames=[], audio_bytes=None,
            audio_format=AUDIO_FORMAT, workdir=workdir,
        )

    frames = _sample_frames(video_path, frame_count, workdir)
    audio_bytes = _extract_audio(video_path, workdir)

    return VideoArtifacts(
        duration_s=duration,
        frames=frames,
        audio_bytes=audio_bytes,
        audio_format=AUDIO_FORMAT,
        workdir=workdir,
    )


def cleanup_workdir(workdir: str) -> None:
    try:
        shutil.rmtree(workdir, ignore_errors=True)
    except Exception:  # noqa: BLE001
        log.exception("Failed to cleanup workdir %s", workdir)


def sample_image_frames_blocking(image_bytes_list: list[bytes]) -> list[bytes]:
    """Re-encode/resize still images to keep the vision payload small."""
    if not image_bytes_list:
        return []
    if not ffmpeg_available():
        return image_bytes_list
    out: list[bytes] = []
    workdir = tempfile.mkdtemp(prefix="tgf_ig_img_")
    try:
        for idx, raw in enumerate(image_bytes_list):
            src = os.path.join(workdir, f"src_{idx}.bin")
            dst = os.path.join(workdir, f"out_{idx}.jpg")
            with open(src, "wb") as fh:
                fh.write(raw)
            try:
                subprocess.check_call(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-i", src,
                        "-vf", f"scale={FRAME_WIDTH}:-1",
                        "-q:v", "5",
                        dst,
                    ],
                    timeout=30,
                )
                with open(dst, "rb") as fh:
                    out.append(fh.read())
            except Exception:  # noqa: BLE001
                out.append(raw)
    finally:
        cleanup_workdir(workdir)
    return out
