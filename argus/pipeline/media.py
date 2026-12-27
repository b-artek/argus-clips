"""Small ffmpeg and ffprobe helpers: what is in a file, stills from it, and its audio."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class MediaError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class MediaInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool


@dataclass(frozen=True, slots=True)
class Frame:
    path: Path
    t: float  # seconds from the start of the file


def run(cmd: list[str], *, cwd: Path | None = None, timeout: float = 300) -> subprocess.CompletedProcess:
    """Run a tool and return its output. Raises MediaError with the tail of its error text."""
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{Path(cmd[0]).stem} took longer than {timeout:.0f}s") from None
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-6:]
        raise MediaError(f"{Path(cmd[0]).stem} failed: " + " | ".join(tail))
    return proc


def probe(ffprobe: str, path: Path) -> MediaInfo:
    proc = run([
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate:format=duration",
        "-of", "json", str(path),
    ], timeout=30)
    data = json.loads(proc.stdout)
    if not data.get("streams"):
        raise MediaError(f"{path.name} has no video")
    stream = data["streams"][0]
    num, _, den = stream.get("avg_frame_rate", "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    audio = run([ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index", "-of", "csv=p=0",
                 str(path)], timeout=30)
    return MediaInfo(
        duration=float(data["format"]["duration"]),
        width=int(stream["width"]), height=int(stream["height"]),
        fps=fps, has_audio=bool(audio.stdout.strip()),
    )


def extract_keyframes(ffmpeg: str, path: Path, out_dir: Path, *, width: int | None = None,
                      quality: int = 3) -> list[Frame]:
    """Save every keyframe as a JPEG. Decoding only keyframes makes this take a second or two
    for a 90-second clip, and Twitch sends one every 2 seconds, which is plenty for sampling."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("kf_*.jpg"):
        old.unlink()
    cmd = [ffmpeg, "-hide_banner", "-v", "error", "-y", "-skip_frame", "nokey", "-i", str(path), "-an"]
    if width:
        cmd += ["-vf", f"scale={width}:-2"]
    # Name each still by its timestamp in milliseconds, so times survive without a second pass.
    cmd += ["-fps_mode", "passthrough", "-frame_pts", "1", "-enc_time_base", "1/1000", "-q:v", str(quality),
            str(out_dir / "kf_%08d.jpg")]
    run(cmd, timeout=120)
    frames = sorted(
        (Frame(p, int(p.stem.partition("_")[2]) / 1000.0) for p in out_dir.glob("kf_*.jpg")),
        key=lambda f: f.t,
    )
    if not frames:
        raise MediaError(f"no keyframes could be read from {path.name}")
    first = frames[0].t  # MPEG-TS timestamps rarely start at zero; make them relative to the file
    return [Frame(f.path, round(f.t - first, 3)) for f in frames]


def spread(frames: list[Frame], count: int) -> list[Frame]:
    """`count` frames spread evenly across the list (all of them if there are fewer)."""
    if len(frames) <= count:
        return list(frames)
    step = (len(frames) - 1) / (count - 1)
    return [frames[round(i * step)] for i in range(count)]


def measure_loudness(ffmpeg: str, path: Path, start: float, duration: float) -> float | None:
    """Integrated loudness in LUFS of one stretch of a file, or None if it is silent or cannot be measured.

    Audio only, so it takes well under a second for a minute of footage.
    """
    try:
        proc = run([ffmpeg, "-hide_banner", "-nostats", "-ss", f"{max(0.0, start):.3f}", "-t", f"{duration:.3f}",
                    "-i", str(path), "-vn", "-af", "loudnorm=print_format=json", "-f", "null", "-"], timeout=60)
    except MediaError:
        return None
    text = proc.stderr.decode("utf-8", errors="replace")
    begin, end = text.rfind("{"), text.rfind("}")
    if begin < 0 or end < begin:
        return None
    try:
        loudness = float(json.loads(text[begin:end + 1])["input_i"])
    except (ValueError, KeyError):
        return None
    return loudness if loudness > -60 else None  # "-inf" and near-silence: nothing to normalise


def extract_audio(ffmpeg: str, path: Path, out_path: Path) -> Path:
    """Mono 16 kHz FLAC: small to upload and what speech-to-text models expect."""
    run([ffmpeg, "-hide_banner", "-v", "error", "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "flac", str(out_path)], timeout=120)
    return out_path
