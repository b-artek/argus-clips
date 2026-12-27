"""Find the streamer's webcam box in a clip.

Steps:
1. Detect faces in a dozen stills with OpenCV's YuNet model. The streamer's face
   stays in the same place across the clip; faces in the game do not. Keep the
   face that keeps turning up in one spot.
2. A webcam overlay has straight edges that never move, while the game behind it
   changes. Look outwards from the face for the nearest edges that are present
   in every still. Those four edges are the webcam box.
3. Trim the box to the shape of the top panel of the finished clip, keeping the
   face in frame.

If no steady face is found, the clip uses the layout without a facecam panel.
If a face is found but no box around it (a cut-out camera with no border), a
box is estimated from the size of the face.

Two kinds of "face" are never the streamer and are ignored: one too small to
make a panel from, and one that does not move at all (a poster on the wall, a
picture in the overlay, a paused video). In one test a 10-pixel face on a poster
behind a streamer beat the streamer's own face in 16 of 52 clips, because it was there in
every still and the real face was not, and the top panel became a blur.

The result also says whether the camera is the whole picture (a Just Chatting or
IRL scene) or a box over a game, because those are laid out differently.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)

MODEL = Path(__file__).resolve().parent.parent.parent / "assets" / "models" / "face_detection_yunet_2023mar.onnx"
PANEL_ASPECT = 1080 / 640  # width / height of the facecam panel
FACE_SCORE = 0.6
MIN_PRESENCE = 0.6  # the face must be in this share of the stills
ANALYSIS_WIDTH = 960  # edge analysis runs on stills scaled to this width
# Measured on 170 clips. The smallest real webcam face was 6.4% of the frame's height; the
# poster faces were 1.1 to 3.3%. A face under 4% would also be blown up past recognition.
MIN_FACE_SHARE = 0.04
# How far a face's box wanders across the stills, as a share of its width. Pictures measured 0.006
# and 0.016; the stillest real streamer 0.031, and most are above 0.1.
STILL_JITTER = 0.02
# The camera is the whole picture when its box, found from its borders, covers this much of the frame...
WHOLE_FRAME_BOX = 0.6
# ...or, with no borders to go by, when the face is this tall (share of the frame's height). A big
# webcam in a corner is still a webcam (a streamer's face measured 14 to 25%); full-screen cameras
# measured 27 to 39%. When in doubt the answer leans to "whole picture", because showing the whole
# frame never cuts anything off and a wrong crop does.
WHOLE_FRAME_FACE = 0.27


@dataclass(frozen=True, slots=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    def scaled(self, factor: float) -> "Rect":
        return Rect(round(self.x * factor), round(self.y * factor), round(self.w * factor), round(self.h * factor))

    def as_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]


@dataclass(frozen=True, slots=True)
class Facecam:
    crop: Rect  # what to cut from the full-size frame for the facecam panel
    box: Rect  # the whole webcam box (or the estimate of it)
    face: Rect
    presence: float  # share of stills the face was found in
    method: str  # "edges" when the box was found from its borders, "estimate" otherwise
    whole_frame: bool = False  # the camera is the whole picture, not a box over a game


# Step 1: the steady face ----------------------------------------------------------
def detect_faces(images: list[np.ndarray]) -> list[list[tuple[Rect, float]]]:
    """Faces per image as (box, score), in the image's own pixels."""
    if not images:
        return []
    h, w = images[0].shape[:2]
    detector = cv2.FaceDetectorYN.create(str(MODEL), "", (w, h), FACE_SCORE, 0.3, 50)
    results: list[list[tuple[Rect, float]]] = []
    for image in images:
        if image.shape[:2] != (h, w):
            detector.setInputSize((image.shape[1], image.shape[0]))
            h, w = image.shape[:2]
        _, faces = detector.detect(image)
        found = []
        if faces is not None:
            for f in faces:
                x, y, fw, fh = (float(v) for v in f[:4])
                if fw > 8 and fh > 8:
                    found.append((Rect(round(x), round(y), round(fw), round(fh)), float(f[-1])))
        results.append(found)
    return results


def steady_face(per_image: list[list[tuple[Rect, float]]], frame_h: int = 0) -> tuple[Rect, float] | None:
    """The face that appears in the same place in most stills, as (median box, presence).

    A face that never moves at all is a picture, and one under `MIN_FACE_SHARE` of the frame's
    height (`frame_h`, when given) is too small to be the streamer's camera. Neither counts.
    """
    total = len(per_image)
    if total == 0:
        return None
    clusters: list[list[tuple[int, Rect, float]]] = []
    for index, faces in enumerate(per_image):
        for rect, score in faces:
            for cluster in clusters:
                anchor = cluster[0][1]
                reach = 0.9 * max(anchor.w, anchor.h, rect.w, rect.h)
                if abs(rect.cx - anchor.cx) <= reach and abs(rect.cy - anchor.cy) <= reach:
                    if all(i != index for i, _, _ in cluster):  # one face per still per cluster
                        cluster.append((index, rect, score))
                    break
            else:
                clusters.append([(index, rect, score)])
    best: tuple[float, float, Rect] | None = None
    for cluster in clusters:
        presence = len(cluster) / total
        if presence < MIN_PRESENCE:
            continue
        rects = [r for _, r, _ in cluster]
        median = Rect(*(round(float(np.median([getattr(r, k) for r in rects]))) for k in ("x", "y", "w", "h")))
        if median.h < MIN_FACE_SHARE * frame_h:
            continue
        wander = float(np.hypot(np.std([r.cx for r in rects]), np.std([r.cy for r in rects])))
        if wander < STILL_JITTER * median.w:
            continue
        size = median.w * median.h
        if best is None or (presence, size) > (best[0], best[1]):
            best = (presence, size, median)
    return (best[2], best[0]) if best else None


