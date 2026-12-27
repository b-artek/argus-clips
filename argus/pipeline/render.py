"""Turn a raw clip into the finished 1080x1920 video with ffmpeg.

Three layouts:
  stack  the streamer's facecam on top (1080x640), gameplay below (1080x1280)
  blur   used when no facecam was found: gameplay across the middle over a blurred fill
  wide   used when the camera is the whole picture: the whole frame over a blurred fill, nothing cut off

ffmpeg runs from the data folder with relative forward-slash paths, because its
filter syntax treats drive-letter colons and spaces as punctuation.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .facecam import Rect
from .media import MediaError, MediaInfo, measure_loudness, run

log = logging.getLogger(__name__)

OUT_W, OUT_H, PANEL_H = 1080, 1920, 640
GAME_H = OUT_H - PANEL_H
FPS = 30
ASSETS_FONTS = Path(__file__).resolve().parent.parent.parent / "assets" / "fonts"
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./-]+$")

# Capped at 5 Mbit/s so a 75-second clip stays under Telegram's 50 MB limit for bots.
ENCODERS = {
    "h264_nvenc": ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", "23", "-b:v", "0",
                   "-maxrate", "5M", "-bufsize", "10M", "-g", "60"],
    "libx264": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-maxrate", "5M", "-bufsize", "10M", "-g", "60"],
}


@dataclass(frozen=True, slots=True)
class RenderResult:
    path: Path
    layout: str
    encoder: str
    seconds: float  # how long the render took
    size: int


def pick_encoder(ffmpeg: str) -> str:
    """NVENC when the graphics card can do it (the PC), software x264 otherwise (the server)."""
    try:
        run([ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=1080x1920:r=30:d=0.2",
             *ENCODERS["h264_nvenc"], "-f", "null", "-"], timeout=30)
        return "h264_nvenc"
    except MediaError as e:
        log.info("NVENC is not available (%s); using software encoding", str(e)[:120])
        return "libx264"


def sync_fonts(data_root: Path) -> Path:
    """Copy the caption fonts next to the data so ffmpeg can reach them by a relative path."""
    target = data_root / "fonts"
    target.mkdir(parents=True, exist_ok=True)
    for font in ASSETS_FONTS.glob("*.ttf"):
        copy = target / font.name
        if not copy.exists() or copy.stat().st_size != font.stat().st_size:
            shutil.copy2(font, copy)
    return target


def even(value: float) -> int:
    return int(value) // 2 * 2


TARGET_LUFS = -14.0  # what short-form platforms normalise to
MAX_BOOST_DB, MAX_CUT_DB = 18.0, -12.0


def gain_for(measured_lufs: float | None) -> float:
    """Decibels to add so the clip lands on the target loudness. Nothing when the source could not be measured."""
    if measured_lufs is None:
        return 0.0
    return round(max(MAX_CUT_DB, min(MAX_BOOST_DB, TARGET_LUFS - measured_lufs)), 2)


# A campaign's banner graphic, centred. It is shown this tall, so the lettering is the same size
# whatever the length of the name, and never wider than this, which keeps it clear of the apps'
# buttons on the right.
BANNER_H = 124
BANNER_W = 760


@dataclass(frozen=True, slots=True)
class Patch:
    """One part of the picture to blur for part of a clip: a box in the raw footage's own pixels, and
    the seconds of the finished clip it is blurred for.

    Made for two clips where the game showed nudity: the blur was wanted "only when the character goes
    nude and only cover the nude bit". The box and times were found by eye from the footage; nothing
    in Argus works them out yet.
    """

    x: int
    y: int
    w: int
    h: int
    start: float
    end: float
    more: tuple[tuple[float, float], ...] = ()  # further (start, end) stretches the same box is blurred for

    def chain(self, source: str, n: int = 0) -> str:
        """`source` with this patch blurred: the box is cut out, shrunk to a few patches of colour, blown
        back up and laid over the original for the seconds it applies.

        The times are on the filters' clock, which `filtergraph` starts at nought on the clip's first
        frame. Counting frames instead is no better: a recording with a jump in its timestamps falls
        behind the finished clip's clock (one clip, 2.8 s late by its 30th second).
        """
        when = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in ((self.start, self.end), *self.more))
        # About 120 pixels to a patch of colour. At 60 the two legs of a figure could still be told apart.
        small = f"{max(2, self.w // 120)}:{max(2, self.h // 120)}"
        tag = f"patch{n}" if n else "patch"  # each box has its own names when there are several
        return (f"{source},split=2[{tag}_under][{tag}_cut];"
                f"[{tag}_cut]crop={self.w}:{self.h}:{self.x}:{self.y},scale={small}:flags=area,"
                f"scale={self.w}:{self.h}:flags=bicubic[{tag}_over];"
                f"[{tag}_under][{tag}_over]overlay={self.x}:{self.y}:enable='{when}'")


# How far the game picture is shrunk before being blown back up when it has to be hidden. At 180 the
# 1080 by 1280 panel becomes 6 by 7 patches of colour, and most of the colour is taken out as well.
# Tried at 60 first (18 by 21) on two clips of a nude game character: the figure was still plainly
# a naked body from behind. Do not make this smaller without looking at the result on a real clip.
HIDE_FACTOR = 180

# How far before the clip's first frame ffmpeg is asked to start reading. A recording can only be
# opened at a keyframe, and the keyframe at or before a given moment may be seconds earlier. Earlier versions
# asked for the clip's start itself: the sound began there, but the picture began
# at the next keyframe, up to 2.9 seconds later on the clips measured, and every clip opened on a
# blank or frozen picture. Reading from well before and cutting both picture and sound at the same
# instant inside the filters starts them together. Ten seconds covers any keyframe spacing seen.
SEEK_LEAD_S = 10.0


def filtergraph(info: MediaInfo, facecam: Rect | None, ass_rel: str, fonts_rel: str = "fonts",
                gain_db: float = 0.0, banner_y: int | None = None, whole: bool = False,
                hide_game: bool = False, patch: Patch | tuple[Patch, ...] | None = None,
                lead: float = 0.0, duration: float = 0.0) -> tuple[str, str]:
    """The filter chain and the layout name it produces.

    With `duration`, picture and sound are both cut to the `duration` seconds that begin `lead`
    seconds into what ffmpeg reads, and their clocks restart at nought there, so the two begin and
    end together and everything after (captions, a timed blur) counts from the clip's first frame.

    With `patch`, one box of the raw picture is blurred for part of the clip, before anything else is
    done to it, in any layout.

    With `hide_game`, the game half of a "stack" clip is blurred beyond recognition for the whole clip
    and the streamer's camera is left sharp. For a clip the review flags for nudity (for example a nude game character),
    the reaction is the clip, and the platforms remove what the game is showing. It does
    nothing in the other layouts, where there is no separate camera to keep.

    With `banner_y`, a second input (a campaign's banner graphic, with transparency) is laid over the
    finished picture, centred across the frame with its middle that far down.
    With `whole`, the layout is "wide": the camera is the whole picture, so the whole frame is shown.
    Two panels would show the same person twice, and any crop can cut off what they are holding up
    (a column centred on a streamer's face cut their card camera in half).
    """
    burn = f"ass=f={ass_rel}:fontsdir={fonts_rel},format=yuv420p[v]"
    if banner_y is not None:
        burn = (
            f"ass=f={ass_rel}:fontsdir={fonts_rel}[captioned];"
            f"[1:v]scale=w='min({BANNER_W},iw*{BANNER_H}/ih)':h=-2:flags=lanczos,format=rgba[banner];"
            f"[captioned][banner]overlay=x=(W-w)/2:y={banner_y}-h/2:format=auto,format=yuv420p[v]"
        )
    # A plain gain to the target loudness, then a limiter so shouting cannot clip (0.84 is -1.5 dB).
    window = f"start={lead:.3f}:duration={duration:.3f}"
    cut_a = f"atrim={window},asetpts=PTS-STARTPTS," if duration > 0 else ""
    cut_v = f",trim={window},setpts=PTS-STARTPTS" if duration > 0 else ""
    audio = f"[0:a]{cut_a}volume={gain_db}dB,alimiter=limit=0.84:attack=5:release=50:level=false,aresample=48000[a]"
    source = f"[0:v]fps={FPS}{cut_v}"
    for n, box in enumerate(patch if isinstance(patch, (tuple, list)) else ((patch,) if patch else ())):
        source = box.chain(source, n)
    if facecam is not None and not whole:
        game_w = min(even(info.height * OUT_W / GAME_H), even(info.width))
        game_x = even((info.width - game_w) / 2)
        hide = (f"scale={OUT_W // HIDE_FACTOR}:{GAME_H // HIDE_FACTOR}:flags=area,"
                f"scale={OUT_W}:{GAME_H}:flags=bicubic,eq=saturation=0.3:brightness=-0.08," if hide_game else "")
        video = (
            f"{source},split=2[g][f];"
            f"[g]crop={game_w}:{even(info.height)}:{game_x}:0,scale={OUT_W}:{GAME_H}:flags=lanczos,{hide}setsar=1[game];"
            f"[f]crop={facecam.w}:{facecam.h}:{facecam.x}:{facecam.y},scale={OUT_W}:{PANEL_H}:flags=lanczos,setsar=1[face];"
            f"[face][game]vstack=inputs=2,{burn}"
        )
        return f"{video};{audio}", "stack"
    # Gameplay with no facecam loses its outer edges to a 4:3 band, which shows it bigger. A camera
    # scene keeps every pixel: what matters in it can be anywhere.
    band_w = even(info.width) if whole else min(even(info.height * 4 / 3), even(info.width))
    band_x = even((info.width - band_w) / 2)
    band_h = even(OUT_W * info.height / band_w)
    video = (
        f"{source},split=2[b][c];"
        # Blur a quarter-size copy and scale it back up: looks the same, costs a fraction of the time.
        f"[b]scale={OUT_W // 4}:{OUT_H // 4}:force_original_aspect_ratio=increase,crop={OUT_W // 4}:{OUT_H // 4},"
        f"boxblur=6:2,scale={OUT_W}:{OUT_H}:flags=bilinear,eq=brightness=-0.10[bg];"
        f"[c]crop={band_w}:{even(info.height)}:{band_x}:0,scale={OUT_W}:{band_h}:flags=lanczos,setsar=1[fg];"
        f"[bg][fg]overlay=0:{(OUT_H - band_h) // 2},{burn}"
    )
    return f"{video};{audio}", "wide" if whole else "blur"


def render(*, ffmpeg: str, data_root: Path, raw: Path, ass: Path, out: Path, info: MediaInfo,
           clip_in: float, clip_out: float, facecam: Rect | None, encoder: str,
           banner: Path | None = None, banner_y: int = 0, whole: bool = False,
           hide_game: bool = False, patch: Patch | tuple[Patch, ...] | None = None) -> RenderResult:
    """Render [clip_in, clip_out] of `raw` with the captions in `ass` burned in. All paths must be inside data_root.

    `banner` is a campaign's banner graphic (a PNG with transparency, anywhere on disk), laid over the
    picture with its middle `banner_y` pixels down the frame.
    """
    rel = {name: p.resolve().relative_to(data_root.resolve()).as_posix() for name, p in (("raw", raw), ("ass", ass), ("out", out))}
    for name, value in rel.items():
        if not _SAFE_PATH.match(value):
            raise MediaError(f"the {name} path has characters ffmpeg's filters cannot take: {value}")
    if banner is not None and not banner.is_file():
        raise MediaError(f"the campaign's banner graphic is missing: {banner}")
    duration = max(1.0, clip_out - clip_in)
    clip_in = max(0.0, clip_in)
    gain = gain_for(measure_loudness(ffmpeg, raw, clip_in, duration))
    seek = max(0.0, clip_in - SEEK_LEAD_S)  # see SEEK_LEAD_S: read from before the clip, cut exactly in the filters
    lead = clip_in - seek
    graph, layout = filtergraph(info, facecam, rel["ass"], gain_db=gain, banner_y=banner_y if banner else None,
                                whole=whole, hide_game=hide_game, patch=patch, lead=lead, duration=duration)
    cmd = [
        ffmpeg, "-hide_banner", "-v", "error", "-y",
        # One second more than is kept, so the last frames are there to be cut and not missing.
        "-ss", f"{seek:.3f}", "-t", f"{lead + duration + 1.0:.3f}", "-i", rel["raw"],
        # A still image is an input, not part of the filter text, so its path may hold a drive letter and spaces.
        *(["-i", str(banner)] if banner else []),
        "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
        *ENCODERS[encoder],
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", rel["out"],
    ]
    started = time.perf_counter()
    run(cmd, cwd=data_root, timeout=300)
    return RenderResult(out, layout, encoder, round(time.perf_counter() - started, 2), out.stat().st_size)
