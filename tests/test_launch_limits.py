"""Launch limits: one post an hour, best clip first,
a platform that says "wait" is left alone, TikTok's queue is seen, and captions survive Groq running out."""

import asyncio
import dataclasses
import time

import pytest
from test_feed import PASSED
from test_post import CAMPAIGN, posting

from argus.config import PostingCfg, ReviewCfg
from argus.gate import closed_for, next_slot
from argus.logs import MASK, redact
from argus.post.base import FAILED, HELD, POSTED, PostResult
from argus.post.zernio import parse_result
from argus.pipeline.stt import FallbackTranscriber, Transcript, TranscriptionError


def test_the_wait_a_platform_asks_for_is_read_from_its_refusal():
    assert closed_for("This account is temporarily rate-limited. Please wait 23h 27m before posting again.") == 23 * 3600 + 27 * 60
    assert closed_for("temporarily rate-limited. Please wait 45m") == 45 * 60
    assert closed_for("This account is temporarily rate-limited.") == 3600
    assert closed_for("You have reached your daily YouTube upload limit. Please try again tomorrow.") == 6 * 3600
    assert closed_for("the upload was refused (HTTP 500)") == 0 and closed_for("") == 0


def test_tiktoks_next_place_is_worked_out_from_its_fifteen_a_day():
    now = 100_000.0
    assert next_slot([now - 3600] * 14, 0, now) == now  # room for one more
    live = [now - 80_000 + i * 100 for i in range(15)]
    assert next_slot(live, 0, now) == live[0] + 86400  # the oldest leaves the day
    assert next_slot(live, 2, now) == live[2] + 86400  # two already queued ahead of it


def test_a_post_in_a_platforms_queue_is_recognised():
    notice = ("TikTok allows 15 video posts per account per day through the Business API. This post is queued and "
              "will publish automatically after 2026-11-18T18:22:05.186Z.")
    answer = {"post": {"_id": "z9", "status": "publishing",
                       "platforms": [{"platform": "tiktok", "status": "pending", "errorMessage": notice}]}}
    result = parse_result(200, answer, "tiktok")
    assert result.status == HELD and result.queued
    answer["post"]["platforms"][0]["errorMessage"] = ""
    assert not parse_result(200, answer, "tiktok").queued


