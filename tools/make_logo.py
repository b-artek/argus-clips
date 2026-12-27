"""Draws the Argus Clips profile picture: an eye whose pupil is a play button.

    python tools/make_logo.py            writes assets/brand/argus-logo.png (1024 x 1024)

Argus was the watchman with a hundred eyes, and the pages are made of clips, so the mark is an eye
that plays. The yellow is the one the clip captions use for the spoken word. Profile pictures are
shown in a circle, so everything sits well inside the middle of the square.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import cv2
import numpy as np

SIZE = 1024
SCALE = 4  # drawn four times too big and shrunk, which smooths every edge
BACKGROUND = (20, 14, 14)  # blue, green, red: a near-black
YELLOW = (0, 229, 255)  # the caption highlight


def almond(cx: float, cy: float, half_width: float, half_height: float, steps: int = 200) -> np.ndarray:
    """An eye shape: two circular arcs meeting in a point at each side."""
    radius = (half_width ** 2 + half_height ** 2) / (2 * half_height)
    offset = radius - half_height
    spread = math.asin(half_width / radius)
    points = []
    for i in range(steps + 1):  # upper lid, left to right
        a = -spread + 2 * spread * i / steps
        points.append((cx + radius * math.sin(a), cy + offset - radius * math.cos(a)))
    for i in range(steps + 1):  # lower lid, right to left
        a = spread - 2 * spread * i / steps
        points.append((cx + radius * math.sin(a), cy - offset + radius * math.cos(a)))
    return np.array(points)


def rounded_triangle(cx: float, cy: float, size: float, roundness: float) -> np.ndarray:
    """A play button pointing right, with its corners rounded off."""
    corners = [(cx - size * 0.42, cy - size * 0.5), (cx + size * 0.5, cy), (cx - size * 0.42, cy + size * 0.5)]
    points = []
    for i, corner in enumerate(corners):
        before, after = corners[i - 1], corners[(i + 1) % 3]
        start = _towards(corner, before, roundness)
        end = _towards(corner, after, roundness)
        for step in range(13):  # a quadratic curve round the corner
            t = step / 12
            x = (1 - t) ** 2 * start[0] + 2 * (1 - t) * t * corner[0] + t ** 2 * end[0]
            y = (1 - t) ** 2 * start[1] + 2 * (1 - t) * t * corner[1] + t ** 2 * end[1]
            points.append((x, y))
    return np.array(points)


def _towards(a: tuple[float, float], b: tuple[float, float], distance: float) -> tuple[float, float]:
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    return a[0] + (b[0] - a[0]) * distance / length, a[1] + (b[1] - a[1]) * distance / length


def draw(size: int = SIZE) -> np.ndarray:
    big = size * SCALE
    unit = big / 1024
    image = np.full((big, big, 3), BACKGROUND, dtype=np.uint8)
    centre = big / 2

    def fill(shape: np.ndarray, colour: tuple[int, int, int]) -> None:
        cv2.fillPoly(image, [np.round(shape).astype(np.int32)], colour, lineType=cv2.LINE_AA)

    fill(almond(centre, centre, 372 * unit, 214 * unit), YELLOW)
    cv2.circle(image, (round(centre), round(centre)), round(168 * unit), BACKGROUND, thickness=-1, lineType=cv2.LINE_AA)
    fill(rounded_triangle(centre + 6 * unit, centre, 176 * unit, 26 * unit), YELLOW)
    return cv2.resize(image, (size, size), interpolation=cv2.INTER_AREA)


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "assets" / "brand" / "argus-logo.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    logo = draw()
    cv2.imwrite(str(out), logo)
    # How it looks where it is actually seen: small, and cut to a circle.
    preview = np.full((240, 760, 3), 245, dtype=np.uint8)
    x = 30
    for shown in (180, 96, 48, 32):
        small = cv2.resize(logo, (shown, shown), interpolation=cv2.INTER_AREA)
        mask = np.zeros((shown, shown), dtype=np.uint8)
        cv2.circle(mask, (shown // 2, shown // 2), shown // 2, 255, thickness=-1, lineType=cv2.LINE_AA)
        y = (240 - shown) // 2
        region = preview[y:y + shown, x:x + shown]
        alpha = (mask / 255.0)[..., None]
        region[:] = (small * alpha + region * (1 - alpha)).astype(np.uint8)
        x += shown + 60
    cv2.imwrite(str(out.with_name(out.stem + "-preview.png")), preview)
    print(f"wrote {out} and a preview beside it")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
