"""Posting: the rules, the Zernio adapter against a stand-in server, the record of what went where, and the buttons."""

import asyncio
import dataclasses
import json
import time

import httpx
import pytest
from test_feed import PASSED, FakeFeed, make

from argus.config import ChannelCfg, ConfigError, PostingCfg, ReviewCfg, load_config
from argus.gate import account_gate, clip_gate
from argus.post.base import FAILED, HELD, POSTED, Account, PostError, PostRequest, PostResult, refusal
from argus.post.zernio import ZernioPoster, build_body, fit_tags, parse_result
from argus.posting import Posting, post_text

CAMPAIGN = ChannelCfg(login="streamer", handle="@streamer", basis="campaign", auto_post=True, campaign="Example Campaign")
KEY = "sk_" + "a" * 64


def request(tmp_path, platform="youtube", **changes) -> PostRequest:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"not really a video")
    base = dict(clip_id=7, platform=platform, account_ref="acc1", video=video, title="He drove off the bridge",
                caption="the timing\n@streamer on Twitch\n#exampletag", tags=("exampletag", "fail"))
    return PostRequest(**{**base, **changes})


# The rules every posting service is held to ---------------------------------------------
def test_tiktok_is_refused_until_the_owner_has_tapped(tmp_path):
    assert "need your tap" in refusal(request(tmp_path, "tiktok"))
    assert refusal(request(tmp_path, "tiktok", seen_by_owner=True)) is None
    assert refusal(request(tmp_path, "youtube")) is None  # the other platforms may post by themselves


def test_other_refusals(tmp_path):
    assert "not a platform" in refusal(request(tmp_path, "myspace"))
    assert "no private upload" in refusal(request(tmp_path, "instagram", private=True))
    assert "missing" in refusal(request(tmp_path, video=tmp_path / "gone.mp4"))
    assert "no title or caption" in refusal(request(tmp_path, title="", caption=" "))


def test_the_same_post_always_carries_the_same_key(tmp_path):
    a, b = request(tmp_path), request(tmp_path)
    assert a.key == b.key == "argus-clip-7-youtube-acc1"
    assert request(tmp_path, "instagram").key != a.key and request(tmp_path, private=True).key != a.key


# What is sent to Zernio -----------------------------------------------------------------
def test_youtube_body(tmp_path):
    body = build_body(request(tmp_path), "https://media.example/clip.mp4")
    assert body["publishNow"] is True and body["content"].startswith("the timing")
    assert body["mediaItems"] == [{"type": "video", "url": "https://media.example/clip.mp4"}]
    (entry,) = body["platforms"]
    assert entry["platform"] == "youtube" and entry["accountId"] == "acc1"
    assert entry["platformSpecificData"] == {"title": "He drove off the bridge", "visibility": "public",
                                             "categoryId": "20", "madeForKids": False}
    assert body["tags"] == ["exampletag", "fail"] and "tiktokSettings" not in body
    private = build_body(request(tmp_path, private=True), "u")
    assert private["platforms"][0]["platformSpecificData"]["visibility"] == "private"


def test_instagram_body_is_a_reel(tmp_path):
    body = build_body(request(tmp_path, "instagram"), "u")
    assert body["platforms"][0]["platformSpecificData"] == {"shareToFeed": True}
    assert "tags" not in body and "tiktokSettings" not in body


def test_tiktok_body_carries_consent_only_for_a_clip_the_owner_tapped(tmp_path):
    with pytest.raises(PostError):
        build_body(request(tmp_path, "tiktok"), "u")
    body = build_body(request(tmp_path, "tiktok", seen_by_owner=True), "u", tiktok={"allow_duet": False})
    assert body["tiktokSettings"] == {
        "privacy_level": "PUBLIC_TO_EVERYONE", "allow_comment": True, "allow_duet": False, "allow_stitch": True,
        "content_preview_confirmed": True, "express_consent_given": True}
    # A test upload goes to the account holder's TikTok inbox as a draft: new connections cannot post privately.
    test = build_body(request(tmp_path, "tiktok", seen_by_owner=True, private=True), "u", tiktok={})
    assert test["tiktokSettings"] == {"draft": True, "content_preview_confirmed": True, "express_consent_given": True}


