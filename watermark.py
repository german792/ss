"""Animated corner-switching watermark overlay for Light AI videos."""

from __future__ import annotations

import asyncio
import json
import math
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class VideoInfo:
    width: int
    height: int
    duration: float
    has_audio: bool


def probe_video(video_path: str | Path) -> VideoInfo:
    """Return width, height, duration, and audio presence using ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_format",
        "-show_streams",
        "-of", "json",
        str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)

    video_stream = None
    has_audio = False
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and video_stream is None:
            video_stream = s
        elif s.get("codec_type") == "audio":
            has_audio = True

    if not video_stream:
        raise RuntimeError(f"No video stream found in {video_path}")

    width = int(video_stream["width"])
    height = int(video_stream["height"])

    duration = 0.0
    for cand in (
        video_stream.get("duration"),
        data.get("format", {}).get("duration"),
    ):
        if cand is not None:
            try:
                duration = float(cand)
                if duration > 0:
                    break
            except (TypeError, ValueError):
                pass
    if duration <= 0:
        duration = 5.0

    return VideoInfo(width=width, height=height, duration=duration, has_audio=has_audio)


def apply_watermark_sync(
    input_path: str | Path,
    output_path: str | Path,
    watermark_path: str | Path,
    *,
    scale: float = 0.16,
    interval_seconds: float = 3.0,
    fade_seconds: float = 0.45,
    margin: int = 24,
    opacity: float = 0.92,
) -> Path:
    """Overlay an animated VP9-alpha watermark that fades in/out across corners.

    The watermark appears in one corner, glows, smoothly fades out, and reappears
    in the next corner (top-left -> bottom-right -> top-right -> bottom-left).
    """
    input_path = Path(input_path)
    output_path = Path(output_path)
    watermark_path = Path(watermark_path)

    if not input_path.exists():
        raise FileNotFoundError(f"Input video not found: {input_path}")
    if not watermark_path.exists():
        raise FileNotFoundError(f"Watermark file not found: {watermark_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    info = probe_video(input_path)
    wm_info = probe_video(watermark_path)

    # Guarantee at least 2 corner appearances even on short (4-6s) clips
    if info.duration <= max(interval_seconds * 1.9, 6.0):
        slot = max(1.8, info.duration / 2.0)
    else:
        slot = max(2.0, interval_seconds)

    fade_d = min(fade_seconds, slot * 0.25)
    fade_out_start = max(0.05, slot - fade_d)

    # Watermark size proportional to the shorter video dimension (even pixels)
    wm_size = max(72, int(round(min(info.width, info.height) * scale / 2.0) * 2))
    eff_margin = max(12, min(margin, int(min(info.width, info.height) * 0.05)))

    wm_fps = 25
    slot_frames = max(10, int(round(slot * wm_fps)))
    wm_src_dur = max(0.5, wm_info.duration)
    pts_factor = slot / wm_src_dur

    # Corner index: 0=top-left, 1=bottom-right, 2=top-right, 3=bottom-left
    # Evaluated dynamically per frame; switches at exact t = k * slot while alpha == 0
    slot_expr = f"{slot:.4f}"
    idx_expr = f"mod(floor(t/{slot_expr}),4)"
    x_expr = (
        f"if(eq({idx_expr},0),{eff_margin},"
        f"if(eq({idx_expr},1),W-w-{eff_margin},"
        f"if(eq({idx_expr},2),W-w-{eff_margin},{eff_margin})))"
    )
    y_expr = (
        f"if(eq({idx_expr},0),{eff_margin},"
        f"if(eq({idx_expr},1),H-h-{eff_margin},"
        f"if(eq({idx_expr},2),{eff_margin},H-h-{eff_margin})))"
    )

    # Build filtergraph:
    # 1. Decode VP9 watermark with alpha preserved (-c:v libvpx-vp9 on input 1)
    # 2. Time-scale one watermark glow cycle to exactly `slot` seconds
    # 3. Scale to wm_size x wm_size, enforce rgba + optional global opacity
    # 4. Apply smooth alpha fade-in and fade-out at slot boundaries
    # 5. Loop the faded slot seamlessly across the full video
    # 6. Overlay with dynamic corner-switching x/y expressions
    wm_chain = (
        f"[1:v]format=rgba,"
        f"setpts=(PTS-STARTPTS)*{pts_factor:.6f},"
        f"fps={wm_fps},"
        f"trim=start_frame=0:end_frame={slot_frames},"
        f"setpts=PTS-STARTPTS,"
        f"scale={wm_size}:{wm_size}:flags=lanczos,"
        f"colorchannelmixer=aa={opacity:.3f},"
        f"fade=t=in:st=0:d={fade_d:.3f}:alpha=1,"
        f"fade=t=out:st={fade_out_start:.3f}:d={fade_d:.3f}:alpha=1,"
        f"loop=loop=-1:size={slot_frames}:start=0,"
        f"setpts=N/({wm_fps}*TB)[wm];"
        f"[0:v][wm]overlay=x='{x_expr}':y='{y_expr}':shortest=1:format=auto[vout]"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(input_path),
        "-c:v", "libvpx-vp9",
        "-i", str(watermark_path),
        "-filter_complex", wm_chain,
        "-map", "[vout]",
    ]

    if info.has_audio:
        cmd += ["-map", "0:a?", "-c:a", "copy"]

    cmd += [
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(output_path),
    ]

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"FFmpeg watermark overlay failed (code {proc.returncode}):\n"
            f"{proc.stderr[-1500:]}"
        )

    return output_path


async def apply_watermark(
    input_path: str | Path,
    output_path: str | Path,
    watermark_path: str | Path,
    *,
    scale: float = 0.16,
    interval_seconds: float = 3.0,
    fade_seconds: float = 0.45,
    margin: int = 24,
    opacity: float = 0.92,
) -> Path:
    """Async wrapper around apply_watermark_sync."""
    return await asyncio.to_thread(
        apply_watermark_sync,
        input_path,
        output_path,
        watermark_path,
        scale=scale,
        interval_seconds=interval_seconds,
        fade_seconds=fade_seconds,
        margin=margin,
        opacity=opacity,
    )
