import dataclasses
import json
import random
from types import SimpleNamespace

import numpy as np
import pytest

from argus.config import ReviewCfg
from argus.db import Database
from argus.pipeline.captions import (LAYOUTS, Word, ass_time, build_ass, caption_events, clean, group_words, soften,
                                     wrap)
from argus.pipeline.facecam import Rect, estimate_box, find_box, fit_panel, steady_face
from argus.pipeline.media import Frame, MediaInfo, spread
from argus.pipeline.render import filtergraph, gain_for
from argus.pipeline.review import (FLAGS, Budget, Review, ReviewError, Reviewer, cost_usd, fit_window,
                                   snap_to_words, tidy_review, unreviewed)
from argus.pipeline.stt import Transcript, words_from_response

CFG = ReviewCfg()


# Captions -------------------------------------------------------------------------------
def words(*items) -> list[Word]:
    return [Word(s, e, t) for s, e, t in items]


def test_ass_time_and_cleaning():
    assert ass_time(0) == "0:00:00.00"
    assert ass_time(75.256) == "0:01:15.26"
    assert ass_time(-3) == "0:00:00.00"
    assert clean("what {\\b1}is\nthis") == "what (/b1)is this"


def test_wrap_title():
    assert wrap("He drove straight off the bridge", 22, 3) == ["He drove straight off", "the bridge"]
    long = wrap("one two three four five six seven eight nine ten eleven twelve", 10, 2)
    assert len(long) == 2 and long[-1].endswith("...")


def test_words_are_grouped_by_count_pause_and_sentence():
    ws = words((0.0, 0.2, "no"), (0.25, 0.4, "way"), (0.45, 0.6, "he"), (0.65, 0.9, "did"),  # 4th starts a group
               (2.0, 2.2, "what"),  # long pause starts a group
               (2.25, 2.5, "stop."), (2.55, 2.7, "ok"))  # sentence end starts a group
    assert [[w.text for w in g] for g in group_words(ws)] == [["no", "way", "he"], ["did"], ["what", "stop."], ["ok"]]


def test_caption_events_highlight_one_word_at_a_time_and_shift_to_the_cut():
    ws = words((10.0, 10.3, "no"), (10.35, 10.6, "way"), (10.65, 10.9, "bro"), (30.0, 30.5, "late"))
    events = caption_events(ws, clip_in=9.0, clip_out=20.0, y=1290)
    assert len(events) == 3  # the word at 30 s is outside the cut
    assert events[0].startswith("Dialogue: 2,0:00:01.00,0:00:01.35,Cap")  # 10.0 s in the raw clip is 1.0 s in
    assert "\\fscy108}NO{\\r} WAY BRO" in events[0]
    assert "NO {\\c" in events[1] and "}WAY{\\r} BRO" in events[1]
    # the last word of a group is not left on screen for as long as speech-to-text claims
    stretched = caption_events(words((1.0, 9.0, "end")), clip_in=0.0, clip_out=20.0, y=1290)
    assert stretched[0].split(",")[2] == "0:00:02.02"


def test_strong_swearing_is_starred_out_in_captions_only():
    assert soften("Fuck it.") == "F*** it."
    assert soften("that's fucking bullshit") == "that's f***ing bulls***"
    assert soften("shiitake mushrooms on the cockpit") == "shiitake mushrooms on the cockpit"  # ordinary words untouched
    assert soften("what a class act, I assume") == "what a class act, I assume"
    events = caption_events(words((1.0, 1.3, "Fuck"), (1.35, 1.6, "it.")), clip_in=0.0, clip_out=10.0, y=1290)
    assert "F***" in events[0] and "FUCK" not in events[0]