def test_tags_fit_youtubes_limits():
    assert fit_tags(("a", "a", " b ", "")) == ["a", "b"]
    assert sum(len(t) for t in fit_tags(tuple(f"{n:03d}" + "x" * 97 for n in range(9)))) == 500


# Reading Zernio's answers ---------------------------------------------------------------
def answer(status="published", post_status="published", **entry):
    return {"post": {"_id": "p1", "status": post_status,
                     "platforms": [{"platform": "youtube", "status": status, **entry}]}}


def test_answers_are_read_per_platform():
    live = parse_result(201, answer(platformPostUrl="https://youtube.com/shorts/abc"), "youtube")
    assert live == PostResult(POSTED, url="https://youtube.com/shorts/abc", post_ref="p1")
    assert parse_result(201, answer(status="processing", post_status="publishing"), "youtube").status == HELD

    failed = parse_result(207, {**answer(status="failed", post_status="failed", errorMessage="Channel suspended"),
                                "platformResults": [{"platform": "youtube", "status": "failed", "error": "x"}]}, "youtube")
    assert failed.status == FAILED and failed.error == "Channel suspended" and not failed.retry

    assert parse_result(207, {"post": {"_id": "p1", "status": "failed", "platforms": []},
                              "platformResults": [{"platform": "youtube", "status": "failed", "error": "Too long"}]},
                        "youtube").error == "Too long"
    busy = parse_result(429, {"error": "Rate limit exceeded. Please retry after 12 seconds."}, "youtube")
    assert busy.status == FAILED and busy.retry and "Rate limit" in busy.error
    assert parse_result(500, {}, "youtube").error == "Zernio answered with HTTP 500"


def test_a_duplicate_is_followed_up_not_posted_again():
    dup = parse_result(409, {"error": "Duplicate content", "details": {"existingPostId": "p9"}}, "youtube")
    assert dup == PostResult(HELD, post_ref="p9")
    racing = parse_result(409, {"error": "still processing", "code": "idempotency_conflict"}, "youtube")
    assert racing.status == FAILED and racing.retry


# The adapter against a stand-in for Zernio ----------------------------------------------
class Server:
    """Answers like Zernio and remembers every request."""

    def __init__(self, **overrides):
        self.calls: list[httpx.Request] = []
        self.overrides = overrides

    def poster(self) -> ZernioPoster:
        return ZernioPoster(KEY, client=httpx.Client(transport=httpx.MockTransport(self.handle)))

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        route = f"{req.method} {req.url.path}"
        if route in self.overrides:
            made = self.overrides[route]
            if isinstance(made, Exception):
                raise made
            return made
        if route == "GET /api/v1/accounts":
            return httpx.Response(200, json={"accounts": [
                {"_id": "yt1", "platform": "youtube", "username": "@example_account"},
                {"_id": "tt1", "platform": "tiktok", "displayName": "Argus Clips"},
                {"_id": "li1", "platform": "linkedin", "username": "someone"},
                {"_id": "ig1", "platform": "instagram", "username": "@old", "isActive": False},
            ]})
        if route == "POST /api/v1/media/presign":
            return httpx.Response(200, json={"uploadUrl": "https://storage.example/put/abc?sig=secret",
                                             "publicUrl": "https://media.example/abc.mp4", "expiresIn": 3600})
        if route == "PUT /put/abc":
            return httpx.Response(200)
        if route == "GET /api/v1/accounts/acc1/tiktok/creator-info":
            return httpx.Response(200, json={
                "creator": {"nickname": "argus", "canPostMore": True},
                "privacyLevels": [{"value": "PUBLIC_TO_EVERYONE", "label": "Everyone"}, {"value": "SELF_ONLY", "label": "Only me"}],
                "postingLimits": {"maxVideoDurationSec": 600, "interactionSettings": {
                    "allow_comment": {"enabled": True}, "allow_duet": {"enabled": False}, "allow_stitch": {"enabled": True}}},
            })
        if route == "POST /api/v1/posts":
            platform = json.loads(req.content)["platforms"][0]["platform"]
            return httpx.Response(201, json={"post": {"_id": "p1", "status": "published", "platforms": [
                {"platform": platform, "status": "published", "platformPostUrl": f"https://{platform}.example/v/1"}]}})
        if route == "GET /api/v1/posts/p1":
            return httpx.Response(200, json=answer(platformPostUrl="https://youtube.com/shorts/abc"))
        return httpx.Response(404, json={"error": "not found"})

    def routes(self) -> list[str]:
        return [f"{c.method} {c.url.path}" for c in self.calls]


