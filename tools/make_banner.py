"""Draws a "twitch.tv/name" banner for a campaign that asks for one but supplies no file.

    python tools/make_banner.py example_campaign            writes assets/campaigns/example_campaign-twitch-banner.png

The result is a PNG with a transparent background, ready for a campaign's `overlay_image`: a purple
tile with the Twitch mark, and a dark bar reading TWITCH.TV/NAME. The lettering is set by ffmpeg in
the caption font, so it matches the clips; the shapes are drawn here.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from argus.config import load_config  # noqa: E402

HEIGHT = 288
TILE = (48, 48, 240, 240)  # left, top, right, bottom of the purple tile
BAR_TOP, BAR_BOTTOM = 80, 208
TEXT_X = 290
PURPLE = (255, 70, 145)  # blue, green, red: Twitch's purple, #9146FF
DARK = (43, 9, 20)  # the bar
WHITE = (255, 255, 255)
LILAC_ASS = "&HFF70A9&"  # the name's colour, #A970FF, as ASS writes colours

# The Twitch mark, as published in Twitch's brand assets, on a 2400 x 2800 grid.
MARK_OUTLINE = [(500, 0), (0, 500), (0, 2300), (600, 2300), (600, 2800), (1100, 2300), (1500, 2300), (2400, 1400), (2400, 0)]
MARK_SCREEN = [(2200, 1300), (1800, 1700), (1400, 1700), (1050, 2050), (1050, 1700), (600, 1700), (600, 200), (2200, 200)]
MARK_BARS = [((1150, 550), (1350, 1150)), ((1700, 550), (1900, 1150))]

ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: T,Montserrat ExtraBold,112,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,4,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:10.00,T,,0,0,0,,{{\\pos({x},{y})}}TWITCH.TV/{{\\c{lilac}}}{name}
"""


def lettering(ffmpeg: str, name: str, width: int) -> np.ndarray:
    """TWITCH.TV/NAME on a transparent strip, set by ffmpeg in the caption font."""
    with tempfile.TemporaryDirectory(prefix="argus-banner-") as tmp:
        work = Path(tmp)
        (work / "fonts").mkdir()
        for font in (ROOT / "assets" / "fonts").glob("*.ttf"):
            shutil.copy2(font, work / "fonts" / font.name)
        (work / "text.ass").write_text(
            ASS.format(width=width, height=HEIGHT, x=TEXT_X, y=HEIGHT // 2 + 2, lilac=LILAC_ASS, name=name), encoding="utf-8")
        made = subprocess.run(
            [ffmpeg, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
             f"color=c=black@0.0:s={width}x{HEIGHT}:d=1,format=rgba",
             "-vf", "ass=f=text.ass:fontsdir=fonts:alpha=1", "-frames:v", "1", "text.png"],
            cwd=work, capture_output=True, text=True,
        )
        image = cv2.imread(str(work / "text.png"), cv2.IMREAD_UNCHANGED)
        if made.returncode != 0 or image is None or image.shape[2] != 4:
            raise SystemExit(f"ffmpeg could not set the lettering: {made.stderr.strip()[:300]}")
        return image


def over(base: np.ndarray, top: np.ndarray) -> np.ndarray:
    """`top` laid over `base`, both with transparency."""
    a_top = top[..., 3:4].astype(np.float32) / 255
    a_base = base[..., 3:4].astype(np.float32) / 255
    alpha = a_top + a_base * (1 - a_top)
    colour = (top[..., :3] * a_top + base[..., :3] * a_base * (1 - a_top)) / np.maximum(alpha, 1e-6)
    return np.dstack([colour, alpha * 255]).round().astype(np.uint8)


def draw(ffmpeg: str, handle: str) -> np.ndarray:
    name = handle.lstrip("@").upper()
    text = lettering(ffmpeg, name, width=TEXT_X + 140 * (len(name) + 12))
    inked = np.where(text[..., 3] > 16)[1]
    if inked.size == 0:
        raise SystemExit("the lettering came out empty: is the caption font in assets/fonts?")
    bar_right = int(inked.max()) + 56
    width = bar_right + 48  # the same margin on the right as the tile has on the left
    text = text[:, :width]

    shapes = np.zeros((HEIGHT, width, 4), dtype=np.uint8)
    solid = lambda colour: (*colour, 255)  # noqa: E731
    cv2.rectangle(shapes, (TILE[2] - 8, BAR_TOP), (bar_right, BAR_BOTTOM), solid(PURPLE), thickness=-1)
    cv2.rectangle(shapes, (TILE[2] - 8, BAR_TOP + 6), (bar_right - 6, BAR_BOTTOM - 6), solid(DARK), thickness=-1)
    cv2.rectangle(shapes, (TILE[0], TILE[1]), (TILE[2], TILE[3]), solid(PURPLE), thickness=-1)

    # The mark, drawn large and shrunk so its edges are smooth, then set in the middle of the tile.
    side = TILE[2] - TILE[0]
    big = 8
    tile = np.zeros((side * big, side * big, 4), dtype=np.uint8)
    tile[:] = solid(PURPLE)
    scale = 0.62 * side * big / 2800
    left = (side * big - 2400 * scale) / 2
    top = (side * big - 2800 * scale) / 2

    def place(points: list[tuple[int, int]]) -> np.ndarray:
        return np.array([[round(left + x * scale), round(top + y * scale)] for x, y in points], dtype=np.int32)

    cv2.fillPoly(tile, [place(MARK_OUTLINE)], solid(WHITE), lineType=cv2.LINE_AA)
    cv2.fillPoly(tile, [place(MARK_SCREEN)], solid(PURPLE), lineType=cv2.LINE_AA)
    for (x0, y0), (x1, y1) in MARK_BARS:
        cv2.fillPoly(tile, [place([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])], solid(WHITE), lineType=cv2.LINE_AA)
    shapes[TILE[1]:TILE[3], TILE[0]:TILE[2]] = cv2.resize(tile, (side, side), interpolation=cv2.INTER_AREA)

    # A soft purple glow behind everything, so the banner reads on bright footage as well as dark.
    glow = np.zeros_like(shapes)
    glow[..., :3] = PURPLE
    glow[..., 3] = (cv2.GaussianBlur(shapes[..., 3], (0, 0), 14).astype(np.float32) * 0.55).astype(np.uint8)
    return over(over(glow, shapes), text)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    handle = sys.argv[1].lstrip("@")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "assets" / "campaigns" / f"{handle.lower()}-twitch-banner.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    banner = draw(load_config().tools.ffmpeg, handle)
    cv2.imwrite(str(out), banner)
    # A second copy on a mid-grey card, to see the transparency as it will look over video.
    card = np.full((banner.shape[0], banner.shape[1], 3), 96, dtype=np.float32)
    alpha = banner[..., 3:4].astype(np.float32) / 255
    cv2.imwrite(str(out.with_name(out.stem + "-preview.png")), (banner[..., :3] * alpha + card * (1 - alpha)).astype(np.uint8))
    print(f"wrote {out} ({banner.shape[1]} x {banner.shape[0]}) and a preview beside it")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