def test_build_ass_has_title_handle_disclosure_and_captions():
    ass = build_ass(words=words((1.0, 1.4, "hello")), clip_in=0.0, clip_out=12.5, layout="stack",
                    title="He drove straight off the bridge", handle="@someone on Twitch", disclosure="Ad")
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    assert "Montserrat ExtraBold" in ass
    assert f"\\pos(540,{LAYOUTS['stack'].title_y})}}He drove straight off\\Nthe bridge" in ass
    assert "@someone on Twitch" in ass and ",Disc," in ass
    assert ",0:00:12.50,Title," in ass  # the title stays for the whole clip
    bare = build_ass(words=[], clip_in=0.0, clip_out=5.0, layout="blur")
    assert "Dialogue" not in bare  # nothing to show is fine


# Render ---------------------------------------------------------------------------------
INFO = MediaInfo(duration=40.0, width=1920, height=1080, fps=60.0, has_audio=True)


def test_stack_filtergraph():
    graph, layout = filtergraph(INFO, Rect(0, 382, 344, 204), "clips/a/b/clip.ass")
    assert layout == "stack"
    assert "crop=910:1080:504:0,scale=1080:1280" in graph  # centre of the gameplay, in the panel's shape
    assert "crop=344:204:0:382,scale=1080:640" in graph
    assert "vstack=inputs=2,ass=f=clips/a/b/clip.ass:fontsdir=fonts" in graph
    assert "volume=0.0dB,alimiter" in graph
    louder, _ = filtergraph(INFO, None, "clip.ass", gain_db=gain_for(-17.7))
    assert "volume=3.7dB" in louder


def test_a_nudity_clip_has_its_game_half_blurred_out_and_the_camera_left_sharp():
    # A nudity clip the owner posted and took down: the game half has to be blurred.
    from argus.pipeline.review import hides_game

    plain, _ = filtergraph(INFO, Rect(0, 382, 344, 204), "clip.ass")
    hidden, layout = filtergraph(INFO, Rect(0, 382, 344, 204), "clip.ass", hide_game=True)
    assert layout == "stack"
    game = ("scale=1080:1280:flags=lanczos,scale=6:7:flags=area,scale=1080:1280:flags=bicubic,"
            "eq=saturation=0.3:brightness=-0.08,setsar=1[game]")
    assert game in hidden and "scale=6:7" not in plain  # the game: shrunk to 6 by 7 patches, most colour taken out
    assert "crop=344:204:0:382,scale=1080:640:flags=lanczos,setsar=1[face]" in hidden  # the camera: untouched
    no_camera, _ = filtergraph(INFO, None, "clip.ass", hide_game=True)
    assert "scale=6:7" not in no_camera  # with no camera panel there is nothing to keep, so nothing is changed

    assert hides_game(("nudity",), "stack") and hides_game(["music", "nudity"], "stack")
    assert not hides_game(("nudity",), "blur") and not hides_game(("nudity",), "wide") and not hides_game(("nudity",), None)
    assert not hides_game(("music",), "stack")


def test_a_patch_blurs_one_box_for_set_stretches_of_the_clip():
    # The blur applies only while the character is nude, and covers only that part.
    from argus.pipeline.render import FPS, Patch

    patch = Patch(620, 600, 640, 480, 2.5, 999.0, more=((1001.0, 1002.0),))
    graph, layout = filtergraph(INFO, Rect(0, 382, 344, 204), "clip.ass", patch=patch)
    assert layout == "stack"
    assert graph.startswith(
        f"[0:v]fps={FPS},split=2[patch_under][patch_cut];"
        "[patch_cut]crop=640:480:620:600,scale=5:4:flags=area,scale=640:480:flags=bicubic[patch_over];")
    assert "overlay=620:600:enable='between(t,2.500,999.000)+between(t,1001.000,1002.000)',split=2[g][f];" in graph
    plain, _ = filtergraph(INFO, Rect(0, 382, 344, 204), "clip.ass")
    assert plain.startswith(f"[0:v]fps={FPS},split=2[g][f];") and "patch" not in plain
    no_camera, _ = filtergraph(INFO, None, "clip.ass", patch=patch)
    assert "[patch_under][patch_over]overlay=620:600" in no_camera and ",split=2[b][c];" in no_camera  # any layout


