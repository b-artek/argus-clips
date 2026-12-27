"""The dashboard (argus/web)."""

import asyncio
import dataclasses
import time
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
from test_feed import PASSED
from test_post import CAMPAIGN, posting

from argus.app import Argus
from argus.config import PostingCfg, ReviewCfg
from argus.web.server import build_app, token_for


def dashboard(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    argus.cfg = SimpleNamespace(review=ReviewCfg(), posting=PostingCfg(min_gap_minutes=60), data_root=tmp_path, campaigns=())
    argus.next_turn = Argus.next_turn.__get__(argus)
    return argus, db, clip, feed, poster


def run(argus, scenario, password="horse battery"):
    async def go():
        async with TestClient(TestServer(build_app(argus, password))) as client:
            await scenario(client)
    asyncio.run(go())


async def login(client, password="horse battery"):
    response = await client.post("/login", data={"password": password}, allow_redirects=False)
    assert response.status == 302


def test_nothing_opens_without_the_password(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")

    async def scenario(client):
        assert (await client.get("/api/clips")).status == 401
        assert (await client.get(f"/media/{clip_id}.mp4")).status == 401
        assert (await client.post(f"/api/clip/{clip_id}/post", json={"platform": "youtube"})).status == 401
        page = await client.get("/", allow_redirects=False)
        assert page.status == 302 and page.headers["Location"] == "/login"
        wrong = await client.post("/login", data={"password": "guess"}, allow_redirects=False)
        assert wrong.status == 401
        await login(client)
        assert (await client.get("/api/clips")).status == 200

    run(argus, scenario)
    assert poster.requests == []
    assert token_for("a") != token_for("b")
    db.close()


def test_the_lists_split_clips_by_what_has_happened_to_them(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    seven = dataclasses.replace(PASSED, score=7)
    waiting_7, waiting_8, posted, skipped = clip("a", review=seven), clip("b"), clip("c"), clip("d", state="skipped")
    clip("old", hours_ago=60)  # outside the 48 hours
    argus.posting.send(posted, "youtube", CAMPAIGN, mode="tap", seen_by_owner=True)

    async def scenario(client):
        await login(client)
        to_post = (await (await client.get("/api/clips?tab=topost")).json())["clips"]
        assert [c["id"] for c in to_post] == [waiting_8, waiting_7]  # the best first
        assert {p["platform"]: p["can_post"] for p in to_post[0]["platforms"]} == {"youtube": True, "instagram": True, "tiktok": True}
        done = (await (await client.get("/api/clips?tab=posted")).json())["clips"]
        assert [c["id"] for c in done] == [posted] and done[0]["platforms"][0]["url"].startswith("https://youtube")
        assert [c["id"] for c in (await (await client.get("/api/clips?tab=skipped")).json())["clips"]] == [skipped]
        older = (await (await client.get("/api/clips?tab=topost&hours=72")).json())["clips"]
        assert len(older) == 3
        strip = await (await client.get("/api/summary")).json()
        assert {l["platform"]: l["live"] for l in strip["limits"]} == {"youtube": 1, "instagram": 0, "tiktok": 0}

    run(argus, scenario)
    db.close()


def test_tiktok_only_after_the_clip_was_watched_in_the_page(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")

    async def scenario(client):
        await login(client)
        for action in ("post", "queue"):
            refused = await client.post(f"/api/clip/{clip_id}/{action}", json={"platform": "tiktok"})
            assert refused.status == 409 and "Watch the clip first" in (await refused.json())["message"]
        queued = await client.post(f"/api/clip/{clip_id}/queue", json={"platform": "tiktok", "seen": True})
        assert queued.status == 200 and "Lined up for TikTok" in (await queued.json())["message"]

    run(argus, scenario)
    assert poster.requests == [] and [q["platform"] for q in db.queued()] == ["tiktok"]
    db.close()


def test_post_now_goes_through_the_same_path_as_a_telegram_tap(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")

    async def scenario(client):
        await login(client)
        answer = await client.post(f"/api/clip/{clip_id}/post", json={"platform": "instagram"})
        assert "Instagram: now" in (await answer.json())["message"]
        for _ in range(50):
            if poster.requests:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)

    run(argus, scenario)
    assert [(r.clip_id, r.platform, r.seen_by_owner) for r in poster.requests] == [(clip_id, "instagram", True)]
    assert any("is live on Instagram Reels" in t for t in feed.texts)  # Telegram hears of it too
    db.close()


def test_the_queue_posts_the_best_clip_at_each_turn_and_spaces_the_rest(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    seven = dataclasses.replace(PASSED, score=7)
    weaker, better = clip("a", review=seven), clip("b")
    db.queue_add(weaker, "instagram")
    db.queue_add(better, "instagram")

    assert asyncio.run(argus._queue_round()) == 1
    assert [(r.clip_id, r.platform, r.seen_by_owner) for r in poster.requests] == [(better, "instagram", True)]
    assert asyncio.run(argus._queue_round()) == 0  # the hour between posts has not passed
    assert argus.next_turn("instagram") > time.time() + 59 * 60
    db.execute("UPDATE posts SET posted_at = posted_at - 61 * 60")
    assert asyncio.run(argus._queue_round()) == 1
    assert [r.clip_id for r in poster.requests] == [better, weaker] and db.queued() == []
    db.close()


def test_the_queue_drops_what_was_skipped_or_posted_meanwhile_and_waits_while_paused(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    skipped, by_hand = clip("a"), clip("b")
    db.queue_add(skipped, "instagram")
    db.queue_add(by_hand, "instagram")
    feed.paused = True
    assert asyncio.run(argus._queue_round()) == 0 and len(db.queued()) == 2
    feed.paused = False
    db.update_clip(skipped, state="skipped")
    argus.posting.send(by_hand, "instagram", CAMPAIGN, mode="tap", seen_by_owner=True)
    db.execute("UPDATE posts SET posted_at = posted_at - 61 * 60")
    assert asyncio.run(argus._queue_round()) == 0 and db.queued() == []
    assert [r.clip_id for r in poster.requests] == [by_hand]  # only the hand-made post
    db.close()


def test_a_platform_that_said_wait_takes_nothing_from_the_queue(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")
    db.set_setting("closed:youtube", f"{time.time() + 3600:.0f}")
    db.queue_add(clip_id, "youtube")
    assert asyncio.run(argus._queue_round()) == 0 and poster.requests == []
    assert argus.next_turn("youtube") > time.time() + 3500
    db.close()


def test_the_owners_caption_replaces_the_reviewers_line_only(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")

    async def scenario(client):
        await login(client)
        saved = await client.post(f"/api/clip/{clip_id}/caption", json={"caption": "  He  actually did it  "})
        assert (await saved.json())["message"] == "Caption saved."
        card = (await (await client.get("/api/clips?tab=topost")).json())["clips"][0]
        assert card["own_caption"] and card["post_text"].splitlines()[0] == "He actually did it"

    run(argus, scenario)
    argus.posting.send(clip_id, "instagram", CAMPAIGN, mode="tap", seen_by_owner=True)
    assert poster.requests[-1].caption.splitlines()[:2] == ["He actually did it", "@streamer on Twitch"]
    db.close()


def test_skip_and_undo_and_a_clip_outside_the_data_folder_is_never_served(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")
    db.queue_add(clip_id, "instagram")

    async def scenario(client):
        await login(client)
        assert (await client.get(f"/media/{clip_id}.mp4")).status == 200
        await client.post(f"/api/clip/{clip_id}/skip", json={})
        assert db.clip(clip_id)["state"] == "skipped" and db.queued() == []
        await client.post(f"/api/clip/{clip_id}/unskip", json={})
        assert db.clip(clip_id)["state"] == "rendered"
        db.update_clip(clip_id, out_path=str(tmp_path.parent / "elsewhere.mp4"))
        assert (await client.get(f"/media/{clip_id}.mp4")).status == 404

    run(argus, scenario)
    db.close()


def test_cards_show_a_picture_made_once_and_only_from_the_data_folder(tmp_path, monkeypatch):
    from argus.web import server

    argus, db, clip, feed, poster = dashboard(tmp_path)
    argus.cfg.tools = SimpleNamespace(ffmpeg="ffmpeg")
    clip_id = clip("a")
    made = []
    monkeypatch.setattr(server, "poster", lambda ffmpeg, path: made.append(path) or b"jpeg")

    async def scenario(client):
        assert (await client.get(f"/poster/{clip_id}.jpg")).status == 401
        await login(client)
        card = (await (await client.get("/api/clips?tab=topost")).json())["clips"][0]
        assert card["poster"].startswith(f"/poster/{clip_id}.jpg?v=")
        for _ in range(2):
            response = await client.get(card["poster"])
            assert response.status == 200 and await response.read() == b"jpeg"
            assert "max-age" in response.headers["Cache-Control"]
        assert len(made) == 1  # kept, not made again
        db.update_clip(clip_id, out_path=str(tmp_path.parent / "elsewhere.mp4"))
        assert (await client.get(f"/poster/{clip_id}.jpg")).status == 404

    run(argus, scenario)
    db.close()


def test_post_to_all_sends_everywhere_and_tiktok_only_once_watched(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    unseen, seen = clip("a"), clip("b")

    async def scenario(client):
        await login(client)
        first = await (await client.post(f"/api/clip/{unseen}/post_all", json={})).json()
        assert "TikTok was left out" in first["message"]
        second = await (await client.post(f"/api/clip/{seen}/post_all", json={"seen": True})).json()
        assert "TikTok: now" in second["message"] and "Instagram: next turn" in second["message"]
        for _ in range(100):
            if len(poster.requests) >= 3:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)

    run(argus, scenario)
    assert sorted(r.platform for r in poster.requests if r.clip_id == unseen) == ["instagram", "youtube"]
    # YouTube and Instagram had just taken the first clip: the second waits its turn there.
    assert sorted(r.platform for r in poster.requests if r.clip_id == seen) == ["tiktok"]
    assert {r["platform"] for r in db.queued() if r["clip_id"] == seen} == {"youtube", "instagram"}
    db.close()


def test_post_to_all_lines_up_what_a_platform_cannot_take_now(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    clip_id = clip("a")
    db.set_setting("closed:youtube", f"{time.time() + 3600:.0f}")

    async def scenario(client):
        await login(client)
        answer = await (await client.post(f"/api/clip/{clip_id}/post_all", json={})).json()
        assert "Lined up for YouTube Shorts" in answer["message"]
        await asyncio.sleep(0.1)

    run(argus, scenario)
    assert [r.platform for r in poster.requests] == ["instagram"]
    assert [(q["clip_id"], q["platform"]) for q in db.queued()] == [(clip_id, "youtube")]
    db.close()


def test_a_posted_clip_or_one_without_its_recording_cannot_be_changed(tmp_path):
    argus, db, clip, feed, poster = dashboard(tmp_path)
    argus.cfg.keep = SimpleNamespace(raw_days=2)
    argus.pipeline = SimpleNamespace(reviewer=None)
    argus.edit_blocker = Argus.edit_blocker.__get__(argus)
    fresh, posted = clip("a"), clip("b")
    assert "recording has been deleted" in argus.edit_blocker(fresh)
    (tmp_path / "a" / "raw.ts").write_bytes(b"x")
    assert argus.edit_blocker(fresh) == ""
    argus.posting.send(posted, "instagram", CAMPAIGN, mode="tap", seen_by_owner=True)
    assert "already posted" in argus.edit_blocker(posted)

    async def scenario(client):
        await login(client)
        refused = await client.post(f"/api/clip/{posted}/remake", json={"start_s": 1, "end_s": 9, "title": "x"})
        assert refused.status == 409
        bad = await client.post(f"/api/clip/{fresh}/remake", json={"start_s": "soon", "end_s": 9})
        assert bad.status == 400

    run(argus, scenario)
    db.close()


def test_campaign_links_are_listed_to_send_until_each_pool_is_ticked_off(tmp_path):
    from argus.config import CampaignCfg

    argus, db, clip, feed, poster = dashboard(tmp_path)
    pools = ("https://example.com/c/campaigns/a", "https://example.com/c/campaigns/b")
    argus.cfg.campaigns = (CampaignCfg(name="Example Campaign", submit_urls=pools),)
    clip_id = clip("a")
    argus.posting.send(clip_id, "instagram", CAMPAIGN, mode="tap", seen_by_owner=True)
    post_id = db.posts_for_clip(clip_id)[0]["id"]

    async def scenario(client):
        await login(client)
        items = (await (await client.get("/api/summary")).json())["to_submit"]
        assert [(i["clip_id"], [p["url"] for p in i["places"]]) for i in items] == [(clip_id, list(pools))]
        await client.post(f"/api/submitted/{post_id}", json={"submitted": True, "place": 0})
        items = (await (await client.get("/api/summary")).json())["to_submit"]
        assert [p["done"] for p in items[0]["places"]] == [True, False]
        await client.post(f"/api/submitted/{post_id}", json={"submitted": True, "place": 1})
        assert (await (await client.get("/api/summary")).json())["to_submit"] == []

    run(argus, scenario)
    db.close()
