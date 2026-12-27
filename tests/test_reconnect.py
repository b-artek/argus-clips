"""Telegram or the posting service unreachable when Argus starts. If the PC reboots while its network
link is dropping; both can fail and stay off all day. They are now tried again until they answer."""

import asyncio

from test_feed import FakeFeed, make
from test_post import FakePoster

from argus import app as app_module
from argus.posting import Posting


class InvalidToken(Exception):
    """Named like python-telegram-bot's, which is how the app recognises a refused token."""


class StartingFeed(FakeFeed):
    """A feed whose start fails with the given errors first, one per try."""

    def __init__(self, *errors: Exception):
        super().__init__()
        self.ready = False
        self.errors = list(errors)
        self.starts = self.stops = 0

    async def start(self):
        self.starts += 1
        if self.errors:
            raise self.errors.pop(0)
        self.ready = True

    async def stop(self):
        self.stops += 1
        self.ready = False

    async def check(self):
        return self.ready


async def until(condition, timeout=2.0):
    async def wait():
        while not condition():
            await asyncio.sleep(0)
    await asyncio.wait_for(wait(), timeout)


def test_an_unreachable_feed_at_start_is_tried_again_until_it_works(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CONNECT_RETRY_EVERY", 0)
    feed = StartingFeed(OSError("no network"), OSError("no network"))
    argus, db, clip = make(tmp_path, feed)
    argus.status_text = lambda: "status"

    async def scenario():
        assert await argus._start_telegram() is False
        assert argus.telegram is feed and feed.stops == 1  # kept, and cleared for the next try
        task = asyncio.create_task(argus._feed_when_reachable())
        await until(lambda: feed.ready)
        await until(lambda: any("connected to Telegram again" in t for t in feed.texts))
        task.cancel()

    asyncio.run(scenario())
    assert feed.starts == 3
    db.close()


def test_a_refused_token_is_not_tried_again(tmp_path):
    feed = StartingFeed(InvalidToken("secret token text"))
    argus, db, clip = make(tmp_path, feed)
    assert asyncio.run(argus._start_telegram()) is False
    assert argus.telegram is None and feed.starts == 1
    db.close()


class FlakyPoster(FakePoster):
    def __init__(self, failures: int):
        super().__init__()
        self.failures = failures

    def accounts(self):
        if self.failures:
            self.failures -= 1
            raise ConnectionError("no network")
        return super().accounts()


def test_posting_unreachable_at_start_connects_once_it_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CONNECT_RETRY_EVERY", 0)
    argus, db, clip = make(tmp_path, FakeFeed())
    argus._alerts = []
    argus.posting = Posting(db, FlakyPoster(failures=3))

    async def scenario():
        assert await argus._connect_posting() is True  # worth trying again
        task = asyncio.create_task(argus._posting_when_reachable())
        await until(lambda: argus.posting_connected)
        await until(lambda: any("connected again" in a for a in argus._alerts))
        await asyncio.sleep(0.01)
        assert not task.done()  # sits idle, so the supervisor does not connect (and tidy up) a second time
        task.cancel()

    asyncio.run(scenario())
    assert sum("not connected" in a for a in argus._alerts) == 1  # said once, not every minute
    db.close()


def test_posting_with_no_accounts_is_not_retried(tmp_path):
    argus, db, clip = make(tmp_path, FakeFeed())
    argus._alerts = []
    poster = FakePoster()
    poster.listed = []
    argus.posting = Posting(db, poster)
    assert asyncio.run(argus._connect_posting()) is False
    db.close()