def test_picture_and_sound_are_cut_at_the_same_instant():
    # Until a fix, every clip's picture began at the next keyframe, up to 2.9 s after its sound.
    from argus.pipeline.render import FPS, Patch

    for facecam in (Rect(0, 382, 344, 204), None):
        graph, _ = filtergraph(INFO, facecam, "clip.ass", lead=10.0, duration=31.5)
        assert graph.startswith(f"[0:v]fps={FPS},trim=start=10.000:duration=31.500,setpts=PTS-STARTPTS,split=2[")
        assert "[0:a]atrim=start=10.000:duration=31.500,asetpts=PTS-STARTPTS,volume=" in graph
    # A timed blur counts from the clip's first frame, so it is placed after the cut.
    patched, _ = filtergraph(INFO, None, "clip.ass", lead=4.2, duration=20.0, patch=Patch(0, 0, 240, 240, 1.0, 2.0))
    assert patched.startswith(f"[0:v]fps={FPS},trim=start=4.200:duration=20.000,setpts=PTS-STARTPTS,split=2[patch_under]")


def test_the_render_reads_from_before_the_clip_and_keeps_only_the_clip(tmp_path, monkeypatch):
    from argus.pipeline import render as render_module

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        (tmp_path / "out.mp4").write_bytes(b"x")

    monkeypatch.setattr(render_module, "run", fake_run)
    monkeypatch.setattr(render_module, "measure_loudness", lambda *a, **k: None)
    for name in ("raw.ts", "clip.ass"):
        (tmp_path / name).write_bytes(b"")

    def cut(clip_in, clip_out):
        render_module.render(ffmpeg="ffmpeg", data_root=tmp_path, raw=tmp_path / "raw.ts", ass=tmp_path / "clip.ass",
                             out=tmp_path / "out.mp4", info=INFO, clip_in=clip_in, clip_out=clip_out, facecam=None,
                             encoder="libx264")
        cmd = seen["cmd"]
        return cmd[cmd.index("-ss") + 1], cmd[cmd.index("-t") + 1], cmd[cmd.index("-filter_complex") + 1]

    seek, read_for, graph = cut(23.4, 54.9)
    assert (seek, read_for) == ("13.400", "42.500")  # ten seconds early, and a second to spare at the end
    assert "trim=start=10.000:duration=31.500" in graph and "atrim=start=10.000:duration=31.500" in graph
    seek, read_for, graph = cut(3.25, 20.0)  # a clip that starts near the top of the footage
    assert (seek, read_for) == ("0.000", "21.000")
    assert "trim=start=3.250:duration=16.750" in graph


def test_gain_brings_a_clip_to_the_target_loudness_within_limits():
    assert gain_for(-17.7) == 3.7
    assert gain_for(-9.0) == -5.0
    assert gain_for(-50.0) == 18.0  # a near-silent clip is not boosted without limit
    assert gain_for(2.0) == -12.0
    assert gain_for(None) == 0.0  # could not be measured: leave it alone


def test_blur_filtergraph_when_there_is_no_facecam():
    graph, layout = filtergraph(INFO, None, "clips/a/b/clip.ass")
    assert layout == "blur"
    assert "crop=1440:1080:240:0,scale=1080:810" in graph  # a 4:3 band from the centre
    assert "overlay=0:555" in graph and "boxblur" in graph


def test_spread_picks_evenly():
    frames = [Frame(path=None, t=float(i)) for i in range(21)]
    assert [f.t for f in spread(frames, 5)] == [0.0, 5.0, 10.0, 15.0, 20.0]
    assert spread(frames[:3], 5) == frames[:3]


