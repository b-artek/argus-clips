import pytest

from argus.gate import Decision
from argus.pipeline.review import Review
from argus.telegram_bot import (callback_data, clip_buttons, clip_message, morning_digest, parse_callback,
                                rating_buttons, split_message)

REVIEW = Review(worth_posting=True, score=8, confidence=0.9, what_happened="He drives off a bridge & chat loses it.",
                start_s=0, end_s=30, hook_title="He drove <straight> off the bridge", caption="the timing",
                hashtags=("exampletag", "fail"), flags=(), flag_notes="", model="claude-opus-5-5")


def test_button_codes_round_trip():
    assert parse_callback(callback_data("post", 12, "tiktok")) == ("post", 12, "tiktok")
    assert parse_callback(callback_data("approve", 7)) == ("approve", 7, "")
    assert parse_callback(callback_data("skip", 7)) == ("skip", 7, "")
    assert parse_callback(callback_data("good", 3)) == ("good", 3, "")
    with pytest.raises(ValueError):
        callback_data("delete", 1)


def test_rating_buttons():
    (row,) = rating_buttons(9)
    assert [(b.label, b.data) for b in row] == [("Good clip", "good:9"), ("Missed the moment", "bad:9")]


def test_feed_remembers_its_chat_and_starts_paused(tmp_path):
    from argus.db import Database
    from argus.telegram_bot import TelegramFeed

    db = Database(tmp_path / "t.sqlite3")
    feed = TelegramFeed("token", db)
    assert feed.chat_id is None and feed.paused and not feed.ready  # nothing posts until the owner says so
    db.set_setting("telegram_chat_id", "123456")
    db.set_setting("paused", "0")
    again = TelegramFeed("token", db)
    assert again.chat_id == 123456 and not again.paused
    assert TelegramFeed("token", db, chat_id=42).chat_id == 42  # .env wins over the remembered chat
    db.close()


@pytest.mark.parametrize("data", ["", "post:12", "post:x:tiktok", "post:12:myspace", "delete:12", "approve:1:2:3", None])
def test_bad_button_codes_are_ignored(data):
    assert parse_callback(data) is None


def test_buttons_depend_on_what_is_still_waiting():
    rows = clip_buttons(5, ["youtube", "instagram", "tiktok"])
    assert [[b.label for b in row] for row in rows] == [["YouTube", "Instagram", "TikTok"], ["Post to all"], ["Skip"]]
    assert rows[0][2].data == "post:5:tiktok" and rows[1][0].data == "approve:5"
    assert [[b.label for b in row] for row in clip_buttons(5, ["tiktok"])] == [["TikTok"], ["Skip"]]
    assert clip_buttons(5, []) == []


def test_message_for_a_clip_that_posts_itself():
    text = clip_message(clip_id=5, login="streamer", review=REVIEW, reviewed=True, decision=Decision(True),
                        links={"youtube": "https://youtube.com/shorts/abc"}, seconds_after_moment=62.4)
    assert text.startswith("<b>He drove &lt;straight&gt; off the bridge</b>")  # safe to send as HTML
    assert "Review: 8/10, 90% sure. He drives off a bridge &amp; chat loses it." in text
    assert "Caption: the timing #exampletag #fail" in text
    assert "Ready 62s after the moment." in text
    assert "YouTube Shorts: https://youtube.com/shorts/abc" in text
    assert text.endswith("Posting automatically. TikTok waits for your tap.")


def test_message_says_why_a_clip_is_waiting():
    decision = Decision(False, ("flagged: copyrighted music", "the review was only 60% sure"))
    text = clip_message(clip_id=5, login="streamer", review=REVIEW, reviewed=True, decision=decision)
    assert "<b>Waiting for you</b> because flagged: copyrighted music; the review was only 60% sure." in text

    bare = clip_message(clip_id=6, login="streamer", review=None, reviewed=False,
                        decision=Decision(False, ("the clip was not reviewed by the AI",)))
    assert bare.startswith("<b>(no title)</b>")


def test_long_messages_fit_telegrams_limit():
    long_review = Review(**{**REVIEW.to_dict(), "what_happened": "x" * 3000})
    assert len(clip_message(clip_id=1, login="s", review=long_review, reviewed=True, decision=Decision(True))) <= 1024


def test_morning_digest_groups_links_by_campaign():
    posts = [
        {"campaign": "Example Campaign", "channel": "streamer", "platform": "youtube", "url": "https://y/1", "title": "a"},
        {"campaign": "", "channel": "bigname", "platform": "instagram", "url": "https://i/2", "title": "b"},
        {"campaign": "Example Campaign", "channel": "streamer", "platform": "tiktok", "url": "https://t/3", "title": "c"},
    ]
    text = morning_digest(posts, day="Thu 19 Nov")
    assert text.splitlines()[0] == "<b>Posted on Thu 19 Nov: 3 post(s)</b>"
    assert text.index("Example Campaign") < text.index("No campaign")  # paid campaigns first
    assert "https://t/3  (TikTok, streamer)" in text
    assert morning_digest([], day="Thu 19 Nov") == "No clips were posted on Thu 19 Nov."


def test_a_busy_days_list_is_sent_as_several_messages():
    # 15 posts made a list of 1,199 characters. A launch day with 30 clips on three platforms
    # is 90 posts, far over the 4,096 Telegram allows, and it used to be refused whole.
    posts = [{"campaign": "", "channel": "example_streamer_three", "platform": platform, "title": "t",
              "url": f"https://www.tiktok.com/@example_account/video/77090878311377503{n:02d}"}
             for n in range(30) for platform in ("tiktok", "youtube", "instagram")]
    text = morning_digest(posts, day="Thu 19 Nov")
    assert len(text) > 4096
    parts = split_message(text)
    assert len(parts) >= 2 and all(len(part) <= 4000 for part in parts)
    assert "\n".join(parts).splitlines() == text.splitlines()  # every line arrives whole, in order
    assert split_message("short") == ["short"]
    assert split_message("x" * 9000, limit=4000) == ["x" * 4000, "x" * 4000, "x" * 1000]  # one endless line is cut


def test_send_text_sends_every_part(tmp_path):
    import asyncio

    from argus.db import Database
    from argus.telegram_bot import TelegramFeed

    db = Database(tmp_path / "t.sqlite3")
    feed = TelegramFeed("token", db, chat_id=42)
    sent = []

    async def send_message(chat_id, text, **kwargs):
        sent.append(text)

    feed._app = type("App", (), {"bot": type("Bot", (), {"send_message": staticmethod(send_message)})()})()
    feed.running = True
    assert feed.ready
    long = "\n".join(f"line {n} " + "x" * 90 for n in range(100))  # about 10,000 characters
    assert asyncio.run(feed.send_text(long))
    assert len(sent) == 3 and "\n".join(sent) == long
    db.close()
