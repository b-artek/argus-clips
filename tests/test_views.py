"""View counts: when each post is read, what is kept, and how it is shown."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from argus import app as app_module
from argus import views
from argus.app import Argus
from argus.config import ChannelCfg
from argus.db import Database
from argus.events import Moment
from argus.post.base import Metrics, PostError
from argus.post.zernio import ZernioPoster
from argus.posting import Posting
from argus.views import by_clip, mark_due, report_text, top_text

NOW = 1_800_000_000.0


def test_a_reading_is_due_once_a_post_passes_each_age():
    assert mark_due(0.5, None) is None  # too new to be worth asking about
    assert mark_due(1.2, None) == 1
    assert mark_due(2.9, 1) is None  # already read at 1 hour, 3 not reached
    assert mark_due(3.0, 1) == 3
    assert mark_due(30.0, 12) == 24
    assert mark_due(80.0, 72) is None and mark_due(500.0, 72) is None  # the last reading is at 72 hours


def test_a_post_found_late_gets_one_reading_not_one_for_each_it_missed():
    assert mark_due(23.0, None) == 12  # posted before this existed: one reading, filed under the mark it has passed
    assert mark_due(23.5, 12) is None
    assert mark_due(24.1, 12) == 24


def database(tmp_path):
    db = Database(tmp_path / "v.sqlite3")
    ids = db.sync_channels([ChannelCfg(login="example_three"), ChannelCfg(login="example_streamer")])
    for platform, ref in (("tiktok", "tt"), ("youtube", "yt"), ("instagram", "ig")):
        db.execute("INSERT INTO accounts (platform, handle, provider, provider_ref) VALUES (?, '@argus', 'fake', ?)", (platform, ref))
    accounts = {r["platform"]: r["id"] for r in db.query("SELECT id, platform FROM accounts")}

    def clip(login: str, title: str, *, score: int = 7, length: float = 40.0) -> int:
        moment_id = db.add_moment(ids[f"twitch:{login}"], Moment(login, 1, 2, 3, 5.0, 20.0, 4.0, 12))
        clip_id = db.add_clip(moment_id, start_ts=0, end_ts=1, raw_path="raw.ts")
        db.update_clip(clip_id, state="rendered", hook_title=title, layout="stack",
                       review={"score": score, "start_s": 5.0, "end_s": 5.0 + length, "hook_title": title})
        return clip_id

    def post(clip_id: int, platform: str, *, hours_ago: float, ref: str | None = "auto", mode: str = "auto",
             status: str = "posted") -> int:
        cur = db.execute(
            "INSERT INTO posts (clip_id, account_id, mode, status, provider_post_id, url, posted_at) VALUES (?, ?, ?, ?, ?, 'u', ?)",
            (clip_id, accounts[platform], mode, status, f"z-{clip_id}-{platform}" if ref == "auto" else ref,
             NOW - hours_ago * 3600))
        return cur.lastrowid

    return db, clip, post


def test_only_live_posts_with_a_reference_are_measured_and_the_newest_reading_is_shown(tmp_path):
    db, clip, post = database(tmp_path)
    a = clip("example_three", "Example Streamer Three breaks his PC")
    live = post(a, "tiktok", hours_ago=5)
    post(a, "youtube", hours_ago=5, status="failed")
    post(a, "instagram", hours_ago=5, ref=None)  # the service never gave it an id
    post(clip("example_three", "test card"), "youtube", hours_ago=5, mode="test")  # a private test upload
    post(clip("example_three", "last week"), "tiktok", hours_ago=200)  # too old to ask about
    wanted = db.posts_to_measure(NOW - views.WATCH_FOR_H * 3600)
    assert [(r["id"], r["platform"], r["last_mark"]) for r in wanted] == [(live, "tiktok", None)]

    db.add_post_metrics(live, mark_h=1, age_h=1.1, views=40, likes=1, comments=0, shares=0, saves=0, read_at=NOW - 4 * 3600)
    db.add_post_metrics(live, mark_h=3, age_h=3.2, views=900, likes=30, comments=2, shares=4, saves=1, read_at=NOW - 2 * 3600)
    assert db.posts_to_measure(NOW - 96 * 3600)[0]["last_mark"] == 3
    (row,) = db.post_views(NOW - 72 * 3600)
    assert (row["views"], row["likes"], row["channel"], row["title"]) == (900, 30, "example_three", "Example Streamer Three breaks his PC")
    db.close()


class Numbers:
    """Stands in for the posting service: what it holds for each post, and what it was asked."""

    name = "fake"

    def __init__(self, held: dict):
        self.held, self.asked = held, []

    def metrics(self, post_ref: str):
        self.asked.append(post_ref)
        answer = self.held.get(post_ref)
        if isinstance(answer, Exception):
            raise answer
        return answer


def running(db, poster) -> Argus:
    argus = Argus.__new__(Argus)
    argus.db, argus.posting = db, Posting(db, poster)
    argus.posting.connected = True
    return argus


def test_the_running_program_takes_each_reading_once(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "VIEWS_PACE_S", 0)
    monkeypatch.setattr(time, "time", lambda: NOW)
    db, clip, post = database(tmp_path)
    a = clip("example_three", "Example Streamer Three breaks his PC")
    old, new, fresh = post(a, "tiktok", hours_ago=13), post(a, "youtube", hours_ago=1.5), post(a, "instagram", hours_ago=0.4)
    poster = Numbers({f"z-{a}-tiktok": Metrics(views=1940, likes=108, shares=9, saves=5), f"z-{a}-youtube": None})
    argus = running(db, poster)

    assert asyncio.run(argus._read_views()) == 1
    assert poster.asked == [f"z-{a}-tiktok", f"z-{a}-youtube"]  # the 24-minute-old post is not asked about yet
    stored = db.query("SELECT post_id, mark_h, views, likes, shares, saves, round(age_h) AS age FROM post_metrics")
    assert [tuple(r) for r in stored] == [(old, 12, 1940, 108, 9, 5, 13.0)]

    poster.held[f"z-{a}-youtube"] = Metrics(views=7)  # the service has fetched it by the next round
    assert asyncio.run(argus._read_views()) == 1
    assert poster.asked[2:] == [f"z-{a}-youtube"]  # the TikTok post has its 12-hour reading and is left alone
    assert asyncio.run(argus._read_views()) == 0
    assert "1,947" in argus.top_text() and fresh not in [r["post_id"] for r in db.query("SELECT post_id FROM post_metrics")]
    assert new in [r["post_id"] for r in db.query("SELECT post_id FROM post_metrics")]
    db.close()


def test_a_service_that_cannot_answer_stops_the_round_and_nothing_is_stored(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(app_module, "VIEWS_PACE_S", 0)
    monkeypatch.setattr(time, "time", lambda: NOW)
    db, clip, post = database(tmp_path)
    a = clip("example_three", "x")
    post(a, "tiktok", hours_ago=2)
    post(a, "youtube", hours_ago=2)
    poster = Numbers({f"z-{a}-tiktok": PostError("Analytics access required")})
    assert asyncio.run(running(db, poster)._read_views()) == 0
    assert poster.asked == [f"z-{a}-tiktok"]  # it does not hammer on with the next post
    assert db.query("SELECT 1 FROM post_metrics") == [] and "view counts could not be read" in caplog.text
    db.close()


def rows_for_report(tmp_path):
    db, clip, post = database(tmp_path)
    a = clip("example_three", "Example Streamer Three breaks his <PC>", score=7, length=72)
    b = clip("example_streamer", "Three bikes in one steel ball", score=8, length=28)
    numbers = {(a, "tiktok"): 1940, (a, "youtube"): 907, (a, "instagram"): 137, (b, "tiktok"): 657, (b, "youtube"): 1206}
    for (clip_id, platform), seen in numbers.items():
        post_id = post(clip_id, platform, hours_ago=23)
        db.add_post_metrics(post_id, mark_h=12, age_h=23, views=seen, likes=10, comments=0, shares=1, saves=0, read_at=NOW)
    db.execute("INSERT INTO campaigns (name) VALUES ('Example Pool (Example Agency)')")
    db.execute("UPDATE channels SET campaign_id = (SELECT id FROM campaigns) WHERE login = 'example_streamer'")
    rows = db.post_views(NOW - 72 * 3600)
    db.close()
    return rows, a, b


def test_top_lists_the_best_clips_and_where_the_views_are(tmp_path):
    rows, a, b = rows_for_report(tmp_path)
    clips = by_clip(rows, now=NOW)
    assert [(c["clip_id"], c["total"], c["length_s"], c["score"]) for c in clips] == [(a, 2984, 72, 7), (b, 1863, 28, 8)]
    text = top_text(rows, now=NOW)
    assert text.startswith("<b>Views so far: 4,847</b> on 2 clip(s)")
    assert "YouTube Shorts 2,113 · Instagram Reels 137 · TikTok 2,597" in text
    assert "1. <b>Example Streamer Three breaks his &lt;PC&gt;</b> (example_three)" in text  # a title cannot break the message
    assert "2,984 views: YouTube 907, Instagram 137, TikTok 1,940 · 30 likes · 23 h old" in text
    assert top_text([], now=NOW).startswith("No view counts yet")


def test_the_report_groups_by_streamer_score_length_and_campaign(tmp_path):
    rows, a, b = rows_for_report(tmp_path)
    text = report_text(rows, pools={"Example Pool (Example Agency)": 1_000_000}, now=NOW)
    lines = text.splitlines()
    assert any(line.split()[:2] == [str(a), "example_three"] and " 2984" in line for line in lines)
    assert any(line.startswith("score 8") and "1,863" in line for line in lines)
    assert any(line.startswith("under 30 s") for line in lines) and any(line.startswith("60 s and over") for line in lines)
    assert any(line.startswith("Example Pool (Example Agency)") and "1,863" in line and "1,000,000 (0.2% of the way)" in line for line in lines)
    assert "proves nothing" in lines[-1]  # two clips are not a finding, and the report says so
    assert report_text([]) == "No view counts on record yet."


def served(answers: dict):
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        status, body = answers[request.url.params["postId"]]
        return httpx.Response(status, json=body)

    return ZernioPoster("sk_" + "a" * 64, client=httpx.Client(transport=httpx.MockTransport(handle))), calls


def test_zernios_answers_are_read_as_numbers_or_not_yet():
    poster, calls = served({
        "ready": (200, {"syncStatus": "synced", "analytics": {"views": 1940, "likes": 108, "comments": 0, "shares": 9,
                                                              "saves": 5, "reach": 0, "follows": None}}),
        "pending": (202, {"syncStatus": "pending", "analytics": {"views": 0}}),
        "odd": (200, {"analytics": {"views": "many", "likes": -3, "shares": True}}),
        "no-access": (402, {"error": "Analytics access required"}),
    })
    assert poster.metrics("ready") == Metrics(views=1940, likes=108, comments=0, shares=9, saves=5)
    assert poster.metrics("pending") is None  # still being fetched: ask again later
    assert poster.metrics("odd") == Metrics()  # anything that is not a count is left at nought
    with pytest.raises(PostError, match="Analytics access required"):
        poster.metrics("no-access")
    assert calls[0].url.path.endswith("/analytics") and calls[0].headers["authorization"].startswith("Bearer ")
    assert json.loads(json.dumps(calls[0].url.params.get("postId"))) == "ready"