def test_a_platform_that_says_wait_is_sent_nothing_until_then(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    first, second = clip("a"), clip("b")
    poster.results["youtube"] = PostResult(FAILED, error="This account is temporarily rate-limited. Please wait 23h 27m before posting again.")
    asyncio.run(argus._auto_post(first, CAMPAIGN, PASSED, True))
    assert argus.posting.closed_until("youtube") > time.time() + 23 * 3600
    closing = [t for t in feed.texts if "is closed until" in t]
    assert len(closing) == 1 and "YouTube Shorts is closed until" in closing[0]

    db.execute("UPDATE posts SET posted_at = posted_at - 3 * 3600")
    asyncio.run(argus._auto_post(second, CAMPAIGN, PASSED, True))
    assert [(r.clip_id, r.platform) for r in poster.requests if r.clip_id == second] == [(second, "instagram")]
    tapped = argus.posting.send(second, "youtube", CAMPAIGN, mode="tap", seen_by_owner=True)
    assert tapped.status == FAILED and "Nothing was sent" in tapped.error
    assert len([r for r in poster.requests if r.platform == "youtube"]) == 1  # only the first ever reached it
    db.close()


def test_the_best_clip_waiting_takes_the_next_turn(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    argus.cfg.posting = PostingCfg(min_gap_minutes=60)
    argus.cfg.review = ReviewCfg(auto_post_min_score=7, auto_post_confidence=0.5)
    seven = dataclasses.replace(PASSED, score=7)
    first, weaker, better = clip("a", hours_ago=0.1), clip("b", review=seven, hours_ago=0.1), clip("c", hours_ago=0.1)

    async def scenario():
        await argus._auto_post(first, CAMPAIGN, PASSED, True)
        await argus._auto_post(weaker, CAMPAIGN, seven, True)
        await argus._auto_post(better, CAMPAIGN, PASSED, True)
        assert set(argus._auto_waiting) == {weaker, better}
        db.execute("UPDATE posts SET posted_at = posted_at - 61 * 60")  # the hour passes
        await argus._auto_post_later(0, weaker, CAMPAIGN, seven, True, None)  # the weaker asks first...
        assert not any(r.clip_id == weaker for r in poster.requests)  # ...and lets the better one go
        await argus._auto_post_later(0, better, CAMPAIGN, PASSED, True, None)
        assert sorted(r.platform for r in poster.requests if r.clip_id == better) == ["instagram", "youtube"]
        await argus._auto_post_later(0, weaker, CAMPAIGN, seven, True, None)
        assert not any(r.clip_id == weaker for r in poster.requests)  # the new hour has only just begun

    asyncio.run(scenario())
    for job in list(argus._jobs):
        job.cancel()
    db.close()


def test_a_cap_can_be_set_for_one_platform():
    cfg = PostingCfg(daily_cap=40, platform_caps={"youtube": 8})
    assert cfg.cap_for("youtube") == 8 and cfg.cap_for("instagram") == 40


def test_a_queued_tiktok_post_is_never_written_off_and_takes_its_live_time(tmp_path):
    argus, db, clip, feed, poster = posting(tmp_path)
    clip_id = clip("a")
    poster.results["tiktok"] = PostResult(HELD, post_ref="z1", queued=True)
    argus.posting.send(clip_id, "tiktok", CAMPAIGN, mode="tap", seen_by_owner=True)
    db.execute("UPDATE posts SET posted_at = posted_at - 5 * 3600")
    poster.checks["z1"] = PostResult(HELD, post_ref="z1", queued=True)

    async def one_round():
        import argus.app as app_module

        real = app_module.POST_CHECK_EVERY
        app_module.POST_CHECK_EVERY = 0
        task = asyncio.ensure_future(argus._post_watch())
        await asyncio.sleep(0.05)
        task.cancel()
        app_module.POST_CHECK_EVERY = real

    asyncio.run(one_round())
    assert db.posts_for_clip(clip_id)[0]["status"] == "held"
    poster.checks["z1"] = PostResult(POSTED, url="https://tiktok.example/1", post_ref="z1")
    asyncio.run(one_round())
    row = db.posts_for_clip(clip_id)[0]
    assert row["status"] == "posted" and row["posted_at"] > time.time() - 60  # counted from when it went live
    db.close()


def test_a_tap_on_a_full_tiktok_waits_in_argus_queue_not_tiktoks(tmp_path):
    # Every tap waits its account's turn, TikTok's 15 a day included.
    argus, db, clip, feed, poster = posting(tmp_path)
    clip_id = clip("a")
    account = argus.posting.account_for("tiktok")["id"]
    for i in range(15):
        db.execute("INSERT INTO posts (clip_id, account_id, mode, status, posted_at) VALUES (?, ?, 'tap', 'posted', ?)",
                   (clip(f"old{i}"), account, time.time() - 3600))

    async def tap():
        answer = await argus._telegram_action("post", clip_id, "tiktok")
        await asyncio.gather(*argus._jobs)
        return answer

    answer = asyncio.run(tap())
    assert answer.startswith("TikTok: next turn about") and len(answer) <= 190
    assert poster.requests == [] and [r["clip_id"] for r in db.queued("tiktok")] == [clip_id]
    db.close()


class Refusing:
    def __init__(self, status_code=429):
        self.calls = 0
        self.status_code = status_code

    def transcribe(self, audio, **kw):
        self.calls += 1
        error = Exception("Rate limit reached")
        error.status_code = self.status_code
        raise error


class Answering:
    def __init__(self):
        self.calls = 0

    def transcribe(self, audio, **kw):
        self.calls += 1
        return Transcript(words=(), text="hi", language="en")


def test_captions_come_from_the_paid_service_when_groq_runs_out():
    groq, paid, clock = Refusing(), Answering(), [0.0]
    stt = FallbackTranscriber(groq, lambda: paid, clock=lambda: clock[0])
    assert stt.transcribe("a.flac").text == "hi" and (groq.calls, paid.calls) == (1, 1)
    stt.transcribe("a.flac")
    assert (groq.calls, paid.calls) == (1, 2)  # Groq is left alone for a while
    clock[0] = 16 * 60.0
    stt.transcribe("a.flac")
    assert groq.calls == 2  # and asked again later


def test_without_a_paid_key_groqs_refusal_stands():
    groq = Refusing()
    stt = FallbackTranscriber(groq, lambda: None)
    with pytest.raises(Exception, match="Rate limit"):
        stt.transcribe("a.flac")
    with pytest.raises(TranscriptionError, match="OPENAI_API_KEY"):
        stt.transcribe("a.flac")  # resting Groq, nothing else to try


def test_openai_keys_are_masked_in_the_log():
    key = "sk-proj-" + "d" * 40
    assert key not in redact(f"key {key}") and MASK in redact(f"key {key}")
