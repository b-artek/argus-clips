import dataclasses

from argus.config import ChannelCfg, ReviewCfg
from argus.db import Database
from argus.events import Moment
from argus.gate import account_gate, clip_gate
from argus.pipeline.review import Review

CFG = ReviewCfg()
CAMPAIGN = ChannelCfg(login="streamer", basis="campaign", auto_post=True)
GOOD = Review(worth_posting=True, score=8, confidence=0.9, what_happened="x", start_s=0, end_s=30,
              hook_title="He drove off the bridge", caption="", hashtags=(), flags=(), flag_notes="",
              model="claude-opus-5-5")


def gate(**changes):
    args = dict(channel=CAMPAIGN, review=GOOD, reviewed=True, cfg=CFG, paused=False)
    args.update(changes)
    return clip_gate(**args)


def test_a_good_reviewed_clip_on_a_campaign_channel_posts_by_itself():
    decision = gate()
    assert decision.auto and decision.reasons == ()


def test_each_rule_holds_the_clip_and_says_why():
    cases = [
        (dict(paused=True), "posting is paused"),
        (dict(channel=ChannelCfg(login="bigname", basis="none")), "no stated permission"),
        (dict(channel=ChannelCfg(login="s", basis="campaign", auto_post=False)), "switched off"),
        (dict(reviewed=False), "not reviewed"),
        (dict(review=None), "not reviewed"),
        (dict(review=dataclasses.replace(GOOD, worth_posting=False, score=5)), "5 out of 10"),
        (dict(review=dataclasses.replace(GOOD, confidence=0.6)), "60% sure"),
        (dict(review=dataclasses.replace(GOOD, flags=("music",))), "copyrighted music"),
        (dict(review=dataclasses.replace(GOOD, flags=("cutscene_or_spoiler",))), "spoiler"),
        # Added with auto-posting: a film or another creator's video on screen
        # is the usual source of copyright strikes, so it never goes out with nobody looking.
        (dict(review=dataclasses.replace(GOOD, flags=("someone_elses_video",))), "someone else's video"),
        (dict(review=dataclasses.replace(GOOD, hook_title="")), "no title"),
    ]
    for changes, expected in cases:
        decision = gate(**changes)
        assert not decision.auto, changes
        assert any(expected in reason for reason in decision.reasons), (changes, decision.reasons)


def test_an_ordinary_pass_waits_and_only_a_strong_one_posts_by_itself():
    # On the review's scale a 7 is "okay" and an 8 is "good". A 7 is made and sent
    # to the owner, but with nobody looking only 8 and up go out.
    okay = gate(review=dataclasses.replace(GOOD, score=7))
    assert not okay.auto and okay.reasons == ("the review scored it 7 out of 10, and only 8 or more posts by itself",)
    assert gate(review=dataclasses.replace(GOOD, score=9)).auto
    assert gate(review=dataclasses.replace(GOOD, score=7), cfg=dataclasses.replace(CFG, auto_post_min_score=7)).auto
    low = gate(review=dataclasses.replace(GOOD, worth_posting=False, score=6))
    assert low.reasons == ("the review scored it 6 out of 10",)  # said once, not twice


def test_a_cutscene_reaction_posts_only_when_switched_on_and_the_streamer_is_on_camera():
    # A cutscene reaction with the streamer on camera may post by itself. A bare cutscene or a big
    # spoiler still waits for the owner.
    reaction = dataclasses.replace(GOOD, flags=("cutscene_reaction",))
    waits = gate(review=reaction, layout="stack")  # the code's own setting: every flag waits
    assert not waits.auto and waits.reasons == ("flagged: a cutscene the streamer reacts to",)

    launch = dataclasses.replace(CFG, cutscene_reactions_post=True)
    assert gate(review=reaction, cfg=launch, layout="stack").auto  # webcam over the game
    assert gate(review=reaction, cfg=launch, layout="wide").auto  # the camera is the whole picture
    for layout in ("blur", None):  # no face found: bare game footage
        no_face = gate(review=reaction, cfg=launch, layout=layout)
        assert not no_face.auto and "no facecam was found" in no_face.reasons[0]
    spoiler = gate(review=dataclasses.replace(GOOD, flags=("cutscene_or_spoiler",)), cfg=launch, layout="stack")
    assert not spoiler.auto and "spoiler" in spoiler.reasons[0]
    both = gate(review=dataclasses.replace(GOOD, flags=("cutscene_reaction", "music")), cfg=launch, layout="stack")
    assert both.reasons == ("flagged: copyrighted music",)  # the other flags are untouched


