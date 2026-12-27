"""Getting finished clips to the owner's Telegram chat, including the ones they missed."""

import asyncio
import logging
import time
from collections import Counter
from types import SimpleNamespace

from argus.app import CATCH_UP_CLIPS, FEED_TRIES, Argus
from argus.config import ChannelCfg, PostingCfg, ReviewCfg
from argus.db import Database
from argus.events import Moment
from argus.pipeline.review import Review
from argus.telegram_bot import TelegramFeed

CHANNEL = ChannelCfg(login="streamer", basis="none")
PASSED = Review(worth_posting=True, score=8, confidence=0.9, what_happened="He drives off a bridge.", start_s=2, end_s=32,
                hook_title="He drove off the bridge", caption="the timing", hashtags=("exampletag",), flags=(), flag_notes="",
                model="claude-opus-5-5")
NOT_REVIEWED = Review(worth_posting=False, score=0, confidence=0.0, what_happened="no key", start_s=0, end_s=45,
                      hook_title="", caption="", hashtags=(), flags=(), flag_notes="")


class FakeFeed:
    """Stands in for the Telegram feed: remembers what it was asked to send."""

    def __init__(self, *, works: bool = True):
        self.ready, self.paused, self.works = True, True, works
        self.texts: list[str] = []
        self.clips: list[str] = []
        self.buttons: dict[int, list] = {}  # message id -> the buttons it has now
        self.attempts = 0

    async def send_text(self, text: str, *, silent: bool = False) -> bool:
        self.texts.append(text)
        return True

    async def send_clip(self, path, text, buttons=None, *, duration=None, silent=False):
        self.attempts += 1
        if not self.works:
            return None
        self.clips.append(path.parent.name)
        self.buttons[1000 + len(self.clips)] = buttons or []
        return 1000 + len(self.clips)

    async def set_buttons(self, message_id, buttons):
        self.buttons[message_id] = buttons or []
        return True


def make(tmp_path, feed, channel=CHANNEL):
    """An Argus with only the parts the feed needs, and a way to add clips to its database."""
    db = Database(tmp_path / "f.sqlite3")
    ids = db.sync_channels([channel])
    moment_id = db.add_moment(ids[channel.key], Moment(channel.login, 1, 2, 3, 5.0, 20.0, 4.0, 12))
    argus = Argus.__new__(Argus)
    argus.db, argus.telegram, argus.channels = db, feed, {channel.login: channel}
    argus.cfg = SimpleNamespace(review=ReviewCfg(), posting=PostingCfg())
    argus.campaigns = {}
    argus.posting = None
    argus._jobs = set()
    argus._auto_lock, argus._auto_waiting, argus._auto_said = asyncio.Lock(), {}, set()
    argus._closed_said, argus._queue_asked = {}, {}
    argus._feed_lock, argus._feed_tries = asyncio.Lock(), Counter()

    def clip(name: str, *, review: Review | None = PASSED, state: str = "rendered", file: bool = True,
             sent: bool = False, hours_ago: float = 1.0) -> int:
        folder = tmp_path / name
        folder.mkdir()
        if file:
            (folder / "clip.mp4").write_bytes(b"video")
        clip_id = db.add_clip(moment_id, start_ts=0, end_ts=1, raw_path="raw.ts")
        db.update_clip(clip_id, state=state, out_path=str(folder / "clip.mp4"),
                       review=review.to_dict() if review else None, timings={"screen_moment_to_done_s": 48.2},
                       telegram_message_id=77 if sent else None)
        db.execute("UPDATE clips SET created_at = ? WHERE id = ?", (time.time() - hours_ago * 3600, clip_id))
        return clip_id

    return argus, db, clip


def test_only_finished_unsent_clips_are_listed(tmp_path):
    argus, db, clip = make(tmp_path, FakeFeed())
    wanted = clip("wanted")
    clip("sent", sent=True)
    clip("rejected", state="rejected")
    clip("old", hours_ago=30)
    assert [row["id"] for row in db.unsent_clips(time.time() - 12 * 3600)] == [wanted]
    db.close()


def test_clips_the_owner_missed_are_sent_once_the_chat_connects(tmp_path):
    feed = FakeFeed()
    argus, db, clip = make(tmp_path, feed)
    wanted = clip("wanted")
    clip("not-reviewed", review=NOT_REVIEWED)  # made without a review: not worth a catch-up
    clip("already-sent", sent=True)
    clip("rejected", state="rejected")
    clip("file-gone", file=False)
    clip("yesterday", hours_ago=13)

    asyncio.run(argus._catch_up())
    assert feed.clips == ["wanted"]
    assert len(feed.texts) == 1 and feed.texts[0].startswith("1 clip(s) passed the review but did not reach this chat.")
    assert "Sending them now" in feed.texts[0]
    assert db.clip(wanted)["telegram_message_id"] == 1001

    asyncio.run(argus._catch_up())  # nothing is sent twice
    assert feed.clips == ["wanted"] and len(feed.texts) == 1
    db.close()


def test_a_catch_up_sends_only_the_newest_few(tmp_path):
    feed = FakeFeed()
    argus, db, clip = make(tmp_path, feed)
    for n in range(CATCH_UP_CLIPS + 2):
        clip(f"clip{n}", hours_ago=10 - n)  # clip0 is the oldest

    asyncio.run(argus._catch_up())
    assert feed.clips == [f"clip{n}" for n in range(2, CATCH_UP_CLIPS + 2)]  # oldest first, the two oldest left out
    assert f"Sending the newest {CATCH_UP_CLIPS} now" in feed.texts[0]
    asyncio.run(argus._catch_up(announce=False))  # the two left out are not queued for later
    assert len(feed.clips) == CATCH_UP_CLIPS
    db.close()


