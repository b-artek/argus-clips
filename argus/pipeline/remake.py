"""Make a clip again from its saved recording, with the owner's changes: where it starts and ends, the
title on screen, and boxes to blur. Triggered from the dashboard.

The recording (raw.ts in the clip's folder) is kept for `[keep] raw_days`, 2 at the time of writing,
so only clips that young can be remade. The first remake keeps the original as clip-original.mp4.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from ..config import CampaignCfg, ChannelCfg, Config
from .captions import credit_y, write_ass
from .facecam import find_facecam
from .media import MediaError, extract_audio, extract_keyframes, probe, run, spread
from .render import Patch, render
from .review import Review, hides_game

MIN_LENGTH_S = 3.0
TITLE_LIMIT = 90
BANNER_DROP = 24  # the same as argus.pipeline.jobs: a banner sits a little lower than the line of text it replaces


@dataclass(frozen=True, slots=True)
class Blur:
    """A box the owner drew on a still, as fractions of the picture (0 to 1), and the seconds of the
    finished clip it covers."""

    x: float
    y: float
    w: float
    h: float
    start: float
    end: float

    def patch(self, width: int, height: int) -> Patch:
        def px(v: float, size: int) -> int:
            return max(0, min(size, int(round(v * size))))

        x, y = px(self.x, width), px(self.y, height)
        w, h = max(8, min(width - x, px(self.w, width))), max(8, min(height - y, px(self.h, height)))
        return Patch(x - x % 2, y - y % 2, w - w % 2, h - h % 2, max(0.0, self.start), max(self.start, self.end))


def recording(folder: Path) -> Path:
    return folder / "raw.ts"


def length_of(cfg: Config, folder: Path) -> float:
    """How long the saved recording is, in seconds. Raises MediaError when it is gone."""
    raw = recording(folder)
    if not raw.is_file():
        raise MediaError(f"the recording behind this clip has been deleted (recordings are kept {cfg.keep.raw_days:g} days)")
    return probe(cfg.tools.ffprobe, raw).duration


def still(cfg: Config, folder: Path, at_s: float, width: int = 640) -> bytes:
    """One frame of the recording at `at_s` seconds, as a JPEG `width` pixels wide."""
    raw = recording(folder)
    if not raw.is_file():
        raise MediaError("the recording behind this clip has been deleted")
    proc = run([cfg.tools.ffmpeg, "-hide_banner", "-v", "error", "-ss", f"{max(0.0, at_s):.2f}", "-i", str(raw),
                "-frames:v", "1", "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-"],
               timeout=30)
    return proc.stdout


def remake(cfg: Config, *, folder: Path, encoder: str, transcriber, channel: ChannelCfg,
           campaign: CampaignCfg | None, review: Review, start_s: float, end_s: float, title: str,
           blurs: tuple[Blur, ...] = ()) -> tuple[Review, str]:
    """Make the clip again into folder/clip.mp4. Returns the review with its new cut and title, and the layout.

    Captions are made again from a fresh transcript of the recording. If transcription fails, the
    clip is made without captions rather than not at all.
    """
    raw = recording(folder)
    info = probe(cfg.tools.ffprobe, raw)
    start_s = max(0.0, min(float(start_s), info.duration - MIN_LENGTH_S))
    end_s = max(start_s + MIN_LENGTH_S, min(float(end_s), info.duration))
    title = " ".join(str(title).split())[:TITLE_LIMIT]
    work = folder / "remake"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        frames = extract_keyframes(cfg.tools.ffmpeg, raw, work / "frames")
        cam = find_facecam([f.path for f in spread(frames, 12)])
        whole = cam is not None and cam.whole_frame
        layout = "wide" if whole else "stack" if cam is not None else "blur"
        words = ()
        if transcriber is not None:
            try:
                audio = extract_audio(cfg.tools.ffmpeg, raw, work / "audio.flac")
                words = transcriber.transcribe(audio, language=channel.language, duration=info.duration).words
            except Exception:  # captions are a nicety here; the cut is what was asked for
                words = ()
        new = dataclasses.replace(review, start_s=start_s, end_s=end_s, hook_title=title)
        banner = Path(campaign.overlay_image) if campaign and campaign.overlay_image else None
        handle = channel.handle or f"@{channel.login}"
        credit = campaign.overlay if campaign and campaign.overlay else f"{handle} on Twitch"
        ass = write_ass(work / "clip.ass", words=list(words), clip_in=start_s, clip_out=end_s, layout=layout,
                        title=title, handle="" if banner else credit,
                        disclosure=channel.disclosure or (campaign.disclosure if campaign else ""))
        patches = tuple(b.patch(info.width, info.height) for b in blurs)
        out = folder / "clip-new.mp4"
        render(ffmpeg=cfg.tools.ffmpeg, data_root=cfg.data_root, raw=raw, ass=ass, out=out, info=info,
               clip_in=start_s, clip_out=end_s, facecam=cam.crop if cam and not whole else None, whole=whole,
               encoder=encoder, banner=banner, banner_y=credit_y(layout, title) + BANNER_DROP,
               # Boxes drawn by the owner replace the automatic whole-game blur: the owner has chosen what to cover.
               hide_game=not patches and hides_game(review.flags, layout), patch=patches or None)
        current = folder / "clip.mp4"
        original = folder / "clip-original.mp4"
        if current.is_file() and not original.exists():
            shutil.copy2(current, original)
        os.replace(out, current)
        return new, layout
    finally:
        shutil.rmtree(work, ignore_errors=True)