def test_only_usable_accounts_are_listed():
    assert Server().poster().accounts() == [Account("yt1", "youtube", "@example_account"), Account("tt1", "tiktok", "Argus Clips")]


def test_a_bad_key_is_said_plainly():
    server = Server(**{"GET /api/v1/accounts": httpx.Response(401, json={"error": "nope"})})
    with pytest.raises(PostError, match="rejected the API key"):
        server.poster().accounts()
    with pytest.raises(PostError):
        ZernioPoster("")


def test_posting_a_short_uploads_then_publishes(tmp_path):
    server = Server()
    result = server.poster().post(request(tmp_path))
    assert result == PostResult(POSTED, url="https://youtube.example/v/1", post_ref="p1")
    assert server.routes() == ["POST /api/v1/media/presign", "PUT /put/abc", "POST /api/v1/posts"]
    presign, upload, publish = server.calls
    assert json.loads(presign.content) == {"filename": "argus-clip-7.mp4", "contentType": "video/mp4", "size": 18}
    assert upload.content == b"not really a video" and upload.headers["content-type"] == "video/mp4"
    assert "authorization" not in upload.headers  # the key goes to Zernio only, never to the storage host
    assert publish.headers["authorization"] == f"Bearer {KEY}"
    assert publish.headers["idempotency-key"] == "argus-clip-7-youtube-acc1"
    assert json.loads(publish.content)["mediaItems"][0]["url"] == "https://media.example/abc.mp4"


def test_tiktok_follows_what_the_account_allows(tmp_path):
    server = Server()
    result = server.poster().post(request(tmp_path, "tiktok", seen_by_owner=True))
    assert result.status == POSTED
    assert server.routes()[0] == "GET /api/v1/accounts/acc1/tiktok/creator-info"
    settings = json.loads(server.calls[-1].content)["tiktokSettings"]
    assert settings["privacy_level"] == "PUBLIC_TO_EVERYONE" and settings["allow_duet"] is False  # duet is off in the app
    assert settings["content_preview_confirmed"] is True and settings["express_consent_given"] is True


def test_tiktok_without_a_tap_never_reaches_the_network(tmp_path):
    server = Server()
    result = server.poster().post(request(tmp_path, "tiktok"))
    assert result.status == FAILED and "need your tap" in result.error and server.calls == []


def test_tiktok_stops_when_the_account_may_not_post_publicly(tmp_path):
    only_me = httpx.Response(200, json={"creator": {"canPostMore": True}, "privacyLevels": [{"value": "SELF_ONLY"}]})
    server = Server(**{"GET /api/v1/accounts/acc1/tiktok/creator-info": only_me})
    result = server.poster().post(request(tmp_path, "tiktok", seen_by_owner=True))
    assert result.status == FAILED and "does not allow public posts" in result.error and "SELF_ONLY" in result.error
    assert server.routes() == ["GET /api/v1/accounts/acc1/tiktok/creator-info"]  # nothing was uploaded

    full = httpx.Response(200, json={"creator": {"canPostMore": False}})
    server = Server(**{"GET /api/v1/accounts/acc1/tiktok/creator-info": full})
    assert server.poster().post(request(tmp_path, "tiktok", seen_by_owner=True)).retry


def test_a_slow_or_broken_service_fails_safely(tmp_path):
    slow = Server(**{"POST /api/v1/posts": httpx.ReadTimeout("slow")})
    result = slow.poster().post(request(tmp_path))
    assert result.status == FAILED and result.retry and "trying again is safe" in result.error

    refused = Server(**{"PUT /put/abc": httpx.Response(403)})
    with pytest.raises(PostError, match="upload was refused"):
        refused.poster().post(request(tmp_path))
    assert "sig=secret" not in str(pytest.raises(PostError, refused.poster().post, request(tmp_path)).value)

    down = Server(**{"POST /api/v1/media/presign": httpx.ConnectError("no route")})
    with pytest.raises(PostError, match="could not be reached"):
        down.poster().post(request(tmp_path))


