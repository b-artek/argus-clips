"""Which layout a clip gets, and the layout for a stream that is all camera: the whole frame, nothing cut off."""

from test_pipeline import INFO

from argus.pipeline.captions import LAYOUTS, build_ass, credit_y
from argus.pipeline.facecam import Rect, estimate_box, fills_frame, steady_face
from argus.pipeline.render import BANNER_H, filtergraph

W, H = INFO.width, INFO.height


def faces(rect: Rect, moves: list[tuple[int, int]]) -> list[list[tuple[Rect, float]]]:
    """One face per still, shifted by each (dx, dy) in turn."""
    return [[(Rect(rect.x + dx, rect.y + dy, rect.w, rect.h), 0.9)] for dx, dy in moves]


LIVE = [(0, 0), (6, -2), (-5, 3), (9, 1), (2, -4), (-7, 2), (4, 5), (-3, -1), (8, 0), (-6, -3)]
STILL = [(0, 0), (1, 0), (0, 0), (0, 1), (0, 0), (1, 0), (0, 0), (0, 0), (1, 1), (0, 0)]


# Which face is the streamer's ---------------------------------------------------------------
def test_a_picture_of_a_face_is_not_the_streamer():
    # Seen once: a poster on the wall behind a streamer. It is in every still, in exactly the same
    # place, and it used to beat the streamer's own face, which turns away now and then.
    poster = faces(Rect(1460, 404, 134, 179), STILL)
    assert steady_face(poster, H) is None
    streamer = faces(Rect(140, 700, 80, 100), LIVE)
    streamer[3] = []  # the streamer looks away in one still
    both = [a + b for a, b in zip(poster, streamer)]
    face, presence = steady_face(both, H)
    assert abs(face.x - 140) <= 6 and presence == 0.9


def test_a_face_too_small_to_make_a_panel_from_is_ignored():
    tiny = faces(Rect(462, 565, 10, 13), LIVE)  # 1.2% of the frame's height
    assert steady_face(tiny, H) is None
    small_webcam = faces(Rect(130, 466, 52, 78), LIVE)  # 7%: a real one
    assert steady_face(small_webcam, H) is not None


def test_a_streamer_who_sits_very_still_is_still_found():
    # A very still streamer: the face wandered 3 pixels in a minute, on a face 98 wide.
    barely = [(0, 0), (3, 1), (-2, 0), (4, -1), (1, 2), (-3, 0), (2, 1), (0, -2), (5, 0), (-1, 1)]
    assert steady_face(faces(Rect(266, 738, 98, 140), barely), H) is not None


# Is the camera the whole picture ----------------------------------------------------------------
def test_a_tall_face_means_the_camera_is_the_whole_picture():
    example_box = Rect(826, 224, 265, 403)  # 37% of the frame's height
    assert fills_frame(example_box, estimate_box(example_box, W, H), "estimate", W, H)
    at_the_side = Rect(1453, 208, 258, 324)  # A table at a restaurant: 30%, at the right of the picture
    assert fills_frame(at_the_side, estimate_box(at_the_side, W, H), "estimate", W, H)


def test_a_big_webcam_in_a_corner_is_still_a_webcam():
    # A webcam: a face of 14 to 25% of the frame's height at the left edge, over the game.
    # The old rule (20% or more) called half of those full-screen and would have cut the game out.
    for face in (Rect(130, 600, 206, 270), Rect(163, 576, 195, 264), Rect(158, 617, 173, 212)):
        assert not fills_frame(face, estimate_box(face, W, H), "estimate", W, H)


def test_a_box_found_from_its_borders_settles_it():
    face = Rect(845, 296, 214, 241)  # 22%: not tall enough by itself
    assert fills_frame(face, Rect(44, 0, 1876, 1080), "edges", W, H)  # but its camera fills the frame
    assert not fills_frame(Rect(131, 242, 102, 130), Rect(0, 136, 404, 300), "edges", W, H)  # example corner webcam
    assert not fills_frame(Rect(300, 300, 300, 420), Rect(0, 100, 900, 700), "edges", W, H)  # big, but a box


# The wide layout --------------------------------------------------------------------------------
def test_a_camera_scene_keeps_the_whole_frame():
    graph, layout = filtergraph(INFO, None, "clip.ass", whole=True)
    assert layout == "wide"
    assert "crop=1920:1080:0:0,scale=1080:606" in graph  # every pixel across, not a 4:3 band and not a column
    assert "overlay=0:657" in graph and "boxblur" in graph
    assert "vstack" not in graph  # not two panels of the same person


def test_wide_ignores_a_facecam_crop_and_takes_a_banner():
    graph, layout = filtergraph(INFO, Rect(0, 382, 344, 204), "clip.ass", whole=True, banner_y=640)
    assert layout == "wide" and "vstack" not in graph
    assert "[captioned][banner]overlay=x=(W-w)/2:y=640-h/2" in graph


def test_no_text_covers_a_wide_picture():
    top, bottom = 657, 657 + 606
    geo = LAYOUTS["wide"]
    ass = build_ass(words=[], clip_in=0, clip_out=10, layout="wide", title="He thought this card was worth $15",
                    handle="@example_handle on Twitch")
    assert f"\\pos(540,{geo.title_y})" in ass
    assert credit_y("wide", "He thought this card was worth $15") + 20 <= top  # title and credit line end above it
    assert geo.caption_y - 43 >= bottom  # captions (86 px tall) start below it
    assert geo.caption_y + 43 <= 1440  # and stay inside what the apps leave clear
    # A campaign's banner is taller than the credit line it replaces; it may touch the top strip, no more.
    assert credit_y("wide", "A two line title that wraps") + 24 + BANNER_H // 2 <= top + 80


def test_a_camera_scene_counts_as_having_the_facecam_on_screen():
    from test_campaigns import gate  # the gate for a campaign that needs the facecam on screen

    assert gate(layout="wide").auto
    assert not gate(layout="blur").auto
