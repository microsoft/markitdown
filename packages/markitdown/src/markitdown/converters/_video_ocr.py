import json
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from textwrap import indent
from typing import BinaryIO

_MAX_SAMPLES = 120
_OCR_TIMEOUT = 60


def _timestamp(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def extract_video_text(file_stream: BinaryIO) -> tuple[bool, str] | None:
    """Return MP4 audio presence and sampled text when the OCR tools can inspect it."""
    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    tesseract = shutil.which("tesseract")
    if not (ffprobe and ffmpeg and tesseract):
        return None

    with tempfile.TemporaryDirectory(prefix="markitdown-mp4-") as directory:
        workdir = Path(directory)
        video = workdir / "input.mp4"
        # MP4 metadata can follow the media data, so the decoder needs seekable input.
        position = file_stream.tell()
        try:
            with video.open("wb") as output:
                shutil.copyfileobj(file_stream, output)
        finally:
            file_stream.seek(position)

        input_options = ["-protocol_whitelist", "file", "-f", "mov"]
        try:
            probe = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    *input_options,
                    "-show_entries",
                    "stream=codec_type:stream_disposition=attached_pic:format=duration",
                    "-of",
                    "json",
                    str(video),
                ],
                capture_output=True,
                check=True,
                timeout=10,
            )
            metadata = json.loads(probe.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            # Leave stream handling to the existing audio converter on probe failure.
            return None

        streams = metadata.get("streams", [])
        has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
        has_video = any(
            stream.get("codec_type") == "video"
            and not stream.get("disposition", {}).get("attached_pic")
            for stream in streams
        )
        if not has_video:
            return has_audio, ""

        try:
            duration = float(metadata.get("format", {}).get("duration", "nan"))
        except ValueError:
            duration = math.nan
        if not math.isfinite(duration) or duration <= 0:
            return has_audio, "Video OCR could not determine the MP4 duration."

        interval = max(1, math.ceil(duration / _MAX_SAMPLES))
        # Use conservative near-duplicate thresholds to retain small text edits.
        filters = (
            f"fps=1/{interval}:round=up,"
            "mpdecimate=hi=128:lo=64:frac=0.001,"
            "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease,"
            "format=gray"
        )
        try:
            subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-filter_threads",
                    "1",
                    *input_options,
                    "-i",
                    str(video),
                    "-map",
                    "0:V:0",
                    "-vf",
                    filters,
                    "-fps_mode",
                    "passthrough",
                    "-enc_time_base",
                    "1:1",
                    "-frames:v",
                    str(_MAX_SAMPLES),
                    "-threads",
                    "1",
                    "-frame_pts",
                    "1",
                    str(workdir / "frame-%012d.png"),
                ],
                capture_output=True,
                check=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return has_audio, "Video OCR could not extract MP4 frames."

        entries = []
        previous_text = ""
        deadline = time.monotonic() + _OCR_TIMEOUT
        for frame in sorted(workdir.glob("frame-*.png")):
            try:
                result = subprocess.run(
                    [tesseract, str(frame), "stdout", "--psm", "11"],
                    capture_output=True,
                    check=True,
                    timeout=max(0.001, deadline - time.monotonic()),
                )
            except subprocess.TimeoutExpired:
                entries.append(
                    "Video OCR timed out before all sampled frames were processed."
                )
                break
            except (OSError, subprocess.CalledProcessError):
                entries.append(
                    "Video OCR stopped because Tesseract could not read a frame."
                )
                break

            text = result.stdout.decode("utf-8", errors="replace").strip()
            normalized_text = " ".join(text.split())
            if text and normalized_text != previous_text:
                seconds = int(frame.stem.removeprefix("frame-"))
                entries.append(f"**{_timestamp(seconds)}**\n\n{indent(text, '    ')}")
            previous_text = normalized_text

        return (
            has_audio,
            "\n\n".join(entries) or "No readable text was found in the sampled frames.",
        )
