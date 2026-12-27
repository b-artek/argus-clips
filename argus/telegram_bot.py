"""The Telegram feed: what each message says and what its buttons do.

This file holds the wording and the button codes, which can be tested without
Telegram. The part that talks to Telegram (sending videos, receiving taps and
commands) is added once the bot token is in .env.

Every finished clip is sent with:
  - the title, the channel, and what the review made of it
  - why it is waiting, when it is
  - links to the posts, once there are any
  - buttons: Post to TikTok / Approve / Skip
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from .db import Database
from .gate import Decision
from .pipeline.review import Review

log = logging.getLogger(__name__)

# post = one platform, approve = everything still waiting, good / bad = the owner rating a clip
ACTIONS = ("post", "approve", "skip", "good", "bad")
PLATFORM_NAMES = {"youtube": "YouTube Shorts", "instagram": "Instagram Reels", "tiktok": "TikTok"}
MAX_CAPTION = 1024  # Telegram's limit for the text under a video
MAX_MESSAGE = 4000  # Telegram refuses a message over 4096 characters
MAX_VIDEO_BYTES = 49 * 1024 * 1024  # bots may send files up to 50 MB

HELP = (
    "<b>Argus Clips</b>\n"
    "Every finished clip arrives here.\n\n"
    "/status  what Argus is doing now\n"
    "/today  clips and AI spend so far today\n"
    "/top  views so far, and the best clips of the last three days\n"
    "/away  you're asleep or busy: paid-campaign clips wait instead of posting\n"
    "/here  you're back: the waiting campaign clips post one at a time\n"
    "/queueonly  only what you've lined up posts; nothing new posts by itself\n"
    "/auto  passing clips post by themselves again\n"
    "/pause  stop anything posting by itself\n"
    "/resume  let passing clips post by themselves\n"
    "/mute name  stop one streamer's clips posting by themselves, e.g. after a takedown\n"
    "/unmute name  switch that streamer back on\n\n"
    "Under each clip, <b>Good clip</b> and <b>Missed the moment</b> tell Argus whether it caught the moment. "
    "Once posting is connected there are also buttons to post the clip or skip it."
)


@dataclass(frozen=True, slots=True)
class Button:
    label: str
    data: str


def callback_data(action: str, clip_id: int, platform: str = "") -> str:
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action}")
    return f"{action}:{clip_id}:{platform}" if platform else f"{action}:{clip_id}"


def parse_callback(data: str) -> tuple[str, int, str] | None:
    """(action, clip id, platform or "") from a button press, or None if it is not one of ours."""
    parts = (data or "").split(":")
    if len(parts) not in (2, 3) or parts[0] not in ACTIONS:
        return None
    try:
        clip_id = int(parts[1])
    except ValueError:
        return None
    platform = parts[2] if len(parts) == 3 else ""
    if platform and platform not in PLATFORM_NAMES:
        return None
    if parts[0] == "post" and not platform:
        return None
    return parts[0], clip_id, platform


def clip_buttons(clip_id: int, available: list[str]) -> list[list[Button]]:
    """Rows of buttons for a clip: one per platform it can go to now (one button per platform, depending on which accounts are connected), "Post to
    all" when there is more than one, and Skip. A platform's button goes once the clip is there."""
    if not available:
        return []
    rows: list[list[Button]] = [[Button(PLATFORM_NAMES[p].split()[0], callback_data("post", clip_id, p))
                                 for p in available]]
    if len(available) > 1:
        rows.append([Button("Post to all", callback_data("approve", clip_id))])
    rows.append([Button("Skip", callback_data("skip", clip_id))])
    return rows


def rating_buttons(clip_id: int) -> list[list[Button]]:
    """Buttons for judging a clip, used while tuning: did it catch the moment or not?"""
    return [[Button("Good clip", callback_data("good", clip_id)), Button("Missed the moment", callback_data("bad", clip_id))]]