def test_checking_on_a_post(tmp_path):
    assert Server().poster().check("p1", "youtube") == PostResult(POSTED, url="https://youtube.com/shorts/abc", post_ref="p1")
    assert Server().poster().check("gone", "youtube").status == FAILED


# The record of what went where ----------------------------------------------------------
class FakePoster:
    name = "fake"

    def __init__(self):
        self.listed = [Account("yt1", "youtube", "@example_account"), Account("ig1", "instagram", "@example_account"),
                       Account("tt1", "tiktok", "@example_account")]
        self.requests: list[PostRequest] = []
        self.results: dict[str, PostResult | Exception] = {}  # platform -> what the next post there returns
        self.checks: dict[str, PostResult] = {}

    def accounts(self):
        return list(self.listed)

    def post(self, req: PostRequest) -> PostResult:
        self.requests.append(req)
        result = self.results.get(req.platform)
        if isinstance(result, Exception):
            raise result
        return result or PostResult(POSTED, url=f"https://{req.platform}.example/{req.clip_id}", post_ref=f"z{len(self.requests)}")

    def check(self, post_ref: str, platform: str) -> PostResult:
        return self.checks.get(post_ref, PostResult(HELD, post_ref=post_ref))


def posting(tmp_path, channel=CAMPAIGN, *, paused=False):
    feed = FakeFeed()
    feed.paused = paused
    argus, db, clip = make(tmp_path, feed, channel)
    poster = FakePoster()
    argus.posting = Posting(db, poster, never_post=frozenset({channel.login} if channel.never_post else ()))
    argus.posting.connect()
    return argus, db, clip, feed, poster