def test_a_clip_that_will_not_send_is_given_up_on(tmp_path):
    feed = FakeFeed(works=False)
    argus, db, clip = make(tmp_path, feed)
    clip_id = clip("stuck")
    for _ in range(FEED_TRIES + 3):
        asyncio.run(argus._catch_up(announce=False))
    assert feed.attempts == FEED_TRIES and db.clip(clip_id)["telegram_message_id"] is None
    assert feed.texts == []  # the retries are quiet
    db.close()


def test_a_new_clip_is_not_sent_twice_when_a_retry_overlaps(tmp_path):
    feed = FakeFeed()
    argus, db, clip = make(tmp_path, feed)
    clip_id = clip("fresh")
    out = tmp_path / "fresh" / "clip.mp4"

    async def both():
        await asyncio.gather(
            argus._send_to_feed(clip_id, CHANNEL, out=out, review=PASSED, reviewed=True, ready_after=40.0),
            argus._catch_up(announce=False),
        )

    asyncio.run(both())
    assert feed.clips == ["fresh"]
    db.close()


def test_the_first_message_claims_the_chat_and_triggers_the_catch_up(tmp_path):
    db = Database(tmp_path / "t.sqlite3")
    called = []

    async def on_connect():
        called.append("caught up")

    feed = TelegramFeed("token", db, on_connect=on_connect)
    owner = SimpleNamespace(effective_chat=SimpleNamespace(type="private", id=4242))
    group = SimpleNamespace(effective_chat=SimpleNamespace(type="group", id=-100))
    stranger = SimpleNamespace(effective_chat=SimpleNamespace(type="private", id=9))

    async def scenario():
        assert not await feed._is_owner(group)  # a group can never claim the bot
        assert await feed._is_owner(owner)
        await asyncio.sleep(0)
        assert not await feed._is_owner(stranger)  # the second person to message is ignored
        assert await feed._is_owner(owner)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert feed.chat_id == 4242 and db.get_setting("telegram_chat_id") == "4242"
    assert called == ["caught up"]  # once, not on every later message
    db.close()


def test_mute_top_and_unmute_answer_only_the_owner(tmp_path):
    db = Database(tmp_path / "t.sqlite3")
    asked, sent = [], []

    def on_mute(name, reason, *, on):
        asked.append((name, reason, on))
        return f"{name} <is> {'muted' if on else 'unmuted'}"

    feed = TelegramFeed("token", db, chat_id=4242, on_mute=on_mute, top_text=lambda: "Views so far: 9")

    async def send_text(text, **kwargs):
        sent.append(text)
        return True

    feed.send_text = send_text
    owner = SimpleNamespace(effective_chat=SimpleNamespace(type="private", id=4242))
    stranger = SimpleNamespace(effective_chat=SimpleNamespace(type="private", id=9))

    async def scenario():
        await feed._cmd_mute(stranger, SimpleNamespace(args=["example_streamer_three"]))  # not the owner: nothing happens
        await feed._cmd_mute(owner, SimpleNamespace(args=["example_streamer_three", "takedown", "from", "their", "agency"]))
        await feed._cmd_unmute(owner, SimpleNamespace(args=["example_streamer_three"]))
        await feed._cmd_mute(owner, SimpleNamespace(args=[]))  # no name: the callback explains and lists
        await feed._cmd_top(stranger, SimpleNamespace(args=[]))
        await feed._cmd_top(owner, SimpleNamespace(args=[]))

    asyncio.run(scenario())
    assert asked == [("example_streamer_three", "takedown from their agency", True), ("example_streamer_three", "", False), ("", "", True)]
    assert sent == ["example_streamer_three &lt;is&gt; muted", "example_streamer_three &lt;is&gt; unmuted", " &lt;is&gt; muted", "Views so far: 9"]
    db.close()


def test_a_replaced_token_marks_the_feed_as_down_without_logging_the_token(tmp_path, caplog):
    class InvalidToken(Exception):  # the library's error for a token Telegram no longer accepts
        pass

    db = Database(tmp_path / "t.sqlite3")
    feed = TelegramFeed("token", db, chat_id=5)
    feed.running = True
    with caplog.at_level(logging.WARNING, logger="argus.telegram_bot"):
        assert not feed._token_was_rejected(OSError("a network blip")) and feed.ready
        assert feed._token_was_rejected(InvalidToken("The token `123456789:abcdef` was rejected by the server."))
        assert feed._token_was_rejected(InvalidToken("Unauthorized"))
    assert feed.token_rejected and not feed.ready  # so nothing posts by itself while the owner cannot see it
    assert len(caplog.records) == 1 and "paste the new one into .env" in caplog.text
    assert "abcdef" not in caplog.text
    db.close()


def test_a_run_of_failed_checks_is_one_line_not_a_traceback_each(tmp_path, caplog):
    db = Database(tmp_path / "t.sqlite3")
    feed = TelegramFeed("token", db)
    with caplog.at_level(logging.WARNING, logger="argus.telegram_bot"):
        for _ in range(25):
            feed._polling_error(OSError("getaddrinfo failed"))
    assert feed.poll_failures == 25
    assert len(caplog.records) == 1 and "cannot be reached" in caplog.records[0].getMessage()
    assert caplog.records[0].exc_info is None
    db.close()