# Facecam --------------------------------------------------------------------------------
def test_steady_face_ignores_faces_that_come_and_go():
    streamer = Rect(100, 200, 40, 50)
    per_image = []
    for i in range(10):
        faces = [(Rect(100 + 2 * (i % 3), 200 - 2 * (i % 2), 40, 50), 0.9)] if i != 4 else []  # missed in one still
        if i in (2, 7):
            faces.append((Rect(900 + 50 * i, 400, 60, 60), 0.95))  # a face in the game, somewhere new each time
        per_image.append(faces)
    face, presence = steady_face(per_image)
    assert abs(face.x - streamer.x) <= 2 and abs(face.y - streamer.y) <= 2
    assert presence == 0.9
    assert steady_face([[(Rect(50 * i, 50 * i, 30, 30), 0.9)] for i in range(10)]) is None  # nothing stays put
    assert steady_face([]) is None


def noise(rng: random.Random, rows: int, cols: int) -> np.ndarray:
    """Random grey levels. Python's own generator, not numpy.random: Windows Smart App Control
    can block one of numpy.random's files, and nothing else in Argus needs it."""
    return np.frombuffer(rng.randbytes(rows * cols), np.uint8).reshape(rows, cols)


def synthetic_stills(box: Rect, count: int = 10, size=(540, 960), steady_rows: bool = False) -> list[np.ndarray]:
    """A game that changes every still, with a webcam box whose picture hardly changes.

    With steady_rows the game's horizontal edges stay at the same height in every
    still, like a HUD bar running across the screen.
    """
    rng = random.Random(7)
    room = np.full((box.h, box.w), 70, np.uint8)
    room[10:40, 20:70] = 200  # a poster on the wall: a steady rectangle inside the webcam picture
    stills = []
    for _ in range(count):
        blocks = 120 + noise(rng, size[0] // 20, size[1] // 20) % 135
        game = np.kron(blocks, np.ones((20, 20), np.uint8))
        shift = (0 if steady_rows else rng.randrange(20), rng.randrange(20))
        still = np.roll(game, shift, axis=(0, 1))  # game edges land somewhere new each still
        still[box.y:box.y + box.h, box.x:box.x + box.w] = room
        stills.append(still)
    return stills


@pytest.mark.parametrize("steady_rows", [False, True])
def test_find_box_finds_the_webcam_not_the_poster_inside_it(steady_rows):
    box = Rect(0, 176, 172, 122)  # against the left edge of the screen, like a real overlay
    face = Rect(90, 216, 26, 38)
    found = find_box(synthetic_stills(box, steady_rows=steady_rows), face)
    assert found is not None
    for got, want in zip(found.as_list(), box.as_list()):
        assert abs(got - want) <= 3


def test_find_box_in_the_middle_of_the_screen():
    box = Rect(600, 300, 200, 130)
    found = find_box(synthetic_stills(box), Rect(680, 340, 30, 40))
    assert found is not None
    for got, want in zip(found.as_list(), box.as_list()):
        assert abs(got - want) <= 3


def test_find_box_gives_up_when_there_is_no_border():
    rng = random.Random(3)
    stills = [noise(rng, 540, 960) for _ in range(10)]
    assert find_box(stills, Rect(400, 250, 30, 40)) is None


def test_fit_panel_keeps_the_face_and_the_panel_shape():
    crop = fit_panel(Rect(0, 352, 344, 244), Rect(182, 436, 53, 76))
    assert crop.w == 344 and abs(crop.w / crop.h - 1080 / 640) < 0.02
    assert crop.y >= 352 and crop.y + crop.h <= 352 + 244
    assert crop.y <= 436 and crop.y + crop.h >= 436 + 76  # the whole face is inside
    wide = fit_panel(Rect(100, 100, 800, 200), Rect(700, 150, 60, 80))
    assert wide.h == 200 and wide.x <= 700 and wide.x + wide.w >= 760
    box = estimate_box(Rect(20, 30, 50, 60), 1920, 1080)
    assert box.x >= 0 and box.y >= 0 and box.w == 250


# Transcript -----------------------------------------------------------------------------
def test_words_from_response_skips_bad_entries():
    data = {"words": [{"word": " hello ", "start": 1.0, "end": 1.4}, {"word": "", "start": 2, "end": 3},
                      {"word": "x", "start": "bad", "end": 1}, {"start": 1, "end": 2},
                      {"word": "there", "start": 0.5, "end": 0.5}]}
    assert words_from_response(data) == (Word(0.5, 0.55, "there"), Word(1.0, 1.4, "hello"))
    assert words_from_response({}) == ()


def test_words_stretched_across_silence_are_pulled_in():
    # Seen on a real clip: nothing said for 22 seconds, then "Oh, that's good."
    data = {"words": [{"word": "Oh,", "start": 0.0, "end": 22.88}, {"word": "that's", "start": 22.88, "end": 25.58},
                      {"word": "good.", "start": 25.58, "end": 29.9}, {"word": "Oh", "start": 30.02, "end": 30.3}]}
    oh, thats, good, oh2 = words_from_response(data)
    assert oh.end == 22.88 and 22.2 < oh.start < 22.6  # kept its end: it runs straight into the next word
    assert thats.end == 25.58 and thats.end - thats.start < 0.8
    assert good.start == 25.58 and good.end < 26.4  # followed by a pause: kept its start
    assert (oh2.start, oh2.end) == (30.02, 30.3)  # already plausible: untouched
    events = caption_events([oh, thats, good, oh2], clip_in=0.0, clip_out=45.0, y=1290)
    assert events[0].split(",")[1] != "0:00:00.00"  # the caption no longer sits on screen from the first frame


def test_transcript_lines_break_on_pauses():
    t = Transcript(words=tuple(words((0.0, 0.3, "no"), (0.4, 0.7, "way"), (3.0, 3.5, "what"))), text="", language="en")
    assert t.lines() == ["[0.0-0.7] no way", "[3.0-3.5] what"]


# Review ---------------------------------------------------------------------------------
def answer(**changes) -> dict:
    base = {
        "what_happened": "He drives off a bridge and chat loses it.", "score": 8, "worth_posting": True,
        "confidence": 0.86, "start_s": 12.0, "end_s": 40.0, "hook_title": "He drove straight off the bridge",
        "caption": "the timing 😭", "hashtags": ["#ExampleTag", "exampletag", "Funny Moments", "a", "b", "c", "d"],
        "flags": {name: False for name in FLAGS}, "flag_notes": "",
    }
    return {**base, **changes}


def test_tidy_review_enforces_the_limits():
    r = tidy_review(answer(), duration=60.0, words=[], cfg=CFG, model="claude-opus-5-5", cost=0.05)
    assert r.worth_posting and r.score == 8 and r.confidence == 0.86
    assert (r.start_s, r.end_s) == (12.0, 40.0)
    assert r.hashtags == ("exampletag", "funnymoments", "a", "b", "c")  # cleaned, de-duplicated, five at most
    assert r.flags == ()

    r = tidy_review(answer(score=6), duration=60.0, words=[], cfg=CFG)
    assert not r.worth_posting  # the model said yes but the score is under the bar

    r = tidy_review(answer(score=99, confidence=7, start_s=-5, end_s=500,
                           hook_title='"He said 😭 WHAT" and then drove off the bridge into the sea below wow',
                           flags={**{n: False for n in FLAGS}, "music": True, "gambling": True}),
                    duration=60.0, words=[], cfg=CFG)
    assert r.score == 10 and r.confidence == 1.0
    assert (r.start_s, r.end_s) == (0.0, 60.0)
    assert len(r.hook_title) <= 60 and "😭" not in r.hook_title and '"' not in r.hook_title
    assert r.flags == ("gambling", "music")

    with pytest.raises(ReviewError):
        tidy_review({"score": "high"}, duration=60.0, words=[], cfg=CFG)


def test_a_title_that_has_to_be_cut_still_reads_as_a_phrase():
    def title(text: str) -> str:
        return tidy_review(answer(hook_title=text), duration=60.0, words=[], cfg=CFG).hook_title

    # Seen on a real clip: the cut left "...an Alliance hunter and gets" burned onto the video.
    assert title("Dodger starts a 1v1 with an Alliance hunter and gets destroyed by his pet") == (
        "Dodger starts a 1v1 with an Alliance hunter")
    assert title("He drove off the bridge") == "He drove off the bridge"  # short titles are untouched
    assert title("He walks into the base and the guards kill him") == "He walks into the base and the guards kill him"
    sixty = "x" * 29 + " " + "y" * 30  # exactly at the limit: nothing is lost
    assert title(sixty) == sixty and title(sixty + " and more") == sixty
    assert len(title("z" * 80)) == 60


def test_a_stored_review_comes_back_as_it_went_in():
    r = tidy_review(answer(flags={**{n: False for n in FLAGS}, "music": True}), duration=60.0, words=[], cfg=CFG,
                    model="claude-opus-5-5", cost=0.03)
    stored = json.loads(json.dumps(r.to_dict()))  # tuples become lists on the way through the database
    assert Review.from_dict(stored) == r
    assert Review.from_dict({**stored, "added_in_a_later_version": 1}) == r


def test_cut_window_is_kept_inside_the_footage_and_the_length_limits():
    assert fit_window(5, 30, 60, CFG) == (5, 30)
    assert fit_window(0, 100, 100, CFG) == (25, 100)  # too long: the ending is kept
    assert fit_window(50, 55, 60, CFG) == (43, 55)  # too short: grows backwards
    assert fit_window(2, 6, 60, CFG) == (0, 12)  # ...and forwards when it hits the start
    assert fit_window(40, 10, 60, CFG) == (15, 60)  # nonsense: fall back to the end of the footage


def test_cuts_do_not_land_inside_a_word():
    ws = words((9.8, 10.4, "bridge"), (30.0, 30.6, "wow"))
    assert snap_to_words(10.0, 30.2, ws) == (9.65, 30.8)
    assert snap_to_words(5.0, 20.0, ws) == (5.0, 20.0)


def test_unreviewed_clip_takes_the_end_of_the_footage_and_never_claims_to_be_worth_posting():
    r = unreviewed(80.0, CFG, "no key")
    assert (r.start_s, r.end_s) == (35.0, 80.0) and not r.worth_posting and r.hook_title == ""


def test_cost_and_budget(tmp_path):
    usage = SimpleNamespace(input_tokens=10_000, output_tokens=1_000, cache_read_input_tokens=2_000,
                            cache_creation_input_tokens=None)
    assert cost_usd("claude-opus-5-5", usage) == pytest.approx(0.04 + 0.02 + 0.0004)
    assert cost_usd("claude-haiku-5-5", usage) == pytest.approx(0.001 + 0.0005 + 0.00002)
    db = Database(tmp_path / "a.sqlite3")
    budget = Budget(db, ReviewCfg(daily_cap_gbp=1.0, usd_per_gbp=1.25))
    assert budget.cap_usd == 1.25 and budget.allows()
    budget.add(1.0)
    assert budget.allows()
    assert budget.add(0.3) == pytest.approx(1.3)
    assert not budget.allows()
    db.close()


class FakeMessages:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def reply(data: dict | None, *, stop_reason="end_turn", model="claude-opus-5-5"):
    content = [SimpleNamespace(type="thinking", thinking="")]
    if data is not None:
        content.append(SimpleNamespace(type="text", text=json.dumps(data)))
    usage = SimpleNamespace(input_tokens=1000, output_tokens=100, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return SimpleNamespace(content=content, stop_reason=stop_reason, usage=usage, model=model)


def fake_reviewer(tmp_path, plain=(), beta=()):
    plain_messages, beta_messages = FakeMessages(plain), FakeMessages(beta)
    client = SimpleNamespace(messages=plain_messages, beta=SimpleNamespace(messages=beta_messages))
    db = Database(tmp_path / "r.sqlite3")
    return Reviewer(CFG, Budget(db, CFG), client=client), plain_messages, beta_messages, db


def test_screen_and_review_calls(tmp_path):
    reviewer, plain, beta, db = fake_reviewer(
        tmp_path, plain=[reply({"keep": False, "reason": "sub train"}, model="claude-haiku-5-5")], beta=[reply(answer())])
    screen = reviewer.screen(channel="someone", transcript_lines=[], chat_sample=["W", "W"], facts="facts")
    assert not screen.keep and screen.reason == "sub train"
    call = plain.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "(no speech was recognised)" in call["messages"][0]["content"]

    from argus.pipeline.review import Still
    review = reviewer.review(channel="someone", stills=[Still(2.0, b"\xff\xd8jpeg")], transcript_lines=["[1.0-2.0] hi"],
                             words=(), chat_sample=["LMAO"], facts="facts", duration=60.0, brief="Tag the streamer.")
    assert isinstance(review, Review) and review.worth_posting and review.model == "claude-opus-5-5"
    call = beta.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["fallbacks"] == "default"
    assert call["output_config"]["effort"] == "low"
    blocks = call["messages"][0]["content"]
    assert [b["type"] for b in blocks] == ["text", "image", "text"]
    assert blocks[0]["text"] == "Still at 2.0 s:" and blocks[1]["source"]["media_type"] == "image/jpeg"
    assert "Campaign rules" in blocks[2]["text"] and "<chat>\nLMAO\n</chat>" in blocks[2]["text"]
    assert "temperature" not in call  # not accepted by current models
    assert db.spend_on(Budget.today()) > 0  # both calls were charged to the day
    assert "note from the channel's owner" not in plain.calls[0]["system"]  # no note set, no note sent
    assert "note from the channel's owner" not in call["system"][0]["text"]
    db.close()


def test_the_owners_note_for_the_day_reaches_both_prompts(tmp_path):
    # A launch day: the owner wanted streamers' first moments in the game clipped. The first
    # check throws out "the stream is starting" and the review calls a moment "ordinary for its game".
    reviewer, plain, beta, db = fake_reviewer(
        tmp_path, plain=[reply({"keep": True, "reason": "first minutes in the game"}, model="claude-haiku-5-5")],
        beta=[reply(answer())])
    reviewer.cfg = dataclasses.replace(CFG, launch_note="  First moments in the new game count. {braces} are left alone.\n")
    reviewer.screen(channel="someone", transcript_lines=[], chat_sample=["W"], facts="facts")
    reviewer.review(channel="someone", stills=[], transcript_lines=[], words=(), chat_sample=[], facts="", duration=60.0)
    for system in (plain.calls[0]["system"], beta.calls[0]["system"][0]["text"]):
        assert system.endswith("follow the note:\nFirst moments in the new game count. {braces} are left alone.")
    assert "{clip_min" not in beta.calls[0]["system"][0]["text"]  # the lengths were still filled in
    db.close()


def test_a_cutscene_is_one_flag_or_the_other():
    assert "cutscene_or_spoiler" in FLAGS and "cutscene_reaction" in FLAGS
    r = tidy_review(answer(flags={**{n: False for n in FLAGS}, "cutscene_reaction": True}), duration=60.0, words=[], cfg=CFG)
    assert r.flags == ("cutscene_reaction",)


def test_a_refused_review_becomes_a_clip_that_waits_for_a_tap(tmp_path):
    reviewer, _, _, db = fake_reviewer(tmp_path, beta=[reply(None, stop_reason="refusal")])
    review = reviewer.review(channel="c", stills=[], transcript_lines=[], words=(), chat_sample=[], facts="", duration=50.0)
    assert review.refused and not review.worth_posting and review.end_s == 50.0
    db.close()


def test_a_truncated_review_is_an_error(tmp_path):
    reviewer, _, _, db = fake_reviewer(tmp_path, beta=[reply(None, stop_reason="max_tokens")])
    with pytest.raises(ReviewError):
        reviewer.review(channel="c", stills=[], transcript_lines=[], words=(), chat_sample=[], facts="", duration=50.0)
    db.close()