def clip_message(*, clip_id: int, login: str, review: Review | None, reviewed: bool, decision: Decision,
                 links: dict[str, str] | None = None, seconds_after_moment: float | None = None) -> str:
    """The text under a clip in the feed, as Telegram HTML."""
    e = html.escape
    title = review.hook_title if review and review.hook_title else "(no title)"
    lines = [f"<b>{e(title)}</b>", f"{e(login)} on Twitch · clip {clip_id}"]
    if reviewed and review is not None:
        lines.append(f"Review: {review.score}/10, {review.confidence:.0%} sure. {e(review.what_happened)}")
        if review.caption:
            tags = " ".join(f"#{t}" for t in review.hashtags)
            lines.append(f"Caption: {e(review.caption)} {e(tags)}".rstrip())
    elif review is not None:
        lines.append(e(review.what_happened))
    if seconds_after_moment is not None:
        lines.append(f"Ready {seconds_after_moment:.0f}s after the moment.")
    if links:
        for platform, url in links.items():
            lines.append(f"{PLATFORM_NAMES.get(platform, platform)}: {e(url)}")
    if decision.auto:
        lines.append("Posting automatically. TikTok waits for your tap.")
    else:
        lines.append("<b>Waiting for you</b> because " + "; ".join(e(r) for r in decision.reasons) + ".")
    text = "\n".join(lines)
    return text if len(text) <= MAX_CAPTION else text[:MAX_CAPTION - 1] + "…"


def morning_digest(posts: list[dict], *, day: str | None = None) -> str:
    """Yesterday's posted links grouped by campaign, ready to paste into each campaign's submission form.

    Each post is a dict with: campaign, channel, platform, url, title.
    """
    day = day or time.strftime("%a %d %b", time.localtime(time.time() - 86400))
    if not posts:
        return f"No clips were posted on {day}."
    by_campaign: dict[str, list[dict]] = {}
    for post in posts:
        by_campaign.setdefault(post.get("campaign") or "No campaign (page growth only)", []).append(post)
    e = html.escape
    lines = [f"<b>Posted on {e(day)}: {len(posts)} post(s)</b>"]
    for campaign in sorted(by_campaign, key=lambda c: (c.startswith("No campaign"), c)):
        items = by_campaign[campaign]
        lines.append("")
        lines.append(f"<b>{e(campaign)}</b> ({len(items)})")
        for post in items:
            lines.append(f"{e(post['url'])}  ({PLATFORM_NAMES.get(post['platform'], post['platform'])}, {e(post['channel'])})")
    return "\n".join(lines)