def test_connecting_lists_accounts_and_what_a_clip_still_needs(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p = argus.posting
    assert p.connected and p.platforms() == ["youtube", "instagram", "tiktok"]
    assert p.describe() == "YouTube Shorts @example_account, Instagram Reels @example_account, TikTok @example_account"
    clip_id = clip("a")
    assert p.waiting(clip_id) == ["youtube", "instagram", "tiktok"]
    assert p.waiting(clip("rejected", state="rejected")) == [] and p.waiting(999) == []

    poster.listed = poster.listed[:1]  # two accounts were disconnected in Zernio
    p.connect()
    assert p.platforms() == ["youtube"] and p.waiting(clip_id) == ["youtube"]
    db.close()


def test_a_clip_goes_to_an_account_once(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    first = p.send(clip_id, "youtube", CAMPAIGN, mode="auto")
    assert first.status == POSTED and p.waiting(clip_id) == ["instagram", "tiktok"]
    assert p.links(clip_id) == {"youtube": f"https://youtube.example/{clip_id}"}
    again = p.send(clip_id, "youtube", CAMPAIGN, mode="tap")
    assert again.status == FAILED and "already posted" in again.error and len(poster.requests) == 1

    sent = poster.requests[0]
    assert sent.title == "He drove off the bridge" and sent.account_ref == "yt1" and not sent.seen_by_owner
    assert sent.caption == "the timing\n@streamer on Twitch\n#exampletag"
    db.close()


def test_a_failed_post_can_be_tried_again(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    poster.results["youtube"] = PostError("Zernio could not be reached (ConnectError)")
    failed = p.send(clip_id, "youtube", CAMPAIGN, mode="auto")
    assert failed.status == FAILED and failed.retry and "youtube" in p.waiting(clip_id)
    poster.results["youtube"] = RuntimeError("boom")  # even a bug must not leave the post marked as on its way
    assert p.send(clip_id, "youtube", CAMPAIGN, mode="auto").status == FAILED
    del poster.results["youtube"]
    assert p.send(clip_id, "youtube", CAMPAIGN, mode="tap").status == POSTED
    assert [r["status"] for r in db.posts_for_clip(clip_id)] == ["posted"]  # one row, however many attempts
    db.close()


def test_tiktok_through_the_record_also_needs_the_tap(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    refused = p.send(clip_id, "tiktok", CAMPAIGN, mode="auto")
    assert refused.status == FAILED and "need your tap" in refused.error
    assert poster.requests == [] and db.posts_for_clip(clip_id) == []  # nothing was sent or recorded
    assert p.send(clip_id, "tiktok", CAMPAIGN, mode="tap", seen_by_owner=True).status == POSTED
    assert poster.requests[0].seen_by_owner
    db.close()


def test_what_cannot_be_posted(tmp_path):
    test_channel = ChannelCfg(login="streamer", basis="none", never_post=True)
    argus, db, clip, feed, poster = posting(tmp_path, test_channel)
    p, clip_id = argus.posting, clip("a")
    assert p.waiting(clip_id) == []  # so the feed shows no post buttons for it
    assert "never_post" in p.send(clip_id, "youtube", test_channel, mode="tap", seen_by_owner=True).error
    assert poster.requests == []
    db.close()


def test_clips_without_a_review_or_a_file_are_not_posted(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p = argus.posting
    no_title = dataclasses.replace(PASSED, hook_title="", caption="")
    assert "without the AI review" in p.send(clip("bare", review=no_title), "youtube", CAMPAIGN, mode="tap").error
    assert "without the AI review" in p.send(clip("none", review=None), "youtube", CAMPAIGN, mode="tap").error
    assert "missing" in p.send(clip("gone", file=False), "youtube", CAMPAIGN, mode="tap").error
    assert "not ready" in p.send(clip("skipped", state="skipped"), "youtube", CAMPAIGN, mode="tap").error
    assert poster.requests == []
    db.close()


def test_a_post_that_was_not_live_yet_is_followed_up(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    poster.results["youtube"] = PostResult(HELD, post_ref="z9")
    assert p.send(clip_id, "youtube", CAMPAIGN, mode="auto").status == HELD
    assert "youtube" not in p.waiting(clip_id)  # held is not asked for again
    (held,) = db.held_posts()
    assert p.recheck(held).status == HELD
    poster.checks["z9"] = PostResult(POSTED, url="https://youtube.com/shorts/late", post_ref="z9")
    assert p.recheck(held).url == "https://youtube.com/shorts/late"
    assert p.links(clip_id) == {"youtube": "https://youtube.com/shorts/late"} and db.held_posts() == []
    db.close()


def test_a_live_post_is_never_unposted_by_a_later_check(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    poster.results["youtube"] = PostResult(POSTED, post_ref="z5")  # live, but the link has not come back yet
    p.send(clip_id, "youtube", CAMPAIGN, mode="auto")
    (no_link,) = db.held_posts()
    poster.checks["z5"] = PostResult(FAILED, post_ref="z5", error="Zernio no longer has this post")
    assert p.recheck(no_link).status == POSTED
    assert db.posts_for_clip(clip_id)[0]["status"] == "posted" and "youtube" not in p.waiting(clip_id)
    db.close()


def test_posts_cut_off_by_a_stop_can_be_sent_again(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    account = p.account_for("youtube")
    assert db.start_post(clip_id, account["id"], "auto") is not None  # Argus stopped before the answer came
    assert db.start_post(clip_id, account["id"], "auto") is None
    p.connect()  # the next start
    assert "youtube" in p.waiting(clip_id) and db.start_post(clip_id, account["id"], "tap") is not None
    db.close()


def test_post_text_and_the_campaign_label():
    assert post_text(PASSED, CAMPAIGN) == ("He drove off the bridge", "the timing\n@streamer on Twitch\n#exampletag", ("exampletag",))
    paid = dataclasses.replace(CAMPAIGN, disclosure="Ad", handle="")
    assert post_text(PASSED, paid)[1].splitlines() == ["the timing", "@streamer on Twitch", "#exampletag #ad"]


# The gates ------------------------------------------------------------------------------
def test_never_post_and_auto_post_cannot_both_be_set(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[[channels]]\nlogin = "x"\nnever_post = true\nauto_post = true\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="never_post and auto_post"):
        load_config(path, resolve_tools=False)
    blocked = clip_gate(channel=ChannelCfg(login="x", never_post=True), review=PASSED, reviewed=True, cfg=ReviewCfg())
    assert not blocked.auto and "never_post" in blocked.reasons[0]


def test_held_posts_count_towards_an_accounts_caps(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    p, clip_id = argus.posting, clip("a")
    poster.results["youtube"] = PostResult(HELD, post_ref="z1")
    p.send(clip_id, "youtube", CAMPAIGN, mode="auto")
    assert not account_gate(db, p.account_for("youtube")["id"], "youtube").auto
    assert account_gate(db, p.account_for("instagram")["id"], "instagram").auto
    db.close()


# From a finished clip to posts, and the buttons -----------------------------------------
def labels(rows) -> list[list[str]]:
    return [[b.label for b in row] for row in rows]


def test_a_passing_clip_posts_by_itself_everywhere_but_tiktok(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    clip_id = clip("a")
    asyncio.run(argus._auto_post(clip_id, CAMPAIGN, PASSED, True))
    assert sorted(r.platform for r in poster.requests) == ["instagram", "youtube"]
    assert not any(r.seen_by_owner for r in poster.requests)
    assert f"Clip {clip_id} is live on YouTube Shorts: https://youtube.example/{clip_id}" in feed.texts[0]
    assert "Paid campaign: Example Campaign. Submit this link there now." in feed.texts[0]
    assert argus.posting.waiting(clip_id) == ["tiktok"]
    db.close()


@pytest.mark.parametrize("change", ["paused", "no permission", "low confidence", "flagged", "not reviewed", "feed down"])
def test_nothing_posts_by_itself_unless_every_rule_passes(tmp_path, change):
    channel = ChannelCfg(login="streamer", basis="none") if change == "no permission" else CAMPAIGN
    argus, db, clip, feed, poster = posting(tmp_path, channel, paused=change == "paused")
    review = {"low confidence": dataclasses.replace(PASSED, confidence=0.6),
              "flagged": dataclasses.replace(PASSED, flags=("music",))}.get(change, PASSED)
    if change == "feed down":
        feed.ready = False
    asyncio.run(argus._auto_post(clip("a", review=review), channel, review, change != "not reviewed"))
    assert poster.requests == []
    db.close()


def test_the_second_clip_in_twenty_minutes_waits_its_turn_and_then_posts(tmp_path):
    # Clips are expected to post by themselves. Before, the second clip was held back for
    # a tap and never went out with nobody looking.
    argus, db, clip, feed, poster = posting(tmp_path)
    first, second = clip("a"), clip("b")

    def said():
        return [t for t in feed.texts if "in line to post by itself" in t]

    async def scenario():
        # Two clips finishing together must not both slip past the gap between an account's posts.
        await asyncio.gather(argus._auto_post(first, CAMPAIGN, PASSED, True), argus._auto_post(second, CAMPAIGN, PASSED, True))
        assert sorted((r.clip_id, r.platform) for r in poster.requests) == [(first, "instagram"), (first, "youtube")]
        assert said() == [f"Clip {second} is in line to post by itself in about 20 minutes: an account posts at most "
                          "once every 20 minutes, and the best clip waiting goes first."]
        assert not any("held back" in t for t in feed.texts)

        await argus._auto_post_later(0, second, CAMPAIGN, PASSED, True, None)  # asked again too early: it waits on
        assert len(poster.requests) == 2 and len(said()) == 1  # ...and is not announced a second time

        db.execute("UPDATE posts SET posted_at = posted_at - 21 * 60")  # the 20 minutes pass
        await argus._auto_post_later(0, second, CAMPAIGN, PASSED, True, None)
        assert sorted((r.clip_id, r.platform) for r in poster.requests)[2:] == [(second, "instagram"), (second, "youtube")]
        assert not any(r.seen_by_owner for r in poster.requests)

        db.execute("UPDATE posts SET posted_at = posted_at - 21 * 60")
        await argus._auto_post_later(0, second, CAMPAIGN, PASSED, True, None)  # a clip goes to an account once
        assert len(poster.requests) == 4

    asyncio.run(scenario())
    assert argus.posting.waiting(second) == ["tiktok"]  # TikTok still waits for a tap
    db.close()


@pytest.mark.parametrize("change", ["skipped", "paused", "nearly two hours old"])
def test_a_waiting_clip_is_checked_again_before_it_posts(tmp_path, change):
    argus, db, clip, feed, poster = posting(tmp_path)
    first, second = clip("a"), clip("b", hours_ago=1.9 if change == "nearly two hours old" else 1.0)

    async def scenario():
        await argus._auto_post(first, CAMPAIGN, PASSED, True)
        await argus._auto_post(second, CAMPAIGN, PASSED, True)
        if change == "nearly two hours old":  # stale by the time its turn would come: back to waiting for a tap
            held_back = next(t for t in feed.texts if "held back" in t)
            assert f"Clip {second}" in held_back and "less than 20 minutes ago" in held_back and "Tap Approve" in held_back
            assert not any("in line to post by itself" in t for t in feed.texts)
            return
        if change == "skipped":
            db.update_clip(second, state="skipped")
        else:
            feed.paused = True
        db.execute("UPDATE posts SET posted_at = posted_at - 21 * 60")
        await argus._auto_post_later(0, second, CAMPAIGN, PASSED, True, None)

    asyncio.run(scenario())
    assert {r.clip_id for r in poster.requests} == {first}
    db.close()


def test_a_muted_streamer_stops_posting_by_itself_until_unmuted(tmp_path):
    # For the day a takedown arrives while the owner is away from the PC: one streamer off, from their phone.
    argus, db, clip, feed, poster = posting(tmp_path)
    argus.cfg.data_root = tmp_path
    first, second = clip("a"), clip("b")
    assert "no streamer called nobody" in argus.mute("nobody") and "On the list: streamer" in argus.mute("nobody")
    assert "Muted now: nobody." in argus.mute("")

    assert argus.mute("@Streamer", "takedown  from their agency").startswith("streamer is muted. Its clips will not post")
    asyncio.run(argus._auto_post(first, CAMPAIGN, PASSED, True))
    assert poster.requests == []  # nothing goes out by itself
    assert "already muted" in argus.mute("streamer") and "Muted now: streamer (since " in argus.mute("")
    assert argus.posting.send(first, "youtube", CAMPAIGN, mode="tap", seen_by_owner=True).status == POSTED  # a tap still works
    blocked = clip_gate(channel=CAMPAIGN, review=PASSED, reviewed=True, cfg=ReviewCfg(), muted=True)
    assert blocked.reasons == ("streamer is muted: you switched its auto-posting off with /mute",)

    assert argus.mute("streamer", on=False) == "streamer is unmuted. Its passing clips post by themselves again."
    assert argus.mute("streamer", on=False) == "streamer is not muted."
    db.execute("UPDATE posts SET posted_at = posted_at - 3600")
    asyncio.run(argus._auto_post(second, CAMPAIGN, PASSED, True))
    assert sorted((r.clip_id, r.platform) for r in poster.requests if r.clip_id == second) == [(second, "instagram"), (second, "youtube")]

    record = (tmp_path / "takedowns.md").read_text(encoding="utf-8").splitlines()
    assert len(record) == 2 and record[0].endswith("streamer muted from Telegram. Reason: takedown from their agency")
    assert record[1].endswith("streamer unmuted from Telegram.")
    db.close()


def test_the_gap_between_posts_comes_from_the_settings(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    argus.cfg.posting = PostingCfg(min_gap_minutes=10)  # launch days, the owner's choice
    first, second, third = clip("a"), clip("b"), clip("c")

    async def scenario():
        await argus._auto_post(first, CAMPAIGN, PASSED, True)
        await argus._auto_post(second, CAMPAIGN, PASSED, True)
        assert f"Clip {second} is in line to post by itself in about 10 minutes: an account posts at most once every 10 minutes, and the best clip waiting goes first." in feed.texts
        db.execute("UPDATE posts SET posted_at = posted_at - 11 * 60")  # 11 minutes on: enough now, not under the usual 20
        await argus._auto_post(third, CAMPAIGN, PASSED, True)

    asyncio.run(scenario())
    assert {r.clip_id for r in poster.requests} == {first, third}
    db.close()


def test_the_daily_limit_comes_from_the_settings(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    account = argus.posting.account_for("youtube")["id"]
    for hours in range(1, 10):  # nine posts in the last day, by hand or by themselves
        db.execute("INSERT INTO posts (clip_id, account_id, status, posted_at) VALUES (?, ?, 'posted', ?)",
                   (clip(f"old{hours}"), account, time.time() - hours * 3600))
    held, free = clip("held"), clip("free")

    async def scenario():
        await argus._auto_post(held, CAMPAIGN, PASSED, True)  # the usual limit of 8
        argus.cfg.posting = PostingCfg(daily_cap=25)  # launch days, at the owner's request
        await argus._auto_post(free, CAMPAIGN, PASSED, True)

    asyncio.run(scenario())
    assert [(r.clip_id, r.platform) for r in poster.requests if r.platform == "youtube"] == [(free, "youtube")]
    held_back = next(t for t in feed.texts if "held back" in t)
    assert f"Clip {held}" in held_back and "limit of 8 posts in 24 hours" in held_back
    db.close()


def test_buttons_follow_what_is_left_to_do(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    clip_id = clip("a")
    assert labels(argus._buttons(clip_id)) == [
        ["YouTube", "Instagram", "TikTok"], ["Post to all"], ["Skip"], ["Good clip", "Missed the moment"]]

    async def taps():
        said = await argus._telegram_action("post", clip_id, "instagram")
        await asyncio.gather(*argus._jobs)
        assert said == "Instagram: now. Links follow here."
        assert labels(argus._buttons(clip_id)) == [["YouTube", "TikTok"], ["Post to all"], ["Skip"],
                                                   ["Good clip", "Missed the moment"]]
        await argus._telegram_action("good", clip_id, "")
        said = await argus._telegram_action("approve", clip_id, "")
        await asyncio.gather(*argus._jobs)
        assert said == "YouTube: now; TikTok: now. Links follow here."  # different accounts: together
        assert argus._buttons(clip_id) == []
        assert await argus._telegram_action("approve", clip_id, "") == "Nothing left to post for this clip."

    asyncio.run(taps())
    tiktok = next(r for r in poster.requests if r.platform == "tiktok")
    assert tiktok.seen_by_owner and len(poster.requests) == 3
    assert all(r.seen_by_owner for r in poster.requests)  # every one of these was a tap
    db.close()


def test_a_skipped_clip_loses_its_buttons_and_cannot_be_posted(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    clip_id = clip("a")

    async def taps():
        assert await argus._telegram_action("skip", clip_id, "") == "Skipped. It will not be posted."
        assert argus._buttons(clip_id) == []
        assert await argus._telegram_action("post", clip_id, "tiktok") == "Nothing left to post for this clip."

    asyncio.run(taps())
    assert poster.requests == []
    db.close()


def test_without_a_posting_service_only_the_rating_buttons_show(tmp_path):
    argus, db, clip = make(tmp_path, FakeFeed())
    clip_id = clip("a")
    assert labels(argus._buttons(clip_id)) == [["Good clip", "Missed the moment"]]

    async def tap():
        return await argus._telegram_action("approve", clip_id, "")

    assert "not connected yet" in asyncio.run(tap())
    db.close()


def test_the_morning_digest_lists_yesterdays_real_posts(tmp_path):
    import time

    argus, db, clip, feed, poster = posting(tmp_path)
    clip_id = clip("a")
    argus.posting.send(clip_id, "youtube", CAMPAIGN, mode="auto")
    poster.results["instagram"] = PostResult(FAILED, error="x")
    argus.posting.send(clip_id, "instagram", CAMPAIGN, mode="auto")
    posts = db.posts_between(time.time() - 60, time.time() + 60)
    assert posts == [{"url": f"https://youtube.example/{clip_id}", "platform": "youtube", "channel": "streamer",
                      "campaign": "Example Campaign", "title": ""}]
    db.close()
