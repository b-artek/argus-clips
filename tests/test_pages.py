"""Themed pages: each streamer posts on its own page's accounts, with that page's own limits,
and a clip goes to one page only."""

import asyncio
import time

import pytest
from test_feed import PASSED
from test_post import CAMPAIGN, posting
from test_web import dashboard, login, run

from argus.config import ConfigError, PageCfg, load_config
from argus.post.base import FAILED, Account, PostResult
from argus.posting import Posting

EXAMPLE_PAGE = PageCfg(name="Example Streamer", channels=("streamer",), youtube="@exampleclips", instagram="exampleclips", tiktok="")


def with_pages(argus, db, poster, *pages):
    poster.listed += [Account("yt2", "youtube", "@ExampleClips"), Account("ig2", "instagram", "@exampleclips")]
    argus.posting = Posting(db, poster, pages=pages)
    argus.posting.connect()
    return argus.posting


def test_a_streamer_posts_on_its_pages_accounts_and_the_rest_stay_on_argus(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p = with_pages(argus, db, poster, EXAMPLE_PAGE)
    clip_id = clip("a")
    assert p.page_of(clip_id) == "Example Streamer"
    assert p.account_for("youtube", "Example Streamer")["provider_ref"] == "yt2"
    assert p.account_for("youtube")["provider_ref"] == "yt1"  # Argus never takes an account a page claimed
    assert p.account_for("tiktok", "Example Streamer")["provider_ref"] == "tt1"  # no TikTok of its own yet: Argus's
    for platform in ("youtube", "instagram"):
        p.send(clip_id, platform, CAMPAIGN, mode="tap", seen_by_owner=True)
    assert [r.account_ref for r in poster.requests] == ["yt2", "ig2"]
    assert p.waiting(clip_id) == ["tiktok"]  # never posted again on another page
    db.close()


def test_without_pages_everything_is_as_before(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    assert argus.posting.page_of(clip("a")) == "Argus"
    assert argus.posting.account_for("youtube")["provider_ref"] == "yt1"
    assert [s[0] for s in argus.posting.slots()] == ["Argus"] * 3
    db.close()


def test_a_limit_on_one_page_leaves_the_other_open(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p = with_pages(argus, db, poster, EXAMPLE_PAGE)
    poster.results["youtube"] = PostResult(FAILED, error="You have reached your daily YouTube upload limit.")
    p.send(clip("a"), "youtube", CAMPAIGN, mode="tap", seen_by_owner=True)
    assert p.closed_until("youtube", "Example Streamer") > time.time() + 5 * 3600
    assert p.closed_until("youtube") == 0.0
    db.set_setting("closed:instagram", f"{time.time() + 3600:.0f}")  # the record kept before pages: Argus's
    assert p.closed_until("instagram") > time.time() and p.closed_until("instagram", "Example Streamer") == 0.0
    db.close()


def test_the_queue_gives_each_page_its_own_turn(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    p = with_pages(argus, db, poster, EXAMPLE_PAGE)
    example_streamer, other = clip("a"), clip("b")
    db.update_clip(other, page="Argus")
    db.queue_add(example_streamer, "youtube")
    db.queue_add(other, "youtube")
    assert asyncio.run(argus._queue_round()) == 2
    assert sorted(r.account_ref for r in poster.requests) == ["yt1", "yt2"]
    assert p.page_of(other) == "Argus"
    db.close()


def test_the_dashboard_moves_an_unposted_clip_but_never_a_posted_one(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    p = with_pages(argus, db, poster, EXAMPLE_PAGE)
    fresh, live = clip("a"), clip("b")
    p.send(live, "youtube", CAMPAIGN, mode="tap", seen_by_owner=True)

    async def scenario(client):
        await login(client)
        r = await client.post(f"/api/clip/{fresh}/page", json={"page": "Argus"})
        assert r.status == 200
        r = await client.post(f"/api/clip/{live}/page", json={"page": "Argus"})
        assert r.status == 409
        r = await client.post(f"/api/clip/{fresh}/page", json={"page": "Nowhere"})
        assert r.status == 400
        s = await (await client.get("/api/summary")).json()
        assert [x["name"] for x in s["pages"]] == ["Argus", "Example Streamer"]
        assert {(l["page"], l["platform"]) for l in s["limits"]} >= {("Example Streamer", "youtube"), ("Argus", "youtube")}

    run(argus, scenario)
    assert p.page_of(fresh) == "Argus" and p.page_of(live) == "Example Streamer"
    db.close()


def test_config_refuses_a_streamer_on_two_pages_or_an_unknown_one(tmp_path):
    base = '[paths]\ndata_root = "{root}"\n[[channels]]\nlogin = "example_streamer"\n[[channels]]\nlogin = "example_streamer_two"\n'.format(
        root=tmp_path.as_posix())
    good = base + '[[pages]]\nname = "Example Streamer"\nchannels = ["example_streamer"]\nyoutube = "@ExampleClips"\n'
    path = tmp_path / "c.toml"
    path.write_text(good, encoding="utf-8")
    cfg = load_config(path, resolve_tools=False)
    assert cfg.pages[0].channels == ("example_streamer",) and cfg.pages[0].handle("youtube") == "exampleclips"
    for bad in ('[[pages]]\nname = "A"\nchannels = ["example_streamer"]\n[[pages]]\nname = "B"\nchannels = ["example_streamer"]\n',
                '[[pages]]\nname = "A"\nchannels = ["nobody"]\n',
                '[[pages]]\nname = "Argus"\nchannels = ["example_streamer"]\n'):
        path.write_text(base + bad, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(path, resolve_tools=False)


def test_a_page_has_its_own_lower_daily_limit_only_on_its_own_accounts(tmp_path):
    # The main account keeps 20 a day; a page's own accounts can have a lower limit.
    from dataclasses import replace

    from argus.config import PostingCfg

    argus, db, clip, feed, poster = posting(tmp_path)
    argus.cfg.posting = PostingCfg(daily_cap=20, platform_caps={"youtube": 8})
    with_pages(argus, db, poster, replace(EXAMPLE_PAGE, daily_cap=8))
    assert argus.cap_for("instagram") == 20 and argus.cap_for("instagram", "Example Streamer") == 8
    assert argus.cap_for("youtube") == 8 and argus.cap_for("youtube", "Example Streamer") == 8
    assert argus.cap_for("tiktok") == 15
    assert argus.cap_for("tiktok", "Example Streamer") == 15  # no TikTok of its own yet: it posts on Argus's, with Argus's limit
    db.close()


def test_buttons_offer_only_platforms_with_a_working_account_for_the_clips_page(tmp_path):
    # The Argus Instagram was suspended while the page's streamer worked.
    argus, db, clip, feed, poster = posting(tmp_path)
    poster.listed = [a for a in poster.listed if a.platform != "instagram"]  # Argus's Instagram gone
    p = with_pages(argus, db, poster, EXAMPLE_PAGE)
    example_clip = clip("a")
    assert p.available(example_clip) == ["youtube", "instagram", "tiktok"]  # its own Instagram works
    db.update_clip(example_clip, page="Argus")  # moved to the Argus page, whose Instagram is gone
    assert p.available(example_clip) == ["youtube", "tiktok"]
    db.set_setting("closed:youtube", f"{time.time() + 3600:.0f}")
    assert p.available(example_clip) == ["tiktok"]  # closed by YouTube: no button until it opens
    db.close()
