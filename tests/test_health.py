"""Posting pacing: warm accounts up, post one platform at a
time, drop clips that waited too long, and rest an account the platform has stopped showing."""

import asyncio
import dataclasses
import json
import time

from test_feed import PASSED
from test_post import CAMPAIGN, posting

from argus import health
from argus.config import PostingCfg, ReviewCfg

SEVEN = dataclasses.replace(PASSED, score=7)


def setup(tmp_path, **posting_cfg):
    argus, db, clip, feed, poster = posting(tmp_path)
    argus.cfg.posting = PostingCfg(min_gap_minutes=10, **posting_cfg)
    argus.cfg.review = ReviewCfg(auto_post_min_score=7, auto_post_confidence=0.5)
    return argus, db, clip, feed, poster


def moment_ended(db, clip_id, hours_ago):
    db.execute("UPDATE clips SET end_ts = ? WHERE id = ?", (time.time() - hours_ago * 3600, clip_id))


def account(db, platform):
    return next(a for a in db.accounts() if a["platform"] == platform)


def test_a_waiting_seven_goes_stale_after_three_hours_and_an_eight_does_not(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, max_age_hours=3, max_age_hours_strong=24)
    seven, eight = clip("a", review=SEVEN), clip("b")
    for c in (seven, eight):
        moment_ended(db, c, 4)
        db.queue_add(c, "youtube", mode="tap")
    assert argus.too_old(seven) > 0 and argus.too_old(eight) == 0
    asyncio.run(argus._queue_round())
    assert [r.clip_id for r in poster.requests] == [eight]
    assert db.queued() == []
    assert any("Too old, not posted: clip" in t and f"clip {seven}" in t for t in feed.texts)
    assert argus.post_when_free(seven, ["instagram"]).startswith("Too old to post")
    db.close()


def test_a_fresh_seven_goes_before_a_stale_seven(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, max_age_hours=3)
    stale, fresh = clip("a", review=SEVEN), clip("b", review=SEVEN)
    moment_ended(db, stale, 2)
    moment_ended(db, fresh, 0.2)
    db.queue_add(stale, "youtube", mode="tap")
    db.queue_add(fresh, "youtube", mode="tap")
    assert [r["clip_id"] for r in db.queued("youtube")] == [fresh, stale]
    db.close()


def test_one_clip_reaches_its_platforms_one_at_a_time(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, cross_post_gap_minutes=30)
    c = clip("a")
    moment_ended(db, c, 0.1)
    asyncio.run(argus._auto_post(c, CAMPAIGN, PASSED, True))
    assert [r.platform for r in poster.requests] == ["youtube"]  # the first now, the next through the queue
    assert [r["platform"] for r in db.queued()] == ["instagram"]
    asyncio.run(argus._queue_round())
    assert len(poster.requests) == 1  # 30 minutes have not passed
    db.execute("UPDATE posts SET posted_at = posted_at - 31 * 60")
    asyncio.run(argus._queue_round())
    assert [r.platform for r in poster.requests] == ["youtube", "instagram"]
    db.close()


def test_a_warming_account_takes_few_posts_spread_out_and_the_best_gets_each_turn(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, warmup_cap=3)
    yt = account(db, "youtube")
    assert argus.warm_cap("youtube") == 3 and argus.gap_for("youtube") == 8 * 3600  # never posted: warming
    weak, strong = clip("a", review=SEVEN), clip("b")
    for c in (weak, strong):
        moment_ended(db, c, 0.1)
    asyncio.run(argus._auto_post(weak, CAMPAIGN, SEVEN, True))
    asyncio.run(argus._auto_post(strong, CAMPAIGN, PASSED, True))
    assert poster.requests == []  # lined up, not first-come
    asyncio.run(argus._queue_round())
    assert [(r.clip_id, r.platform) for r in poster.requests] == [(strong, "youtube"), (strong, "instagram")]
    asyncio.run(argus._queue_round())
    assert len(poster.requests) == 2  # the next turn is 8 hours away
    assert argus.next_turn("youtube") > time.time() + 7.9 * 3600
    assert "warming up, 3 a day" in " ".join(argus.account_lines())

    # A warm-up set by hand is lower still, and runs out.
    health.set_warmup(db, yt["id"], cap=2, until=time.time() + 3600)
    assert argus.cap_for("youtube") == 2
    health.set_warmup(db, yt["id"], cap=2, until=time.time() - 1)
    assert argus.cap_for("youtube") == 3
    db.close()