def split_message(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """A message too long for Telegram as several, cut between lines so no link or bold tag is broken.

    The morning list is a line for each post: about 50 posts fill one message, and a launch day with
    20 clips on three platforms is 60. Without this the whole list would be refused.
    """
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:  # one line longer than a message: nothing for it but to cut
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current.strip():
        parts.append(current)
    return parts or [text]


# Talking to Telegram -----------------------------------------------------------------------
TextSource = Callable[[], str]
ActionHandler = Callable[[str, int, str], Awaitable[str]]  # (action, clip id, platform) -> what to tell the owner


class TelegramFeed:
    """Sends clips and alerts to the owner's chat, and receives taps and commands from it.

    Only one chat is ever listened to. It is TELEGRAM_CHAT_ID from .env if set; otherwise the
    first private chat to message the bot becomes the owner and is remembered in the database.
    Everything from any other chat is ignored.

    Posting starts paused: nothing posts by itself until the owner sends /resume.
    """

    def __init__(self, token: str, db: Database, *, chat_id: int | None = None,
                 status_text: TextSource | None = None, today_text: TextSource | None = None,
                 top_text: TextSource | None = None,
                 on_mute: Callable[..., str] | None = None,
                 on_away: Callable[[bool], str] | None = None,
                 on_lined_up_only: Callable[[bool], str] | None = None,
                 on_action: ActionHandler | None = None,
                 on_connect: Callable[[], Awaitable[None]] | None = None,
                 buttons_for: Callable[[int], list[list[Button]]] | None = None):
        self._token = token
        self._buttons_for = buttons_for  # the buttons a clip's message should show after a tap
        self.db = db
        stored = db.get_setting("telegram_chat_id")
        self.chat_id: int | None = chat_id or (int(stored) if stored and stored.lstrip("-").isdigit() else None)
        self._status_text = status_text
        self._today_text = today_text
        self._top_text = top_text
        self._on_mute = on_mute  # (name, reason, on=True or False) -> what to tell the owner
        self._on_away = on_away  # (on) -> what to tell the owner
        self._on_lined_up_only = on_lined_up_only  # (on) -> what to tell the owner
        self._on_action = on_action
        self._on_connect = on_connect  # run once the owner's chat is claimed, to send what they missed
        self._app = None
        self.running = False
        self._follow_ups: set[asyncio.Task] = set()
        self._poll_warned = 0.0
        self.poll_failures = 0
        self.token_rejected = False

    # State ------------------------------------------------------------------------------
    @property
    def paused(self) -> bool:
        return self.db.get_setting("paused", "1") == "1"

    @property
    def ready(self) -> bool:
        return self.running and self.chat_id is not None

    # Start and stop ----------------------------------------------------------------------
    async def start(self) -> None:
        from telegram import Update
        from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

        self._app = Application.builder().token(self._token).build()
        for name, handler in (("start", self._cmd_help), ("help", self._cmd_help), ("status", self._cmd_status),
                              ("today", self._cmd_today), ("top", self._cmd_top), ("pause", self._cmd_pause),
                              ("resume", self._cmd_resume), ("mute", self._cmd_mute), ("unmute", self._cmd_unmute),
                              ("away", self._cmd_away), ("here", self._cmd_here),
                              ("queueonly", self._cmd_queue_only), ("auto", self._cmd_auto)):
            self._app.add_handler(CommandHandler(name, handler))
        self._app.add_handler(CallbackQueryHandler(self._on_button))
        self._app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, self._on_message))
        await self._app.initialize()
        await self._app.start()
        await self._app.updater.start_polling(allowed_updates=Update.ALL_TYPES, error_callback=self._polling_error)
        self.running = True
        log.info("Telegram feed running%s", "" if self.chat_id else " (waiting for the owner's first message to the bot)")

    def _polling_error(self, error: Exception) -> None:
        """A failed check for new messages. The library retries by itself; this replaces its
        ninety-line traceback with one line a minute."""
        self.poll_failures += 1
        now = time.monotonic()
        if now - self._poll_warned < 60:
            return
        self._poll_warned = now
        if type(error).__name__ == "Conflict":
            log.error("Telegram: another program is listening with this bot's token. Only one can at a time; "
                      "stop the other one or this feed will miss messages")
        else:
            log.warning("Telegram cannot be reached (%s: %s); retrying", type(error).__name__, str(error)[:120])

    def _token_was_rejected(self, error: Exception) -> bool:
        """True if this error means Telegram no longer accepts the bot token (it was replaced in BotFather).
        The feed is then marked as down: nothing can be sent or received until the new token is in .env
        and Argus restarts. The error's own text is never logged, because the library can put the token in it."""
        if type(error).__name__ != "InvalidToken":
            return False
        if not self.token_rejected:
            self.token_rejected = True
            self.running = False
            log.error("Telegram rejected the bot token. If it was replaced in BotFather, paste the new one into .env "
                      "and restart Argus. Until then no clip reaches the feed and nothing posts by itself")
        return True

    async def check(self) -> bool:
        """Is the bot token still accepted? Asked now and then, because a token replaced in BotFather
        stops messages arriving without any error reaching the code that sends."""
        if self._app is None or not self.running:
            return False
        try:
            await self._app.bot.get_me()
        except Exception as e:
            return not self._token_was_rejected(e)  # anything else is a network blip, not a dead token
        return True

    def _follow_up(self, work: Awaitable[None]) -> None:
        """Run something after a message has been handled, without holding up the next message."""
        task = asyncio.ensure_future(work)
        self._follow_ups.add(task)
        task.add_done_callback(self._follow_up_done)

    def _follow_up_done(self, task: asyncio.Task) -> None:
        self._follow_ups.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("Telegram follow-up failed", exc_info=task.exception())

    async def stop(self) -> None:
        for task in list(self._follow_ups):
            task.cancel()
        if self._app is None:
            return
        self.running = False
        try:
            if self._app.updater and self._app.updater.running:
                await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()
        except Exception as e:  # shutting down anyway
            log.debug("Telegram shutdown: %s", e)
        self._app = None

    # Sending -----------------------------------------------------------------------------
    async def send_text(self, text: str, *, silent: bool = False) -> bool:
        """Send a message to the owner. A silent one arrives without a sound: for things worth having
        on record that are not worth a buzz."""
        if not self.ready:
            return False
        try:
            for part in split_message(text):
                await self._app.bot.send_message(self.chat_id, part, parse_mode="HTML", disable_web_page_preview=True,
                                                 disable_notification=silent)
            return True
        except Exception as e:
            if not self._token_was_rejected(e):
                log.warning("Telegram message failed: %s: %s", type(e).__name__, str(e)[:200])
            return False

    async def send_clip(self, path: Path, text: str, buttons: list[list[Button]] | None = None, *,
                        duration: float | None = None, silent: bool = False) -> int | None:
        """Send a finished clip with its text and buttons. Returns the message id, or None if it could not be sent.

        A silent clip arrives without a notification sound: used for clips that are only there to be looked over.
        """
        if not self.ready:
            return None
        markup = self._markup(buttons)
        try:
            if path.stat().st_size > MAX_VIDEO_BYTES:
                note = f"{text}\n\nThe file is too big for Telegram ({path.stat().st_size / 1e6:.0f} MB). It is at {html.escape(str(path))}"
                message = await self._app.bot.send_message(self.chat_id, note[:4000], parse_mode="HTML", reply_markup=markup)
                return message.message_id
            with open(path, "rb") as video:
                message = await self._app.bot.send_video(
                    self.chat_id, video=video, caption=text, parse_mode="HTML", reply_markup=markup,
                    supports_streaming=True, width=1080, height=1920,
                    duration=round(duration) if duration else None, disable_notification=silent,
                    read_timeout=120, write_timeout=300, connect_timeout=30, pool_timeout=30,
                )
            return message.message_id
        except Exception as e:
            if not self._token_was_rejected(e):
                log.warning("Telegram clip send failed: %s: %s", type(e).__name__, str(e)[:200])
            return None

    @staticmethod
    def _markup(buttons: list[list[Button]] | None):
        if not buttons:
            return None
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup([[InlineKeyboardButton(b.label, callback_data=b.data) for b in row] for row in buttons])

    async def set_buttons(self, message_id: int, buttons: list[list[Button]] | None) -> bool:
        """Replace the buttons under a clip that was sent earlier. An empty list removes them."""
        if not self.ready:
            return False
        try:
            await self._app.bot.edit_message_reply_markup(chat_id=self.chat_id, message_id=message_id,
                                                          reply_markup=self._markup(buttons))
            return True
        except Exception as e:  # "message is not modified" when nothing changed, or the message is gone
            log.debug("Telegram buttons not changed: %s", str(e)[:200])
            return False

    # Receiving ---------------------------------------------------------------------------
    async def _is_owner(self, update) -> bool:
        chat = update.effective_chat
        if chat is None:
            return False
        if self.chat_id is None:
            if chat.type != "private":
                return False
            self.chat_id = chat.id
            self.db.set_setting("telegram_chat_id", str(chat.id))
            log.info("Telegram chat connected")
            await self.send_text("Argus Clips is connected to this chat.\n\n" + HELP)
            if self._on_connect is not None:
                self._follow_up(self._on_connect())
            return True
        return chat.id == self.chat_id

    async def _on_message(self, update, context) -> None:
        await self._is_owner(update)  # an ordinary message only matters the first time, to claim the chat

    async def _cmd_help(self, update, context) -> None:
        if await self._is_owner(update):
            await self.send_text(HELP)

    async def _cmd_status(self, update, context) -> None:
        if await self._is_owner(update):
            await self.send_text(self._status_text() if self._status_text else "Argus is running.")

    async def _cmd_today(self, update, context) -> None:
        if await self._is_owner(update):
            await self.send_text(self._today_text() if self._today_text else "Nothing to report yet.")

    async def _cmd_top(self, update, context) -> None:
        if await self._is_owner(update):
            await self.send_text(self._top_text() if self._top_text else "No view counts yet.")

    async def _cmd_mute(self, update, context) -> None:
        await self._mute(update, context, on=True)

    async def _cmd_unmute(self, update, context) -> None:
        await self._mute(update, context, on=False)

    async def _mute(self, update, context, *, on: bool) -> None:
        if not await self._is_owner(update):
            return
        if self._on_mute is None:
            await self.send_text("Muting is not available.")
            return
        words = [str(word) for word in (getattr(context, "args", None) or [])]
        reply = self._on_mute(words[0] if words else "", " ".join(words[1:]), on=on)
        await self.send_text(html.escape(reply))

    async def _away(self, update, *, on: bool) -> None:
        if not await self._is_owner(update):
            return
        if self._on_away is None:
            await self.send_text("The Away switch is not available.")
            return
        await self.send_text(html.escape(self._on_away(on)))

    async def _cmd_away(self, update, context) -> None:
        await self._away(update, on=True)

    async def _cmd_here(self, update, context) -> None:
        await self._away(update, on=False)

    async def _lined_up_only(self, update, *, on: bool) -> None:
        if not await self._is_owner(update):
            return
        if self._on_lined_up_only is None:
            await self.send_text("That switch is not available.")
            return
        await self.send_text(html.escape(self._on_lined_up_only(on)))

    async def _cmd_queue_only(self, update, context) -> None:
        await self._lined_up_only(update, on=True)

    async def _cmd_auto(self, update, context) -> None:
        await self._lined_up_only(update, on=False)

    async def _cmd_pause(self, update, context) -> None:
        if await self._is_owner(update):
            self.db.set_setting("paused", "1")
            await self.send_text("Posting is paused. Nothing will post by itself. Clips still arrive here. Send /resume to switch it back on.")

    async def _cmd_resume(self, update, context) -> None:
        if await self._is_owner(update):
            self.db.set_setting("paused", "0")
            await self.send_text("Auto-posting is on: clips that pass every check will post by themselves. TikTok still waits for your tap. Send /pause to stop.")

    async def _on_button(self, update, context) -> None:
        query = update.callback_query
        if query is None:
            return
        if not await self._is_owner(update):
            await query.answer()
            return
        parsed = parse_callback(query.data or "")
        if parsed is None or self._on_action is None:
            await query.answer("That button is no longer active.")
            return
        action, clip_id, platform = parsed
        try:
            reply = await self._on_action(action, clip_id, platform)
        except Exception:
            log.exception("button %s for clip %d failed", action, clip_id)
            reply = "That did not work. The log has the details."
        await query.answer(reply[:190], show_alert=True)
        try:
            if self._buttons_for is not None:  # the app says what is still left to do with this clip
                await query.edit_message_reply_markup(reply_markup=self._markup(self._buttons_for(clip_id)))
            elif action in ("skip", "good", "bad"):
                await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass  # Telegram refuses an edit that changes nothing
