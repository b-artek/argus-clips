"""The Away switch: paid-campaign clips wait while the owner is away, because each link has to be
submitted to its campaign within 30 minutes of going live."""

import asyncio
import time

from test_feed import PASSED
from test_post import CAMPAIGN, posting
from test_web import dashboard, login, run

from argus.app import Argus
from argus.config import ChannelCfg

FREE = ChannelCfg(login="streamer", handle="@streamer", basis="none", auto_post=True)


def test_away_holds_campaign_clips_and_here_releases_them_one_at_a_time(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    argus.channels = {"streamer": CAMPAIGN}
    feed.paused = False
    first, second = clip("a"), clip("b")
    argus.set_away(True)
    asyncio.run(argus._auto_post(first, CAMPAIGN, PASSED, True))
    asyncio.run(argus._auto_post(second, CAMPAIGN, PASSED, True))
    assert poster.requests == []
    queued = db.queued()
    assert {(r["clip_id"], r["platform"], r["mode"]) for r in queued} == {
        (c, p, "auto") for c in (first, second) for p in ("youtube", "instagram")}  # never TikTok
    assert any("waiting until you're back" in t for t in feed.texts)
    assert asyncio.run(argus._queue_round()) == 0 and len(db.queued()) == 4

    assert "2 campaign clips lined up" in argus.set_away(False)
    assert asyncio.run(argus._queue_round()) == 2  # one per platform per turn
    assert all(not r.seen_by_owner for r in poster.requests)
    assert {r.platform for r in poster.requests} == {"youtube", "instagram"}
    assert asyncio.run(argus._queue_round()) == 0  # the hour between posts
    db.close()


def test_away_leaves_other_streamers_posting(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path, FREE)
    argus.set_away(True)
    clip_id = clip("a")
    asyncio.run(argus._auto_post(clip_id, FREE, PASSED, True))
    assert {r.platform for r in poster.requests} == {"youtube", "instagram"} and db.queued() == []
    db.close()


def test_a_reminder_once_after_twelve_hours_away(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    argus.set_away(True)
    asyncio.run(argus._away_reminder())
    assert not any("over 12 hours" in t for t in feed.texts)
    db.set_setting("away_since", f"{time.time() - 13 * 3600:.0f}")
    asyncio.run(argus._away_reminder())
    asyncio.run(argus._away_reminder())
    assert sum("over 12 hours" in t for t in feed.texts) == 1
    db.close()


def test_the_dashboard_switches_away_and_shows_it(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    argus.channels = {"streamer": CAMPAIGN}
    argus.telegram = feed

    async def scenario(client):
        await login(client)
        assert (await (await client.get("/api/summary")).json())["away"] is False
        await client.post("/api/away", json={"away": True})
        assert (await (await client.get("/api/summary")).json())["away"] is True
        await client.post("/api/away", json={"away": False})
        assert (await (await client.get("/api/summary")).json())["away"] is False

    run(argus, scenario)
    assert any(t.startswith("Away.") for t in feed.texts) and any(t.startswith("Welcome back") for t in feed.texts)
    db.close()


def test_lined_up_only_posts_nothing_new_but_the_line_up_keeps_going(tmp_path):
    # Owner away: only what they lined up should go out, nothing else.
    argus, db, clip, feed, poster = dashboard(tmp_path)
    argus.channels = {"streamer": FREE}
    feed.paused = False
    mine, new = clip("a"), clip("b")
    db.queue_add(mine, "instagram")
    assert "Lined-up only" in argus.set_lined_up_only(True)
    asyncio.run(argus._auto_post(new, FREE, PASSED, True))
    assert poster.requests == []  # a passing clip does not post by itself
    assert asyncio.run(argus._queue_round()) == 1  # but the owner's line-up does
    assert [(r.platform, r.seen_by_owner) for r in poster.requests] == [("instagram", True)]
    assert "back on" in argus.set_lined_up_only(False)
    asyncio.run(argus._auto_post(new, FREE, PASSED, True))
    assert len(poster.requests) > 1
    db.close()


def test_lined_up_only_keeps_clips_argus_held_back_waiting(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    argus.channels = {"streamer": FREE}
    feed.paused = False
    held = clip("a")
    db.queue_add(held, "instagram", mode="auto")
    argus.set_lined_up_only(True)
    assert asyncio.run(argus._queue_round()) == 0 and len(db.queued()) == 1  # waits, not dropped
    argus.set_lined_up_only(False)
    assert asyncio.run(argus._queue_round()) == 1
    db.close()