# Step 2: the box around it ---------------------------------------------------------
EDGE_STRENGTH = 40.0  # Sobel response of a step of about 10 grey levels
SIDE_COVERAGE = 0.92  # share of a side that must be a steady edge (real borders measure 0.99)
LINE_COVERAGE = 0.9  # share of a face-length stretch that must be steady edge for a line to be considered
MAX_LINE_WIDTH = 12  # pixels; anything thicker is steady texture, not a border
MAX_CANDIDATES = 14  # lines considered per side


def persistent_edges(grays: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """Where there is an edge in most stills: (vertical edges, horizontal edges) as 0/1 maps.

    The median across stills keeps a border that never moves and drops game edges
    that are only in some of them. Each map is thickened by a pixel either side so
    a border that wobbles by a pixel still counts.
    """
    vertical = np.median(np.stack([np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)) for g in grays]), axis=0)
    horizontal = np.median(np.stack([np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)) for g in grays]), axis=0)
    v = cv2.dilate((vertical >= EDGE_STRENGTH).astype(np.uint8), np.ones((1, 3), np.uint8))
    h = cv2.dilate((horizontal >= EDGE_STRENGTH).astype(np.uint8), np.ones((3, 1), np.uint8))
    return v, h


def _line_candidates(coverage: np.ndarray, lo: int, hi: int, last: int) -> list[int]:
    """Positions in [lo, hi] where a long steady edge runs, strongest first, plus the screen edge if in range.

    `coverage[p]` is the best share of a face-sized stretch along line p that is edge.
    """
    lo, hi = max(lo, 0), min(hi, last)
    strong = coverage[lo:hi + 1] >= LINE_COVERAGE
    picked: list[int] = []
    run_start: int | None = None
    for offset in range(len(strong) + 1):
        inside = offset < len(strong) and bool(strong[offset])
        if inside and run_start is None:
            run_start = offset
        elif not inside and run_start is not None:
            width = offset - run_start
            if width <= MAX_LINE_WIDTH:  # wider than a border: it is steady texture, like a still picture
                picked.append(lo + run_start + (width - 1) // 2)  # the middle of the line's thickness
            run_start = None
    if len(picked) > MAX_CANDIDATES:
        centre = (lo + hi) / 2
        picked = sorted(picked, key=lambda p: abs(p - centre))[:MAX_CANDIDATES]
    for edge in (0, last):
        if lo <= edge <= hi and edge not in picked:
            picked.append(edge)
    return picked


def find_box(grays: list[np.ndarray], face: Rect) -> Rect | None:
    """The webcam box around `face`, from borders that stay put across the stills. Same pixels as the stills.

    Every combination of nearby steady lines is tried as a box. A box counts when
    all four sides are steady edges for nearly their whole length (the screen
    edge counts as one).
    """
    height, width = grays[0].shape[:2]
    v_map, h_map = persistent_edges(grays)
    v_sum = np.vstack([np.zeros((1, width), np.int32), np.cumsum(v_map, axis=0, dtype=np.int32)])  # down each column
    h_sum = np.hstack([np.zeros((height, 1), np.int32), np.cumsum(h_map, axis=1, dtype=np.int32)])  # along each row

    reach_x, reach_y = 9 * face.w, 7 * face.h
    x_lo, x_hi = max(0, face.x - reach_x), min(width - 1, face.x + face.w + reach_x)
    y_lo, y_hi = max(0, face.y - reach_y), min(height - 1, face.y + face.h + reach_y)

    # A border must run for at least a face-length. Best such stretch per column / row within reach:
    span_v = max(8, round(1.2 * face.h))
    span_h = max(8, round(1.5 * face.w))
    col_cover = np.zeros(width, np.float32)
    if y_hi + 1 - y_lo > span_v:
        windows = v_sum[y_lo + span_v:y_hi + 2, :] - v_sum[y_lo:y_hi + 2 - span_v, :]
        col_cover = windows.max(axis=0) / span_v
    row_cover = np.zeros(height, np.float32)
    if x_hi + 1 - x_lo > span_h:
        windows = h_sum[:, x_lo + span_h:x_hi + 2] - h_sum[:, x_lo:x_hi + 2 - span_h]
        row_cover = windows.max(axis=1) / span_h

    lefts = _line_candidates(col_cover, x_lo, face.x - round(0.2 * face.w), width - 1)
    rights = _line_candidates(col_cover, face.x + face.w + round(0.2 * face.w), x_hi, width - 1)
    tops = _line_candidates(row_cover, y_lo, face.y - round(0.1 * face.h), height - 1)
    bottoms = _line_candidates(row_cover, face.y + face.h + round(0.2 * face.h), y_hi, height - 1)

    # Sides are measured over their middle 90%, so rounded corners do not count against a box.
    def column_share(x: int, top: int, bottom: int) -> float:
        if x in (0, width - 1):
            return 1.0
        trim = round(0.05 * (bottom - top + 1))
        top, bottom = top + trim, bottom - trim
        return float(v_sum[bottom + 1, x] - v_sum[top, x]) / (bottom - top + 1)

    def row_share(y: int, left: int, right: int) -> float:
        if y in (0, height - 1):
            return 1.0
        trim = round(0.05 * (right - left + 1))
        left, right = left + trim, right - trim
        return float(h_sum[y, right + 1] - h_sum[y, left]) / (right - left + 1)

    boxes: list[tuple[float, int, Rect]] = []
    for left in lefts:
        for right in rights:
            w = right - left + 1
            if not 1.8 * face.w <= w <= reach_x:
                continue
            for top in tops:
                for bottom in bottoms:
                    h = bottom - top + 1
                    if not 1.3 * face.h <= h <= reach_y or not 0.8 <= w / h <= 2.6:
                        continue
                    if left == 0 and right == width - 1 and top == 0 and bottom == height - 1:
                        continue  # that is the whole screen, not a webcam
                    share = min(column_share(left, top, bottom), column_share(right, top, bottom),
                                row_share(top, left, right), row_share(bottom, left, right))
                    if share >= SIDE_COVERAGE:
                        boxes.append((share, w * h, Rect(left, top, w, h)))
    if not boxes:
        return None
    # Among the boxes whose sides are as solid as the best one's, take the largest. A box stretched
    # to a nearby HUD line has a weaker side and loses; a frame around the webcam picture ties and wins.
    best_share = max(share for share, _, _ in boxes)
    return max((b for b in boxes if b[0] >= best_share - 0.03), key=lambda b: b[1])[2]


def estimate_box(face: Rect, width: int, height: int) -> Rect:
    """With no border to find, assume a 16:9 camera about five faces wide with the face in its upper middle."""
    w = min(width, round(face.w * 5.0))
    h = min(height, round(w * 9 / 16))
    x = round(min(max(face.cx - w / 2, 0), width - w))
    y = round(min(max(face.cy - h * 0.42, 0), height - h))
    return Rect(x, y, w, h)


# Step 3: fit the panel ---------------------------------------------------------------
def fit_panel(box: Rect, face: Rect, aspect: float = PANEL_ASPECT) -> Rect:
    """The largest part of `box` with the panel's shape, placed to keep the face in view."""
    if box.w / box.h > aspect:  # box is wider than the panel: trim the sides
        w, h = round(box.h * aspect), box.h
        x = round(min(max(face.cx - w / 2, box.x), box.x + box.w - w))
        y = box.y
    else:  # box is taller: trim top and bottom, face a little above centre
        w, h = box.w, round(box.w / aspect)
        x = box.x
        y = round(min(max(face.cy - h * 0.45, box.y), box.y + box.h - h))
    return Rect(x, y, w - w % 2, h - h % 2)  # even sizes keep the encoder happy


def fills_frame(face: Rect, box: Rect, method: str, width: int, height: int) -> bool:
    """Whether the camera is the whole picture (a Just Chatting or IRL scene) and not a box over a game.

    A box found from its borders settles it by its size. With no borders, a face that tall means a
    full-screen camera.
    """
    if method == "edges":
        return box.w * box.h >= WHOLE_FRAME_BOX * width * height
    return face.h >= WHOLE_FRAME_FACE * height


def find_facecam(image_paths: list[Path]) -> Facecam | None:
    """The facecam for a clip, from full-size stills. None when there is no steady face."""
    images = [img for img in (cv2.imread(str(p)) for p in image_paths) if img is not None]
    if len(images) < 3:
        return None
    full_h, full_w = images[0].shape[:2]
    images = [img for img in images if img.shape[:2] == (full_h, full_w)]
    found = steady_face(detect_faces(images), full_h)
    if found is None:
        return None
    face, presence = found

    scale = ANALYSIS_WIDTH / full_w
    grays = [cv2.cvtColor(cv2.resize(img, (ANALYSIS_WIDTH, round(full_h * scale)), interpolation=cv2.INTER_AREA),
                          cv2.COLOR_BGR2GRAY) for img in images]
    small_box = find_box(grays, face.scaled(scale))
    if small_box is not None:
        box, method = small_box.scaled(1 / scale), "edges"
        box = Rect(max(0, box.x), max(0, box.y), min(box.w, full_w - max(0, box.x)), min(box.h, full_h - max(0, box.y)))
    else:
        box, method = estimate_box(face, full_w, full_h), "estimate"
    return Facecam(crop=fit_panel(box, face), box=box, face=face, presence=round(presence, 2), method=method,
                   whole_frame=fills_frame(face, box, method, full_w, full_h))