def test_an_old_account_is_not_warming_up(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, warmup_cap=3)
    c = clip("a")
    argus.posting.send(c, "youtube", CAMPAIGN, mode="auto")
    db.execute("UPDATE posts SET posted_at = posted_at - 8 * 86400")
    assert argus.warm_cap("youtube") == 0 and argus.gap_for("youtube") == 600
    db.close()


def views_of(db, account_id, counts, *, days_ago=2.0):
    """Live posts on the account, each read at a day old with the given views (newest first in `counts`)."""
    for i, n in enumerate(reversed(counts)):
        db.execute("INSERT INTO clips (moment_id, start_ts, end_ts, raw_path, state, created_at) "
                   "VALUES (1, 0, 1, 'raw.ts', 'rendered', 0)")
        clip_id = db.query("SELECT MAX(id) AS id FROM clips")[0]["id"]
        posted = time.time() - days_ago * 86400 + i * 60
        db.execute("INSERT INTO posts (clip_id, account_id, mode, status, posted_at) VALUES (?, ?, 'auto', 'posted', ?)",
                   (clip_id, account_id, posted))
        post_id = db.query("SELECT MAX(id) AS id FROM posts")[0]["id"]
        db.add_post_metrics(post_id, mark_h=24, age_h=24, views=n, likes=0, comments=0, shares=0, saves=0)


def test_a_suppressed_account_rests_then_warms_up_again_then_is_left_alone(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, suppressed_posts=5, suppressed_views=20, rest_hours=48, warmup_days=7)
    yt = account(db, "youtube")
    views_of(db, yt["id"], [0, 1, 0, 3, 0])
    changes = asyncio.run(argus._health_round())
    assert [(c.account["platform"], c.what) for c in changes] == [("youtube", "rested")]
    assert argus.posting.closed_until("youtube") > time.time() + 47 * 3600
    assert argus.warm_cap("youtube") == 1
    assert any("looks suppressed" in t for t in feed.texts)
    assert "resting until" in " ".join(argus.account_lines())
    assert asyncio.run(argus._health_round()) == []  # not rested twice

    # Nine days on, its posts since the rest are still not shown: Argus stops posting there by itself.
    state = json.loads(db.get_setting(f"health:{yt['id']}"))
    db.set_setting(f"health:{yt['id']}", json.dumps({"stage": "resting", "since": state["since"] - 10 * 86400}))
    views_of(db, yt["id"], [2, 4], days_ago=1.5)
    changes = asyncio.run(argus._health_round())
    assert [c.what for c in changes] == ["retired"] and health.retired(db, yt["id"])
    c = clip("a")
    db.execute("DELETE FROM settings WHERE key LIKE 'closed:%'")
    asyncio.run(argus._auto_post(c, CAMPAIGN, PASSED, True))
    assert [r.platform for r in poster.requests] == ["instagram"]  # not YouTube
    db.close()


def test_an_account_with_one_good_post_is_not_rested(tmp_path):
    argus, db, clip, feed, poster = setup(tmp_path, suppressed_posts=5)
    views_of(db, account(db, "youtube")["id"], [0, 0, 150, 0, 0])
    views_of(db, account(db, "instagram")["id"], [0, 0, 0, 0])  # too few posts to judge
    assert asyncio.run(argus._health_round()) == []
    db.close()