def test_a_nudity_clip_always_waits_and_says_whether_it_was_blurred():
    nude = dataclasses.replace(GOOD, flags=("nudity",))
    blurred = gate(review=nude, layout="stack")
    assert not blurred.auto and blurred.reasons == (
        "flagged: nudity or sexual content (the game picture is blurred out in this clip: watch it before you tap)",)
    for layout in ("blur", "wide", None):
        bare = gate(review=nude, layout=layout)
        assert not bare.auto and "NOT blurred" in bare.reasons[0] and "do not post it as it is" in bare.reasons[0]


def test_every_reason_is_listed_not_just_the_first():
    decision = gate(paused=True, review=dataclasses.replace(GOOD, confidence=0.5, flags=("music", "gambling")))
    assert len(decision.reasons) == 4


def test_a_big_name_can_be_switched_to_auto_by_the_owner():
    assert gate(channel=ChannelCfg(login="bigname", basis="none", auto_post=True)).auto


def make_account(tmp_path, platform="youtube"):
    db = Database(tmp_path / "g.sqlite3")
    ids = db.sync_channels([CAMPAIGN])
    moment_id = db.add_moment(ids["twitch:streamer"], Moment("streamer", 1, 2, 3, 5.0, 20.0, 4.0, 12))
    db.execute("INSERT INTO accounts (platform, handle) VALUES (?, ?)", (platform, "@example_account"))
    account_id = db.query("SELECT id FROM accounts")[0]["id"]

    def post(at: float, status: str = "posted"):
        clip_id = db.add_clip(moment_id, start_ts=0, end_ts=1, raw_path="raw.ts")
        db.execute("INSERT INTO posts (clip_id, account_id, status, posted_at) VALUES (?, ?, ?, ?)",
                   (clip_id, account_id, status, at))

    return db, account_id, post


def test_account_caps(tmp_path):
    db, account, post = make_account(tmp_path)
    now = 1_800_000_000.0
    assert account_gate(db, account, "youtube", now=now).auto  # nothing posted yet

    post(now - 10 * 60)
    held = account_gate(db, account, "youtube", now=now)
    assert not held.auto and "less than 20 minutes ago" in held.reasons[0] and "free in 10 min" in held.reasons[0]
    assert account_gate(db, account, "youtube", now=now + 11 * 60).auto  # the gap has passed

    for i in range(7):
        post(now - (i + 2) * 3600)
    capped = account_gate(db, account, "youtube", now=now + 11 * 60)
    assert not capped.auto and "limit of 8" in capped.reasons[0]
    assert account_gate(db, account, "youtube", now=now + 25 * 3600).auto  # a day later the count has rolled off
    db.close()


def test_a_raised_limit_and_how_long_the_gap_has_left(tmp_path):
    db, account, post = make_account(tmp_path)
    now = 1_800_000_000.0
    for i in range(8):
        post(now - (i + 1) * 3600)
    assert not account_gate(db, account, "youtube", now=now).auto  # the usual limit of 8
    assert account_gate(db, account, "youtube", now=now, daily_cap=25).auto  # launch days: 25

    post(now - 5 * 60)
    wait = account_gate(db, account, "youtube", now=now, daily_cap=25)
    assert not wait.auto and wait.retry_s == 15 * 60  # only the gap is in the way: worth asking again then
    full = account_gate(db, account, "youtube", now=now, daily_cap=9)
    assert not full.auto and full.retry_s == 0 and "limit of 9" in full.reasons[0]  # waiting 15 minutes would not help
    short = account_gate(db, account, "youtube", now=now, daily_cap=25, min_gap_s=10 * 60)  # launch days: 10 minutes
    assert not short.auto and short.retry_s == 5 * 60 and "less than 10 minutes ago" in short.reasons[0]
    assert account_gate(db, account, "youtube", now=now, daily_cap=25, min_gap_s=4 * 60).auto
    db.close()


def test_failed_posts_do_not_use_up_the_cap(tmp_path):
    db, account, post = make_account(tmp_path)
    now = 1_800_000_000.0
    for i in range(10):
        post(now - (i + 1) * 3600, status="failed")
    assert account_gate(db, account, "youtube", now=now).auto
    db.close()


def test_tiktok_always_waits_for_a_tap(tmp_path):
    db, account, _ = make_account(tmp_path, platform="tiktok")
    decision = account_gate(db, account, "tiktok")
    assert not decision.auto and "Tiktok posts always wait" in decision.reasons[0]
    db.close()


def test_a_seven_counts_only_when_the_review_is_really_sure():
    # A 7 only counts when the review is really sure.
    from argus.config import ReviewCfg

    cfg = ReviewCfg(min_score=8, auto_post_min_score=8, near_miss_confidence=0.75)
    assert cfg.clears(8, 0.5, 8) and cfg.clears(7, 0.75, 8)
    assert not cfg.clears(7, 0.72, 8) and not cfg.clears(6, 0.99, 8)
    assert not ReviewCfg().clears(6, 1.0, 7)  # off unless set
