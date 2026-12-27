"""The running program: recorders, chat, detectors, and the path from a chat spike to a finished clip."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import threading
import time
from collections import Counter
from pathlib import Path

from . import cleanup, health, usage, views
from .buffer import Hole, NoFootage, SegmentIndex
from .chatlog import ChatLog, make_hasher
from .config import ChannelCfg, Config, load_env, secret
from .db import Database
from .detect.spike import SpikeDetector, clip_window
from .events import ChatEvent, Moment
from .gate import TAP_ONLY_PLATFORMS, TIKTOK_VIDEOS_A_DAY, Decision, account_gate, clip_gate, next_slot
from .pipeline.jobs import ClipJob, ClipOutcome, Pipeline
from .pipeline.render import pick_encoder, sync_fonts
from .pipeline.review import Budget, Review, Reviewer
from .pipeline.stt import OPENAI_USD_PER_MINUTE
from .post.base import FAILED, HELD, PLATFORM_NAMES, PLATFORMS, POSTED, PostError, PostResult
from .posting import Posting, day_and_time
from .sources import base
from .sources.twitch_chat import ChatAuthError, TwitchChat
from .sources.twitch_rec import TwitchRecorder
from .supervisor import supervise
from .telegram_bot import Button, TelegramFeed, clip_buttons, clip_message, morning_digest, rating_buttons
from .winjob import kill_children_on_exit

log = logging.getLogger(__name__)

JANITOR_EVERY = 30.0
STATUS_EVERY = 10.0
SUMMARY_EVERY = 60.0
PIPELINE_SLOTS = 2  # clips worked on at once
STALE_AFTER = 300.0  # a clip that has waited this long for a slot is old news; drop it
CATCH_UP_HOURS = 12  # how far back to look for passed clips that never reached the feed
CATCH_UP_CLIPS = 5  # ...and how many of them to send at once
FEED_RETRY_EVERY = 300.0
FEED_TRIES = 3  # sends attempted per clip before giving up on it
# Telegram or the posting service unreachable at start-up is tried again this often. Without these
# retries, a start during a network drop would leave Argus recording clips that never reach the feed
# or get posted, until it is restarted by hand.
CONNECT_RETRY_EVERY = 60.0
POST_CHECK_EVERY = 120.0  # how often posts that are not live yet are asked about
POST_GIVE_UP_AFTER = 2 * 3600.0
AUTO_POST_WITHIN = 2 * 3600.0  # a clip waiting its turn to post by itself is given up on at this age
AUTO_RETRY_MARGIN = 5.0  # seconds past the end of an account's gap before asking again
OUTRANKED_RETRY_S = 20.0  # a clip that let a better one go first asks again this soon
QUEUE_CONFIRM_S = 120.0  # a second tap within this long confirms a post that would sit in a platform's queue
QUEUE_EVERY = 30.0  # how often the dashboard's posting queue is looked at
AWAY_REMIND_AFTER = 12 * 3600  # a reminder once, in case the Away switch was left on
REVIEW_FAILURE_ALERT_EVERY = 3600.0  # failing reviews are announced at most this often
VIEWS_EVERY = 600.0  # how often posts are checked for a view-count reading that has come due
HEALTH_EVERY = 6 * 3600.0  # how often each account's recent views are looked at (argus/health.py)
# Between two readings. The posting service allows 60 requests a minute on its smallest plan, shared
# with the posting itself, so readings take at most a quarter of that and never crowd out a post.
VIEWS_PACE_S = 4.0
DIGEST_HOUR = 8  # local time of the morning message listing yesterday's posts


class StopRequested(Exception):
    """`python -m argus stop` asked this Argus to finish. It is a normal ending, not a failure."""


class Argus:
    def __init__(self, cfg: Config, *, record: bool = True):
        self.cfg = cfg
        self.record = record
        self.channels: dict[str, ChannelCfg] = {c.login: c for c in cfg.enabled_channels()}
        if not self.channels:
            raise SystemExit("No enabled channels in config.toml. Add at least one [[channels]] entry.")
        cfg.data_root.mkdir(parents=True, exist_ok=True)
        self.db = Database(cfg.db_path)
        self.channel_ids = self.db.sync_channels(cfg.channels)
        self.chat_log = ChatLog(cfg.chat_root)
        self.detectors = {login: SpikeDetector(login, cfg.detector) for login in self.channels}
        self.recorders: dict[str, TwitchRecorder] = {}
        self.pipeline: Pipeline | None = None
        self.budget: Budget | None = None
        if record:
            self.recorders = {
                login: TwitchRecorder(ch, cfg, self._on_recorder_state)
                for login, ch in self.channels.items() if ch.record
            }
        if self.recorders:
            self.pipeline = self._build_pipeline()
        self.chat = TwitchChat(
            self.channels, self._on_chat, hasher=make_hasher(cfg.data_root),
            nick=secret("TWITCH_CHAT_NICK"), token=secret("TWITCH_CHAT_TOKEN"),
        )
        self.started = time.time()
        self.counts: dict[str, Counter[str]] = {login: Counter() for login in self.channels}
        self._per_minute: dict[str, int] = {}
        self._last_counts: Counter[str] = Counter()
        self._jobs: set[asyncio.Task] = set()
        self._slots = asyncio.Semaphore(PIPELINE_SLOTS)
        self._alerts: list[str] = []
        self._alerts_sent = 0
        self._dropped: set[str] = set()  # channels whose drop has already been announced
        self._unreviewed_at: list[float] = []  # when clips were last made without a review, for the hourly limit
        self._budget_alert_day = ""
        self._usage_said: set[str] = set()  # allowance warnings already sent (argus/usage.py)
        self._review_failure_said = 0.0  # when failing reviews were last announced
        # Channel login -> the written-down rules of the paid campaign it is tied to.
        self.campaigns = {login: rules for login, ch in self.channels.items() if (rules := cfg.campaign_of(ch))}
        self.posting: Posting | None = None
        zernio_key = secret("ZERNIO_API_KEY")
        if zernio_key:
            from .post.zernio import ZernioPoster

            self.posting = Posting(self.db, ZernioPoster(zernio_key), campaigns=self.campaigns, pages=cfg.pages,
                                   never_post=frozenset(c.login for c in cfg.channels if c.never_post))
        self._auto_lock = asyncio.Lock()  # automatic posts go one clip at a time, so the account caps hold
        # Clips waiting for their turn to post by themselves: clip -> (how good it is, the platforms it
        # is waiting for, when it gives up). The best one waiting takes an account's next turn.
        self._auto_waiting: dict[int, tuple[tuple, frozenset[str], float]] = {}
        self._auto_said: set[int] = set()  # clips already told they are in line
        self._closed_said: dict[str, float] = {}  # platform -> the closing time the owner has been told about
        self._queue_asked: dict[int, float] = {}  # clip -> when its tap was answered with "this would be queued"
        self._paid_stt_lock = threading.Lock()
        self._paid_stt_day = ""  # the day the owner was last told the paid transcription had taken over
        self._feed_lock = asyncio.Lock()  # one upload to the feed at a time, and never the same clip twice
        self._feed_tries: Counter[int] = Counter()
        self.telegram: TelegramFeed | None = None
        token = secret("TELEGRAM_BOT_TOKEN")
        if token:
            chat = secret("TELEGRAM_CHAT_ID") or ""
            self.telegram = TelegramFeed(
                token, self.db, chat_id=int(chat) if chat.lstrip("-").isdigit() else None,
                status_text=self.status_text, today_text=self.today_text, top_text=self.top_text,
                on_mute=self.mute, on_action=self._telegram_action, on_away=self.set_away,
                on_lined_up_only=self.set_lined_up_only,
                on_connect=self._catch_up, buttons_for=self._buttons,
            )

    @property
    def posting_connected(self) -> bool:
        """True once the posting service has answered and has at least one account to post to."""
        return self.posting is not None and self.posting.connected

    def _paused(self) -> bool:
        """Nothing posts by itself while paused, and it is paused until the owner sends /resume.
        Without a working feed the owner cannot see what is going out, so that counts as paused too."""
        if self.telegram is None or not self.telegram.ready:
            return True
        return self.telegram.paused

    def _build_pipeline(self) -> Pipeline:
        sync_fonts(self.cfg.data_root)
        encoder = pick_encoder(self.cfg.tools.ffmpeg)
        transcriber = None
        captions = "OFF (no GROQ_API_KEY)"
        if secret("GROQ_API_KEY"):
            from .pipeline.stt import FallbackTranscriber, GroqTranscriber

            transcriber = FallbackTranscriber(GroqTranscriber(), self._backup_transcriber)
            captions = ("on (Groq; OpenAI takes over when Groq's allowance runs out)" if secret("OPENAI_API_KEY") else
                        "on (Groq only: no OPENAI_API_KEY yet for the paid fallback)")
        elif secret("OPENAI_API_KEY"):
            transcriber = self._backup_transcriber()
            captions = "on (OpenAI, paid by the minute)"
        reviewer = None
        if secret("ANTHROPIC_API_KEY"):
            self.budget = Budget(self.db, self.cfg.review)
            reviewer = Reviewer(self.cfg.review, self.budget)
        log.info(
            "pipeline: encoder %s, captions %s, AI review %s",
            encoder,
            captions,
            f"on (cap ${self.budget.cap_usd:.2f} a day)" if reviewer else "OFF (no ANTHROPIC_API_KEY)",
        )
        return Pipeline(self.cfg, encoder=encoder, transcriber=transcriber, reviewer=reviewer)

    def _backup_transcriber(self):
        """The paid transcription service, if there is a key for it. `.env` is read again first, so a
        key pasted in while Argus is running is used without a restart."""
        load_env()
        key = secret("OPENAI_API_KEY")
        if not key:
            return None
        from .pipeline.stt import OpenAITranscriber

        log.info("transcription: the paid fallback (OpenAI) is ready")
        return OpenAITranscriber(key, on_use=self._paid_transcription_used)

    def _paid_transcription_used(self, seconds: float) -> None:
        """Keep the day's total of paid transcription, and say so the first time each day. Called from a pipeline thread."""
        day = time.strftime("%Y-%m-%d")
        with self._paid_stt_lock:
            key = f"paid_stt_seconds:{day}"
            self.db.set_setting(key, f"{float(self.db.get_setting(key) or 0) + seconds:.1f}")
            first = self._paid_stt_day != day
            self._paid_stt_day = day
        if first:
            self._alerts.append("Groq's free transcription has run out for now, so captions are coming from OpenAI, the paid "
                                "fallback (about 0.6 cents a minute of audio). /status shows the day's total.")

    # Callbacks --------------------------------------------------------------------
    def _on_chat(self, ev: ChatEvent) -> None:
        self.chat_log.write(ev)
        detector = self.detectors.get(ev.channel)
        if detector is not None:
            detector.add(ev)

    def _on_recorder_state(self, login: str, state: str, detail: str) -> None:
        # Called from a recorder thread. SQLite access is behind a lock, so this is safe.
        ch = self.channels.get(login)
        if ch is not None:
            self.db.set_channel_status(self.channel_ids[ch.key], state)
        if state == base.DROPPED:
            if login not in self._dropped:  # it is tried again every half hour: say so once, not each time
                self._dropped.add(login)
                self._alerts.append(f"{login} was dropped: {detail}. Argus will try it again every 30 minutes.")
        elif state in (base.LIVE, base.WAITING):
            self._dropped.discard(login)  # working again; a later drop is news once more

    # Main loop --------------------------------------------------------------------
    async def run(self) -> None:
        if kill_children_on_exit():
            log.debug("child processes are tied to this one")
        chat_only = [login for login in self.channels if login not in self.recorders]
        log.info("Argus starting. Recording %d channel(s): %s", len(self.recorders), ", ".join(self.recorders) or "none")
        if chat_only:
            log.info("Chat only, no video, for %d channel(s): %s", len(chat_only), ", ".join(chat_only))
        for recorder in self.recorders.values():
            recorder.start()
        feed_started = self.telegram is not None and await self._start_telegram()
        tasks = [
            asyncio.create_task(supervise("chat", self.chat.run, fatal=(ChatAuthError,), on_give_up=self._chat_gave_up)),
            asyncio.create_task(supervise("ticker", self._ticker)),
            asyncio.create_task(supervise("janitor", self._janitor)),
            asyncio.create_task(supervise("status", self._status)),
        ]
        tasks.append(asyncio.create_task(self._stop_watch()))  # not supervised: its ending ends the run
        if feed_started:
            tasks.append(asyncio.create_task(supervise("feed", self._feed_retry)))
        elif self.telegram is not None:  # unreachable, not refused: keep trying, then run the feed
            tasks.append(asyncio.create_task(supervise("feed", self._feed_when_reachable)))
        if await self._connect_posting():
            tasks.append(asyncio.create_task(supervise("posting-connect", self._posting_when_reachable)))
        if self.telegram is not None and self.telegram.ready:
            # One line on every start, so a restart (or a reboot) never goes unnoticed. Sent without a
            # sound: several restarts in an evening of changes should not buzz the phone each time.
            await self.telegram.send_text("Argus has started.\n\n" + self.status_text(), silent=True)
        if self.posting is not None:
            tasks.append(asyncio.create_task(supervise("posts", self._post_watch)))
            tasks.append(asyncio.create_task(supervise("digest", self._digest)))
            tasks.append(asyncio.create_task(supervise("views", self._views_watch)))
            tasks.append(asyncio.create_task(supervise("queue", self._queue_watch)))
        if self.cfg.dashboard.enabled:
            tasks.append(asyncio.create_task(supervise("dashboard", self._dashboard)))
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            for job in list(self._jobs):
                job.cancel()
            if self.telegram is not None:
                try:
                    await asyncio.wait_for(self.telegram.stop(), timeout=10)
                except (Exception, asyncio.CancelledError):
                    pass
            self.shutdown()

    async def _stop_watch(self) -> None:
        """Finish when asked to with `python -m argus stop`, which leaves a small file for this to find."""
        self.cfg.stop_path.unlink(missing_ok=True)  # one left over from an earlier run must not stop this one
        while not self.cfg.stop_path.exists():
            await asyncio.sleep(2.0)
        self.cfg.stop_path.unlink(missing_ok=True)
        log.info("asked to stop with `python -m argus stop`")
        raise StopRequested

    def shutdown(self) -> None:
        log.info("stopping")
        for recorder in self.recorders.values():
            recorder.stop()
        for recorder in self.recorders.values():
            recorder.join(timeout=15)
        self.chat_log.close()
        self._write_status(stopped=True)
        self.db.close()

    def _chat_gave_up(self, name: str, error: BaseException) -> None:
        self._alerts.append(f"Twitch chat login was refused ({error}). Set TWITCH_CHAT_NICK and TWITCH_CHAT_TOKEN in .env.")

    async def _ticker(self) -> None:
        """Once a second, just after the second turns, let every detector catch up."""
        while True:
            now = time.time()
            await asyncio.sleep(1.0 - (now % 1.0) + 0.05)
            now = time.time()
            # Every second, so that when many listed channels go live at once the extra ones are
            # parked almost at once and do not all pull video down together.
            self._balance_recorders()
            moments = [m for detector in self.detectors.values() for m in detector.tick(now)]
            moments.extend(self._injected(now))
            for moment in moments:
                job = asyncio.create_task(self._handle_moment(moment))
                self._jobs.add(job)
                job.add_done_callback(self._job_done)

    def _injected(self, now: float) -> list[Moment]:
        """Moments asked for by hand with `python -m argus inject`: one small file per request."""
        folder = self.cfg.inject_root
        if not folder.exists():
            return []
        moments: list[Moment] = []
        for request in folder.iterdir():
            login = request.name
            try:
                request.unlink()
            except OSError:
                continue
            if login not in self.recorders:
                log.warning("inject: %s is not a recorded channel", login)
                continue
            log.info("%s: moment requested by hand", login, extra={"channel": login})
            moments.append(Moment(
                channel=login, onset_ts=now - 14, peak_ts=now - 10, close_ts=now - 4,
                z_peak=0.0, score_peak=0.0, baseline=0.0, unique_chatters=0,
                chat_sample=self.detectors[login].recent_texts(now - 30),
            ))
        return moments

    def _job_done(self, job: asyncio.Task) -> None:
        self._jobs.discard(job)
        if not job.cancelled() and job.exception() is not None:
            log.error("moment job failed", exc_info=job.exception())

    async def _janitor(self) -> None:
        keep = self.cfg.recorder.buffer_minutes * 60
        last_chat_clean = last_footage_clean = 0.0
        while True:
            if time.time() - last_footage_clean > 3600:
                await asyncio.to_thread(self._clean_old_footage)
                last_footage_clean = time.time()
            # Every buffer folder, not only the channels being recorded now, so footage left
            # behind by an earlier run or a removed channel also ages out.
            for folder in await asyncio.to_thread(self._buffer_folders):
                index = SegmentIndex(folder, segment_seconds=self.cfg.recorder.segment_seconds)
                await asyncio.to_thread(index.clean, keep)
            if time.time() - last_chat_clean > 6 * 3600:
                removed = await asyncio.to_thread(self.chat_log.clean)
                if removed:
                    log.info("deleted %d chat log file(s) older than 14 days", removed)
                last_chat_clean = time.time()
            await asyncio.sleep(JANITOR_EVERY)

    def _clean_old_footage(self) -> None:
        """Delete footage past its time (argus/cleanup.py has the rule). Never stops the janitor."""
        keep = self.cfg.keep
        try:
            removals = cleanup.plan(self.cfg.clips_root, now=time.time(), raw_days=keep.raw_days,
                                    clip_days=keep.clip_days, posted=self.db.posted_clip_folders())
            done, freed = cleanup.carry_out(removals, self.cfg.clips_root)
        except Exception:
            log.exception("could not clean up old footage; trying again in an hour")
            return
        if done:
            log.info("deleted old footage: %d folder(s) or raw file(s), %.1f GB freed (raw footage after %g days "
                     "unless its clip was posted, everything after %g days)", done, freed / 1e9, keep.raw_days, keep.clip_days)

    def _buffer_folders(self) -> list[Path]:
        root = self.cfg.buffer_root
        if not root.exists():
            return []
        return [channel for platform in root.iterdir() if platform.is_dir()
                for channel in platform.iterdir() if channel.is_dir()]

    async def _status(self) -> None:
        last_summary = time.monotonic()
        while True:
            await asyncio.sleep(STATUS_EVERY)
            if time.monotonic() - last_summary >= SUMMARY_EVERY:
                elapsed = time.monotonic() - last_summary
                last_summary = time.monotonic()
                counts = Counter(self.chat.counts)
                self._per_minute = {
                    login: round((counts[login] - self._last_counts[login]) * 60 / elapsed)
                    for login in self.channels
                }
                self._last_counts = counts
                for login in self.channels:
                    snap = self._recorder_snapshot(login)
                    last = self.detectors[login].last
                    c = self.counts[login]
                    log.info(
                        "%-16s %-10s buffer %4.0fs | chat %4d/min score %5.1f normal %5.1f z %5.2f | "
                        "moments %d clips %d rejected %d dropped %d",
                        login, snap["state"], snap["buffer_seconds"], self._per_minute.get(login, 0),
                        last.get("score", 0.0), last.get("baseline", 0.0), last.get("z", 0.0),
                        c["moments"], c["rendered"], c["rejected"] + c["screened_out"], c["dropped"] + c["failed"],
                    )
                self._usage_watch()
            await asyncio.to_thread(self._write_status)
            while self.telegram is not None and self.telegram.ready and self._alerts_sent < len(self._alerts):
                if not await self.telegram.send_text("Alert: " + html.escape(self._alerts[self._alerts_sent])):
                    break
                self._alerts_sent += 1

    # One streamer switched off from the phone ---------------------------------------------
    def _muted(self, login: str) -> bool:
        return bool(self.db.get_setting(f"muted:{login}"))

    def mute(self, name: str, reason: str = "", *, on: bool = True) -> str:
        """What /mute and /unmute do, and the reply. Muting stops one streamer's clips posting by
        themselves at once, with no restart, and is written to takedowns.md in the data folder.

        Meant for a takedown or a complaint that arrives while the owner is away from the PC. Before this,
        the only option from a phone was /pause, which stops every streamer.
        """
        muted = {key.split(":", 1)[1]: value for key, value in self.db.settings_starting("muted:").items()}
        login = name.strip().lower().lstrip("@")
        if not login:
            now = ", ".join(f"{who} (since {since.split('|')[0]})" for who, since in muted.items()) or "nobody"
            return (f"Muted now: {now}.\nSend /mute and a streamer's name to stop that streamer's clips posting by "
                    "themselves, for example after a takedown: /mute <name> takedown from their agency. "
                    "/unmute and the name switches it back on.")
        if login not in self.channels:
            return f"There is no streamer called {login} on the list. On the list: {', '.join(self.channels)}."
        when = time.strftime("%a %d %b %Y %H:%M")
        reason = " ".join(reason.split())[:300]
        if on:
            if login in muted:
                return f"{login} is already muted (since {muted[login].split('|')[0]}). /unmute {login} switches it back on."
            self.db.set_setting(f"muted:{login}", f"{when}|{reason}")
            entry = f"- {when}: {login} muted from Telegram. Reason: {reason or 'none given'}"
            reply = (f"{login} is muted. Its clips will not post by themselves; they still arrive here and the buttons "
                     f"still work. If a platform took a clip down, do not post that clip again. /unmute {login} switches "
                     "it back on.")
        else:
            if login not in muted:
                return f"{login} is not muted."
            self.db.set_setting(f"muted:{login}", "")
            entry = f"- {when}: {login} unmuted from Telegram."
            reply = f"{login} is unmuted. Its passing clips post by themselves again."
        log.warning("%s", entry[2:], extra={"channel": login})
        try:
            with (self.cfg.data_root / "takedowns.md").open("a", encoding="utf-8") as record:
                record.write(entry + "\n")
        except OSError:
            log.exception("could not write to takedowns.md")
        return reply

    def _usage_watch(self) -> None:
        """Alert when an allowance passes 70% or 90%: the day's AI cap, the Anthropic credit, Groq's audio.
        A fault here must never stop the status loop."""
        try:
            found = usage.readings(self.db, self.cfg.review, self.cfg.usage)
            if secret("OPENAI_API_KEY"):
                # The paid fallback takes over when Groq runs out, so Groq's allowance is nothing to act
                # on, so its warnings are left out.
                found = [r for r in found if r.kind != "audio"]
            # What has been said is kept in the database: before, every restart said it all again.
            if not self._usage_said:
                self._usage_said.update(k.split(":", 1)[1] for k in self.db.settings_starting("usage_said:"))
            before = set(self._usage_said)
            self._alerts.extend(usage.warnings(found, self._usage_said))
            for key in self._usage_said - before:
                self.db.set_setting(f"usage_said:{key}", "1")
        except Exception:
            log.exception("the usage check failed")

    def _review_failed(self, reason: str) -> None:
        """A clip came out without a review because the review itself failed. Said at most once an hour."""
        now = time.time()
        if now - self._review_failure_said >= REVIEW_FAILURE_ALERT_EVERY:
            self._review_failure_said = now
            self._alerts.append(usage.review_failure(reason))

    def _balance_recorders(self) -> None:
        """Keep at most `max_live` streams recording: the ones nearest the top of config.toml."""
        limit = self.cfg.recorder.max_live
        ranked = [(login, recorder.state, recorder.parked) for login, recorder in self.recorders.items()]
        to_park, to_unpark = base.plan_slots(ranked, limit)
        for login in to_park:
            self.recorders[login].park()
            log.info("%s: parked. %d channels higher up config.toml are being recorded, which is the limit (max_live)",
                     login, limit, extra={"channel": login})
        for login in to_unpark:
            self.recorders[login].unpark()
            log.info("%s: a recording place is free, so it is being checked again", login, extra={"channel": login})

    # What the Telegram feed shows and does ------------------------------------------------
    def status_text(self) -> str:
        recording = ", ".join(f"{login} {recorder.state}" for login, recorder in self.recorders.items()) or "nothing"
        chat_only = len(self.channels) - len(self.recorders)
        totals = Counter()
        for counts in self.counts.values():
            totals.update(counts)
        if self.posting is None:
            posting = "not connected yet (no Zernio key)"
        elif not self.posting_connected:
            posting = "not connected (Zernio has no accounts, or could not be reached)"
        else:
            state = "paused" if self._paused() else ("lined-up only" if self.lined_up_only else "on")
            posting = f"{state} ({self.posting.describe()})"
        lines = [
            f"<b>Argus is running</b> (up {(time.time() - self.started) / 3600:.1f} hours)",
            f"Recording: {html.escape(recording)}",
            f"Chat only: {chat_only} channel(s)",
            f"Since start: {totals['moments']} moment(s), {totals['rendered']} clip(s), "
            f"{totals['rejected'] + totals['screened_out']} rejected, {totals['dropped'] + totals['failed']} dropped",
            f"Posting: {posting}",
        ]
        if self.budget is not None:
            lines.append(f"AI review today: ${self.budget.spent():.2f} of ${self.budget.cap_usd:.2f}")
        for reading in usage.readings(self.db, self.cfg.review, self.cfg.usage):
            if reading.kind == "ai_credit":
                lines.append(f"AI review in all: ${reading.used:.2f} of ${reading.limit:.0f} credit ({reading.share:.0%})")
            elif reading.kind == "audio":
                lines.append(f"Transcription, last 24 h: {reading.share:.0%} of Groq's daily allowance")
        paid = float(self.db.get_setting(f"paid_stt_seconds:{time.strftime('%Y-%m-%d')}") or 0)
        if paid:
            lines.append(f"Paid transcription today (OpenAI): {paid / 60:.0f} min, about ${paid / 60 * OPENAI_USD_PER_MINUTE:.2f}")
        lines += self.account_lines()
        return "\n".join(lines)

    def account_lines(self) -> list[str]:
        """One line for each account that is not simply open: closed, resting, warming up, or given up on."""
        lines: list[str] = []
        if self.posting_connected:
            for page, platform, account in self.posting.slots():
                closed = self.posting.closed_until(platform, page)
                name = PLATFORM_NAMES.get(platform, platform) + (f" ({page} page)" if self.posting.pages else "")
                if account is not None and health.retired(self.db, account["id"]):
                    lines.append(f"{name}: Argus no longer posts there by itself (not shown to anyone after a rest)")
                    continue
                if account is not None and health.resting(self.db, account["id"]) and closed > time.time():
                    lines.append(f"{name}: resting until {day_and_time(closed)} (its posts stopped being shown)")
                    continue
                if closed > time.time():
                    lines.append(f"{name}: closed until {day_and_time(closed)} (it refused posts and said how long to wait)")
                    continue
                warm = health.warmup_cap(self.db, account["id"], self.cfg.posting) if account is not None else 0
                if warm:
                    until = health.warmup_until(self.db, account["id"], self.cfg.posting)
                    lines.append(f"{name}: warming up, {warm} a day until {day_and_time(until)}")
        return lines

    def today_text(self) -> str:
        midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
        states = self.db.clip_states_since(midnight)
        if not states:
            made = "No clips yet today."
        else:
            made = "Today: " + ", ".join(f"{n} {state.replace('_', ' ')}" for state, n in sorted(states.items()))
        lines = [made]
        if self.posting_connected:
            posted = self.db.posts_between(midnight, time.time() + 1)
            lines.append(f"Posted today: {len(posted)}" if posted else "Nothing posted today.")
        if self.budget is not None:
            lines.append(f"AI review: ${self.budget.spent():.2f} of ${self.budget.cap_usd:.2f}")
        return "\n".join(lines)

    async def _telegram_action(self, action: str, clip_id: int, platform: str) -> str:
        clip = self.db.clip(clip_id)
        if clip is None:
            return "That clip is no longer on record."
        if action == "skip":
            self.db.update_clip(clip_id, state="skipped")
            return "Skipped. It will not be posted."
        if action in ("good", "bad"):
            self.db.update_clip(clip_id, rating=action)
            return "Noted as a good clip." if action == "good" else "Noted as a miss."
        if not self.posting_connected:
            return "Posting is not connected yet. Save the video and post it by hand."
        ch = self.channels.get(clip["login"])
        if ch is None:
            return f"{clip['login']} is no longer in config.toml, so its clips cannot be posted from here."
        # A tap is the owner saying "post this", having been sent the video. "approve" means "Post to
        # all": every platform whose account for this clip's page is connected and open, TikTok included,
        # because the tap is the owner's, on a clip they were sent.
        if action == "post":
            wanted = [platform] if platform in self.posting.waiting(clip_id) else []
        else:
            wanted = self.posting.available(clip_id)
        if not wanted:
            return "Nothing left to post for this clip."
        return self.post_when_free(clip_id, wanted)

    def post_when_free(self, clip_id: int, platforms: list[str]) -> str:
        """Post a clip the owner chose, each platform at its account's next turn: at once when that account
        is free, otherwise lined up. Two posts must never go out on one account at the same time, but
        different accounts may. The queue is
        what enforces it: one post per account per turn, the gap ([posting] min_gap_minutes) between
        them, the daily limits, and the best clip first."""
        if self.too_old(clip_id) > 0:
            cfg = self.cfg.posting
            return (f"Too old to post: a clip goes out at most {cfg.max_age_hours:g} hours after its moment "
                    f"({cfg.max_age_hours_strong:g} hours if it scored 8 or more).")
        page = self.posting.page_of(clip_id)
        now = time.time()
        said: list[str] = []
        cross = self.cross_wait(clip_id, now)  # one platform at a time ([posting] cross_post_gap_minutes)
        for platform in platforms:
            self.db.queue_remove(clip_id, platform)  # an "auto" row would never post to TikTok: make it a tap
            self.db.queue_add(clip_id, platform, mode="tap")
            account = self.posting.account_for(platform, page)
            ahead = 0
            for row in self.db.queued(platform):
                if row["clip_id"] == clip_id:
                    break
                other = self.posting.account_for(platform, self.posting.page_of(row["clip_id"]))
                if account is not None and other is not None and other["id"] == account["id"]:
                    ahead += 1
            turn = max(self.next_turn(platform, page=page), cross)
            name = PLATFORM_NAMES[platform].split()[0]
            if self._paused():
                said.append(f"{name}: lined up, goes out after /resume")
            elif turn <= now + 30 and not ahead:
                said.append(f"{name}: now")
                cross = now + self.cfg.posting.cross_post_gap_minutes * 60
            else:
                more = f", {ahead} better clip{'s' if ahead > 1 else ''} first" if ahead else ""
                said.append(f"{name}: next turn about {day_and_time(max(turn, now))}{more}")
        self._spawn(self._queue_round())
        return "; ".join(said) + ". Links follow here."

    def _queue_warning(self, clip_id: int, platform: str) -> str | None:
        """What to say, on the first tap, when a post would sit in a platform's queue and not go out. None when it would go out now.

        Only TikTok has such a queue: 15 videos in any 24 hours, and Zernio holds the rest. A second
        tap within two minutes sends the post into the queue all the same: it is the owner's call.
        Shown as a pop-up, which holds 190 characters.
        """
        account = self.posting.account_for(platform, self.posting.page_of(clip_id)) if platform == "tiktok" else None
        if account is None:
            return None
        now = time.time()
        live = [row["posted_at"] for row in self.db.query(
            "SELECT posted_at FROM posts WHERE account_id = ? AND status = 'posted' AND posted_at > ?", (account["id"], now - 86400))]
        queued = self.db.query("SELECT COUNT(*) AS n FROM posts WHERE account_id = ? AND status = 'held'", (account["id"],))[0]["n"]
        when = next_slot(live, queued, now)
        if when <= now + 60:
            return None
        if now - self._queue_asked.pop(clip_id, 0.0) <= QUEUE_CONFIRM_S:
            return None  # the second tap
        self._queue_asked[clip_id] = now
        ahead = f", {queued} more queued" if queued else ""
        return (f"TikTok is full ({TIKTOK_VIDEOS_A_DAY} videos in 24 hours{ahead}). This one would go out about "
                f"{day_and_time(when)}. Tap again within 2 minutes to queue it anyway.")

    def _buttons(self, clip_id: int) -> list[list[Button]]:
        """The buttons a clip's message should have right now."""
        clip = self.db.clip(clip_id)
        if clip is None or clip["state"] != "rendered":
            return []
        rows = clip_buttons(clip_id, self.posting.available(clip_id)) if self.posting_connected else []
        if clip["rating"] is None:
            rows = rows + rating_buttons(clip_id)
        return rows

    def _spawn(self, work) -> None:
        job = asyncio.ensure_future(work)
        self._jobs.add(job)
        job.add_done_callback(self._job_done)

    # Posting ----------------------------------------------------------------------------
    async def _connect_posting(self, *, quiet: bool = False) -> bool:
        """Read the posting service's accounts. True if it could not be reached, so it is worth trying again;
        a service that answers with no accounts is not tried again (that needs the owner, then a restart)."""
        if self.posting is None:
            log.info("posting: off (no ZERNIO_API_KEY in .env). Finished clips wait to be posted by hand")
            return False
        try:
            accounts = await asyncio.to_thread(self.posting.connect)
        except Exception as e:  # a bad key or no network must not stop the recorders
            reason = str(e) if isinstance(e, PostError) else f"{type(e).__name__}: {str(e)[:200]}"
            if not quiet:
                log.error("posting: could not connect (%s). Trying again every minute; meanwhile nothing posts", reason)
                self._alerts.append(f"Posting is not connected: {reason}. Argus keeps trying.")
            return True
        if not accounts:
            log.warning("posting: the Zernio key works, but no YouTube, Instagram or TikTok account is connected there")
            self._alerts.append("Posting: no accounts are connected in Zernio yet.")
            return False
        log.info("posting: connected to %s. Automatic posting stays off until /resume is sent in Telegram",
                 self.posting.describe())
        return False

    async def _posting_when_reachable(self) -> None:
        """Try the posting service again until it answers. Ends once it has."""
        while await self._connect_posting(quiet=True):
            await asyncio.sleep(CONNECT_RETRY_EVERY)
        if self.posting_connected:
            self._alerts.append(f"Posting is connected again: {self.posting.describe()}.")
        await asyncio.Event().wait()  # done; returning would make the supervisor run it (and connect) again

    async def _start_telegram(self) -> bool:
        """Start the feed. False if it could not: a refused token ends the feed for this run; anything else
        (no network) leaves it to be tried again."""
        try:
            await self.telegram.start()
            return True
        except Exception as e:  # a bad token or no network must not stop the recorders
            # Only the kind of error is logged: for a rejected token the library's message contains the token.
            if type(e).__name__ == "InvalidToken":
                log.error("Telegram feed could not start (Telegram rejected the bot token: check TELEGRAM_BOT_TOKEN "
                          "in .env); carrying on without it")
                await self.telegram.stop()
                self.telegram = None
                return False
            log.error("Telegram feed could not start (%s); trying again every minute", type(e).__name__)
            await self.telegram.stop()  # clear the half-started library, so the next try starts clean
            return False

    async def _feed_when_reachable(self) -> None:
        """Keep trying to start the feed; once it is up, say so and carry on as the feed task."""
        while True:
            await asyncio.sleep(CONNECT_RETRY_EVERY)
            if self.telegram is None:
                await asyncio.Event().wait()  # given up for this run; returning would only be restarted
            try:
                await self.telegram.start()
                break
            except Exception as e:
                if type(e).__name__ == "InvalidToken":
                    log.error("Telegram rejected the bot token: check TELEGRAM_BOT_TOKEN in .env")
                    await self.telegram.stop()
                    self.telegram = None
                    await asyncio.Event().wait()
                await self.telegram.stop()
        log.info("Telegram feed reached after a failed start")
        await self.telegram.send_text("Argus is connected to Telegram again (it could not be reached when Argus "
                                      "started).\n\n" + self.status_text(), silent=True)
        await self._feed_retry()

    async def _post_many(self, clip_id: int, ch: ChannelCfg, platforms: list[str], *, mode: str, seen_by_owner: bool) -> None:
        """Post one clip to several platforms at once, say what came of each, and bring its buttons up to date."""
        results = await asyncio.gather(*(
            asyncio.to_thread(self.posting.send, clip_id, platform, ch, mode=mode, seen_by_owner=seen_by_owner)
            for platform in platforms
        ))
        for platform, result in zip(platforms, results):
            await self._report_post(clip_id, ch, platform, result)
        await self._refresh_buttons(clip_id)

    # Lined-up only ------------------------------------------------------------------------------
    @property
    def lined_up_only(self) -> bool:
        """Only what the owner lined up posts. Argus posts nothing new by itself: passing clips wait for a tap.
        Meant for when nobody is watching the feed. Unlike /pause, the line-up keeps going."""
        return self.db.get_setting("lined_up_only", "") == "1"

    def set_lined_up_only(self, on: bool) -> str:
        self.db.set_setting("lined_up_only", "1" if on else "")
        if on:
            return ("Lined-up only. What you've lined up keeps posting one at a time; Argus posts nothing new by "
                    "itself. New clips still arrive here for a tap. Send /auto to switch automatic posting back on.")
        return "Automatic posting is back on: passing clips post by themselves again, within the usual limits."

    # The Away switch ----------------------------------------------------------------------------
    @property
    def away(self) -> bool:
        """While the owner is away, paid-campaign clips wait instead of posting: each link has to be
        submitted to its campaign within 30 minutes of going live, and nobody is there to do it."""
        return self.db.get_setting("away", "") == "1"

    def set_away(self, on: bool) -> str:
        """Switch Away on or off. Returns what to tell him."""
        if on:
            self.db.set_setting("away", "1")
            self.db.set_setting("away_since", f"{time.time():.0f}")
            self.db.set_setting("away_reminded", "")
            return ("Away. Clips from paid campaigns now wait instead of posting, so none go out while you can't submit "
                    "them. Other streamers post as normal. Send /here when you're back.")
        self.db.set_setting("away", "")
        waiting = {r["clip_id"] for r in self.db.queued()
                   if (ch := self.channels.get(r["login"])) is not None and ch.campaign}
        if not waiting:
            return "Welcome back. No campaign clips were waiting."
        return (f"Welcome back. {len(waiting)} campaign clip{'s' if len(waiting) != 1 else ''} lined up. They post one "
                "at a time, best first, each with its submit link, so have the campaign's submit page open.")

    async def _away_reminder(self) -> None:
        if not self.away or self.telegram is None or self.db.get_setting("away_reminded", ""):
            return
        try:
            since = float(self.db.get_setting("away_since", "0") or 0)
        except ValueError:
            since = 0.0
        if since and time.time() - since > AWAY_REMIND_AFTER:
            self.db.set_setting("away_reminded", "1")
            await self.telegram.send_text("You've been marked away for over 12 hours, so campaign clips are still waiting. "
                                          "Send /here when you're back.")

    def _outranked(self, clip_id: int, rank: tuple, slot: tuple, now: float) -> bool:
        """True when a better clip is waiting for its turn on this account (platform, account id). Clips that
        score the same do not outrank each other."""
        return any(other != clip_id and slot in platforms and give_up > now and theirs > rank
                   for other, (theirs, platforms, give_up) in self._auto_waiting.items())

    async def _auto_post(self, clip_id: int, ch: ChannelCfg, review: Review | None, reviewed: bool,
                         layout: str | None = None) -> None:
        """Post a finished clip without a tap, if every rule allows it.

        An account posts by itself at most once every `[posting] min_gap_minutes`. A clip with only that in its way is
        asked about again when the gap has passed, so it still goes out with nobody looking. Every
        rule is checked afresh then: a pause, a Skip tap or a post made by hand in the meantime all count.

        When several clips are waiting for the same account, the best takes the turn (the review's
        score, then how sure it was) and the others wait for the next. The pace is kept deliberately slow.

        A platform that has refused posts and said how long to wait is left alone until then.
        """
        if not self.posting_connected:
            return
        retry_in = gap_wait = 0.0
        wants: set[str] = set()
        rank = (review.score, review.confidence) if review is not None else (0, 0.0)
        async with self._auto_lock:
            decision = clip_gate(channel=ch, review=review, reviewed=reviewed, cfg=self.cfg.review, paused=self._paused(),
                                 campaign=self.campaigns.get(ch.login), layout=layout, muted=self._muted(ch.login))
            if not decision.auto or self.lined_up_only:
                self._auto_waiting.pop(clip_id, None)
                return
            if ch.campaign and self.away:
                # Held for when he is back, best first, so the link can still be submitted in time.
                held = [p for p in self.posting.waiting(clip_id)
                        if p not in TAP_ONLY_PLATFORMS and self.db.queue_add(clip_id, p, mode="auto")]
                self._auto_waiting.pop(clip_id, None)
                if held and self.telegram is not None:
                    await self.telegram.send_text(
                        f"Clip {clip_id} ({html.escape(ch.campaign)}) is waiting until you're back, so its link can be "
                        "submitted in time. Send /here when you are.")
                return
            clip = self.db.clip(clip_id)
            now = time.time()
            age = now - clip["created_at"] if clip is not None else 0.0
            go: list[str] = []
            capped: list[str] = []
            page = self.posting.page_of(clip_id)
            for platform in self.posting.waiting(clip_id):
                if platform in TAP_ONLY_PLATFORMS:
                    continue
                if self.posting.closed_until(platform, page) > now:
                    continue  # it said when to come back, and the owner was told when it closed
                account = self.posting.account_for(platform, page)
                if account is None:
                    continue
                if health.retired(self.db, account["id"]):
                    continue  # Argus stopped posting there by itself (argus/health.py); a tap still can
                if self.warm_cap(platform, page) or (self.cfg.posting.cross_post_gap_minutes > 0
                                                     and (go or self.cross_wait(clip_id, now) > now)):
                    # Warming up: its few turns a day go to the best clip waiting when each comes round,
                    # so the clip joins the queue instead of taking the next turn first-come. And a clip
                    # already going to one platform reaches the next one later, through the queue.
                    if self.db.queue_add(clip_id, platform, mode="auto"):
                        log.info("clip %d lined up for %s (%s)", clip_id, platform,
                                 "warming up" if self.warm_cap(platform, page) else "one platform at a time")
                    continue
                slot = (platform, account["id"])
                cap = account_gate(self.db, account["id"], platform, daily_cap=self.cap_for(platform, page),
                                   min_gap_s=self.gap_for(platform, page))
                if cap.auto and self._outranked(clip_id, rank, slot, now):
                    # The better clip is about to take this turn. Ask again once it has: the gap will
                    # have started afresh, and this clip waits for the turn after.
                    if age + OUTRANKED_RETRY_S <= AUTO_POST_WITHIN:
                        retry_in = max(retry_in, OUTRANKED_RETRY_S)
                        wants.add(slot)
                    else:
                        capped.append(f"{PLATFORM_NAMES[platform]}: better clips took its turns")
                elif cap.auto:
                    go.append(platform)
                elif cap.retry_s and age + cap.retry_s <= AUTO_POST_WITHIN:
                    retry_in = max(retry_in, cap.retry_s)
                    gap_wait = max(gap_wait, cap.retry_s)
                    wants.add(slot)
                else:
                    capped.append(f"{PLATFORM_NAMES[platform]}: {cap.reasons[0]}")
            if self.telegram is not None:
                if capped:
                    await self.telegram.send_text(
                        html.escape(f"Clip {clip_id} was held back. " + "; ".join(capped) + ". Tap Approve to post it anyway."))
                if gap_wait and clip_id not in self._auto_said:  # said once, however many turns it waits
                    self._auto_said.add(clip_id)
                    await self.telegram.send_text(
                        f"Clip {clip_id} is in line to post by itself in about {max(1, round(gap_wait / 60))} minutes: "
                        f"an account posts at most once every {self.cfg.posting.min_gap_minutes:g} minutes, "
                        "and the best clip waiting goes first.")
            if go:
                await self._post_many(clip_id, ch, go, mode="auto", seen_by_owner=False)
        if retry_in:
            give_up = (clip["created_at"] if clip is not None else now) + AUTO_POST_WITHIN
            self._auto_waiting[clip_id] = (rank, frozenset(wants), give_up)
            self._spawn(self._auto_post_later(retry_in + AUTO_RETRY_MARGIN, clip_id, ch, review, reviewed, layout))
        else:
            self._auto_waiting.pop(clip_id, None)
            self._auto_said.discard(clip_id)

    async def _auto_post_later(self, delay: float, clip_id: int, ch: ChannelCfg, review: Review | None, reviewed: bool,
                               layout: str | None) -> None:
        """A clip's turn to post by itself comes round. Forgotten if Argus restarts first: it then waits for a tap."""
        await asyncio.sleep(delay)
        await self._auto_post(clip_id, ch, review, reviewed, layout)

    async def _report_post(self, clip_id: int, ch: ChannelCfg | None, platform: str, result: PostResult) -> None:
        if self.telegram is None:
            return
        name = PLATFORM_NAMES.get(platform, platform)
        if result.status == POSTED and result.url:
            text = f"Clip {clip_id} is live on {name}: {html.escape(result.url)}"
            if ch is not None and ch.campaign:
                text += f"\nPaid campaign: {html.escape(ch.campaign)}. Submit this link there now."
                rules = self.campaigns.get(ch.login)
                if rules is not None and rules.submit_note:
                    text += f" {html.escape(rules.submit_note)}"
                for url in (rules.submit_urls if rules is not None else ()):
                    # Long-press the clip link above to copy it, then tap this to paste it in.
                    text += f"\nSubmit it here: {html.escape(url)}"
        elif result.status == POSTED:
            text = f"Clip {clip_id} is live on {name}. The link will follow."
        elif result.status == HELD:
            text = f"{name} has clip {clip_id}, but it is not live yet. The link will follow."
        else:
            text = f"Clip {clip_id} did not post to {name}: {html.escape(result.error or 'no reason given')}."
            if result.retry:
                text += " Tap its button to try again."
            page = self.posting.page_of(clip_id) if self.posting is not None else ""
            closed = self.posting.closed_until(platform, page) if self.posting is not None else 0.0
            if closed > time.time() and self._closed_said.get(f"{platform}:{page}") != closed:
                # Said in full once. After that Argus sends the platform nothing, so there is nothing more to report.
                self._closed_said[f"{platform}:{page}"] = closed
                if self.posting.pages:
                    name = f"{name} ({page} page)"
                text += (f"\n<b>{name} is closed until {day_and_time(closed)}.</b> It has refused posts and said how long to "
                         "wait, so Argus will send it nothing until then. Clips keep going to the other platforms, and one "
                         "made meanwhile can be sent there afterwards with its Approve button.")
        await self.telegram.send_text(text)

    async def _refresh_buttons(self, clip_id: int) -> None:
        clip = self.db.clip(clip_id)
        if self.telegram is not None and clip is not None and clip["telegram_message_id"] is not None:
            await self.telegram.set_buttons(clip["telegram_message_id"], self._buttons(clip_id))

    async def _post_watch(self) -> None:
        """Follow up posts the service took but had not made live, and send the link once it has."""
        while True:
            await asyncio.sleep(POST_CHECK_EVERY)
            if not self.posting_connected:
                continue
            for post in self.db.held_posts():
                result = await asyncio.to_thread(self.posting.recheck, post)
                clip = self.db.clip(post["clip_id"])
                ch = self.channels.get(clip["login"]) if clip is not None else None
                if result.status == POSTED and result.url:
                    await self._report_post(post["clip_id"], ch, post["platform"], result)
                elif result.status == FAILED and post["status"] != FAILED:
                    await self._report_post(post["clip_id"], ch, post["platform"], result)
                    await self._refresh_buttons(post["clip_id"])
                elif (result.status == HELD and not result.queued and not result.error
                      and time.time() - post["posted_at"] > POST_GIVE_UP_AFTER):
                    # Not a post waiting in a platform's queue (that can take a day or more and does
                    # go out), and not a check that itself failed: one the service has had for two
                    # hours and done nothing with. Such posts were once written off here while the
                    # service still had them and went on to publish them.
                    gave_up = PostResult(FAILED, post_ref=result.post_ref, error="still not live after two hours")
                    self.db.finish_post(post["id"], status=FAILED, error=gave_up.error)
                    await self._report_post(post["clip_id"], ch, post["platform"], gave_up)
                    await self._refresh_buttons(post["clip_id"])

    def cap_for(self, platform: str, page: str | None = None) -> int:
        """The most posts an account may make in 24 hours: TikTok's own 15 or [posting]'s limit, and no
        more than the page's own limit when the post goes to that page's own account."""
        cap = TIKTOK_VIDEOS_A_DAY if platform == "tiktok" else self.cfg.posting.cap_for(platform)
        own = self.posting.page_cap(platform, page) if self.posting is not None else 0
        cap = min(cap, own) if own else cap
        warm = self.warm_cap(platform, page)
        return min(cap, warm) if warm else cap

    def warm_cap(self, platform: str, page: str | None = None) -> int:
        """Posts a day the account is held to while it warms up (argus/health.py); 0 when it is not warming up."""
        account = self.posting.account_for(platform, page) if self.posting is not None else None
        return health.warmup_cap(self.db, account["id"], self.cfg.posting) if account is not None else 0

    def gap_for(self, platform: str, page: str | None = None) -> float:
        """Seconds between two posts on the account: [posting] min_gap_minutes, or a day shared out while warming up."""
        return health.gap_s(self.cfg.posting, self.warm_cap(platform, page))

    def cross_wait(self, clip_id: int, now: float | None = None) -> float:
        """When this clip may go to one more platform: `[posting] cross_post_gap_minutes` after it last went out
        anywhere, so one clip does not land on three platforms in the same minute."""
        now = time.time() if now is None else now
        gap = self.cfg.posting.cross_post_gap_minutes * 60
        if gap <= 0:
            return now
        times = [p["posted_at"] for p in self.db.posts_for_clip(clip_id)
                 if p["status"] in ("posting", "posted", "held") and p["posted_at"] is not None]
        return max(now, max(times) + gap) if times else now

    def too_old(self, clip_id: int, now: float | None = None) -> float:
        """How many hours past its limit a waiting clip is (0 when it may still post): [posting] max_age_hours
        after its moment for a clip scored under 8, max_age_hours_strong for 8 and up."""
        cfg = self.cfg.posting
        clip = self.db.clip(clip_id)
        if clip is None or not clip["end_ts"]:
            return 0.0
        try:
            score = int(json.loads(clip["review"] or "{}").get("score") or 0)
        except (ValueError, TypeError):
            score = 0
        limit = cfg.max_age_hours_strong if score >= 8 else cfg.max_age_hours
        if limit <= 0:
            return 0.0
        now = time.time() if now is None else now
        return max(0.0, (now - clip["end_ts"]) / 3600 - limit)

    def next_turn(self, platform: str, now: float | None = None, *, page: str | None = None) -> float:
        """When a platform may next take a post from the queue: `now` when it may at once.

        The same rules as automatic posts, counted over every post that went out or is waiting there,
        however it was asked for: the gap between posts (`[posting] min_gap_minutes`, or longer while the
        account warms up), the daily limit (TikTok's own 15 for TikTok), and a time the platform itself
        (or a rest, argus/health.py) said to wait until.
        """
        now = time.time() if now is None else now
        closed = self.posting.closed_until(platform, page) if self.posting is not None else 0.0
        if closed > now:
            return closed
        cap = self.cap_for(platform, page)
        account = self.posting.account_for(platform, page) if self.posting is not None else None
        times = sorted(r["posted_at"] for r in self.db.recent_posts(platform, now - 86400,
                                                                    account["id"] if account is not None else None))
        when = now
        if len(times) >= cap:
            when = max(when, times[-cap] + 86400)
        if times:
            when = max(when, times[-1] + self.gap_for(platform, page))
        return when

    async def _queue_watch(self) -> None:
        """Post what the owner queued from the dashboard, one clip per platform per turn, the best first.

        Queued posts are the owner's: the owner chose each clip, and for TikTok the page only lets them
        queue one they have watched, so they go as taps (seen by the owner). The queue is in the database, so a
        restart does not lose it. /pause holds it like everything else.
        """
        while True:
            await asyncio.sleep(QUEUE_EVERY)
            await self._queue_round()
            await self._away_reminder()

    async def _queue_round(self) -> int:
        """One look at the queue. Returns how many posts were sent."""
        if not self.posting_connected or self._paused():
            return 0
        sent = 0
        away = self.away
        stale: list[str] = []
        for platform in PLATFORMS:
            async with self._auto_lock:  # never at the same moment as an automatic post
                done: set = set()  # accounts that had their turn this round (one post each)
                for row in self.db.queued(platform):
                    clip_id = row["clip_id"]
                    clip = self.db.clip(clip_id)
                    ch = self.channels.get(clip["login"]) if clip is not None else None
                    late = self.too_old(clip_id)
                    if late > 0:
                        self.db.queue_remove(clip_id, platform)
                        stale.append(f"clip {clip_id} to {PLATFORM_NAMES[platform].split()[0]}")
                        continue
                    if away and ch is not None and ch.campaign and row["mode"] == "auto":
                        continue  # waits for the owner: its link must be submitted to the campaign soon after going live
                    if row["mode"] == "auto" and self.lined_up_only:
                        continue  # held back by Argus, not lined up by the owner: it waits until /auto
                    page = self.posting.page_of(clip_id)
                    account = self.posting.account_for(platform, page)
                    key = account["id"] if account is not None else None
                    if key in done:
                        continue
                    if self.next_turn(platform, page=page) > time.time():
                        done.add(key)
                        continue
                    if row["mode"] == "auto" and account is not None and health.retired(self.db, account["id"]):
                        self.db.queue_remove(clip_id, platform)
                        continue  # Argus no longer posts there by itself; a tap still can
                    if self.cross_wait(clip_id) > time.time():
                        continue  # this clip went out elsewhere moments ago; the account's turn goes to the next one
                    self.db.queue_remove(clip_id, platform)
                    if ch is None or platform not in self.posting.waiting(clip_id):
                        continue  # skipped, posted by hand meanwhile, or gone: nothing to do
                    mine = row["mode"] != "auto"  # held back while away: still an automatic post, never TikTok
                    if not mine and platform in TAP_ONLY_PLATFORMS:
                        continue
                    await self._post_many(clip_id, ch, [platform], mode="tap" if mine else "auto", seen_by_owner=mine)
                    sent += 1
                    done.add(key)
        if stale and self.telegram is not None:
            cfg = self.cfg.posting
            await self.telegram.send_text(html.escape(
                "Too old, not posted: " + ", ".join(stale) + f". A clip waits at most {cfg.max_age_hours:g} hours "
                f"after its moment ({cfg.max_age_hours_strong:g} hours if it scored 8 or more)."))
        return sent

    def edit_blocker(self, clip_id: int) -> str:
        """Why a clip cannot be changed from the dashboard, or "" when it can."""
        clip = self.db.clip(clip_id)
        if clip is None or not clip["out_path"]:
            return "That clip is no longer on record."
        if any(p["status"] in ("posting", "posted", "held") for p in self.db.posts_for_clip(clip_id)):
            return "It is already posted somewhere, so the posted version cannot be changed."
        if not (Path(clip["out_path"]).parent / "raw.ts").is_file():
            return f"Its recording has been deleted (recordings are kept {self.cfg.keep.raw_days:g} days)."
        if self.pipeline is None or clip["login"] not in self.channels:
            return "Clips cannot be remade on this setup."
        return ""

    async def remake_clip(self, clip_id: int, *, start_s: float, end_s: float, title: str, blurs=()) -> str:
        """Make a clip again with the owner's cut, title and blur boxes (argus/pipeline/remake.py)."""
        from .pipeline.media import MediaError
        from .pipeline.remake import remake

        blocker = self.edit_blocker(clip_id)
        if blocker:
            return blocker
        clip = self.db.clip(clip_id)
        review = Review.from_dict(json.loads(clip["review"])) if clip["review"] else None
        if review is None:
            return "This clip has no review to start from."
        login = clip["login"]
        try:
            async with self._slots:  # shares the two places with new clips, so it never starves them
                new, layout = await asyncio.to_thread(
                    remake, self.cfg, folder=Path(clip["out_path"]).parent, encoder=self.pipeline.encoder,
                    transcriber=self.pipeline.transcriber, channel=self.channels[login],
                    campaign=self.campaigns.get(login), review=review, start_s=start_s, end_s=end_s, title=title,
                    blurs=tuple(blurs))
        except (MediaError, OSError) as e:
            log.warning("clip %d: remake failed (%s)", clip_id, str(e)[:200])
            return f"It could not be remade: {str(e)[:200]}"
        # The new version is in the clip's own file, so every button (here and in Telegram) posts it.
        # Clearing the message id has Argus send the new version to Telegram within five minutes.
        self.db.update_clip(clip_id, review=new.to_dict(), hook_title=new.hook_title, layout=layout,
                            telegram_message_id=None)
        log.info("clip %d remade from the dashboard: %.1f-%.1f s, %d blur box(es)", clip_id, new.start_s, new.end_s,
                 len(blurs))
        return f"Done. The new version is {new.end_s - new.start_s:.0f} seconds long and replaces the old one."

    async def _dashboard(self) -> None:
        from .web.server import serve

        await serve(self, port=self.cfg.dashboard.port, open_to_network=self.cfg.dashboard.open_to_network,
                    password=secret("DASHBOARD_PASSWORD"))

    async def _views_watch(self) -> None:
        """Keep a record of how each live post is doing (argus/views.py). It only reads: nothing here
        can post, change or remove anything, and a failure waits for the next round."""
        last_check = 0.0
        while True:
            await asyncio.sleep(VIEWS_EVERY)
            if self.posting_connected:
                await self._read_views()
                if time.time() - last_check >= HEALTH_EVERY:
                    last_check = time.time()
                    await self._health_round()

    async def _health_round(self) -> list[health.Change]:
        """Rest an account the platform has stopped showing, and say what happened (argus/health.py)."""
        changes = [c for c in (health.check(self.db, a, self.cfg.posting) for a in self.db.accounts() if a["enabled"])
                   if c is not None]
        for change in changes:
            a = change.account  # an enabled account (db.accounts)
            name = f"{PLATFORM_NAMES.get(a['platform'], a['platform'])} {a['handle']}"
            seen = ", ".join(str(v) for v in change.views) or "no readings"
            if change.what == "rested":
                text = (f"{name} looks suppressed: its last {len(change.views)} posts had {seen} views a day in "
                        f"(all under {self.cfg.posting.suppressed_views}). Nothing posts there until "
                        f"{day_and_time(change.until)}, then 1 a day, best clip only. Meanwhile open it in the app "
                        "once a day: watch and like a few clips, reply to comments.")
            elif change.what == "retired":
                text = (f"{name} is still not being shown after a rest and a week at 1 a day ({seen} views). "
                        "Argus has stopped posting there by itself; your taps still go. Nothing is deleted: "
                        "keeping the account is your call.")
            else:
                text = f"{name} is being shown again ({seen} views). Its warm-up is over."
            log.warning("account health: %s %s (%s)", name, change.what, seen)
            if self.telegram is not None:
                await self.telegram.send_text(html.escape(text))
            else:
                self._alerts.append(text)
        return changes

    async def _read_views(self) -> int:
        """Take every view-count reading that has come due. Returns how many were taken."""
        now = time.time()
        taken = 0
        for post in self.db.posts_to_measure(now - views.WATCH_FOR_H * 3600):
            age_h = (now - post["posted_at"]) / 3600
            mark = views.mark_due(age_h, post["last_mark"])
            if mark is None:
                continue
            try:
                found = await asyncio.to_thread(self.posting.metrics, post["provider_post_id"])
            except PostError as e:
                log.warning("view counts could not be read (%s); trying again in %.0f minutes", e, VIEWS_EVERY / 60)
                break
            if found is not None:  # None: the service is still fetching this post's numbers; next round has them
                self.db.add_post_metrics(post["id"], mark_h=mark, age_h=age_h, views=found.views, likes=found.likes,
                                         comments=found.comments, shares=found.shares, saves=found.saves)
                taken += 1
            await asyncio.sleep(VIEWS_PACE_S)
        if taken:
            log.info("view counts: %d reading(s) taken", taken)
        return taken

    def top_text(self) -> str:
        return views.top_text(self.db.post_views(time.time() - views.TOP_WINDOW_H * 3600))

    async def _digest(self) -> None:
        """Each morning, yesterday's links grouped by campaign, ready to paste into each campaign's form."""
        while True:
            now = time.time()
            today = time.localtime(now)
            due = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, DIGEST_HOUR, 0, 0, 0, 0, -1))
            if due <= now:
                due += 86400
            await asyncio.sleep(due - now)
            midnight = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
            if self.telegram is not None and self.posting_connected:
                await self.telegram.send_text(morning_digest(self.db.posts_between(midnight - 86400, midnight)))
                await self.telegram.send_text(self.top_text())
            await asyncio.sleep(61)  # past the minute, so the same morning is not sent twice

    async def _send_to_feed(self, clip_id: int, ch: ChannelCfg, *, out: Path | None, review: Review | None,
                            reviewed: bool, ready_after: float | None, layout: str | None = None) -> bool:
        """Send one finished clip to the owner's chat. True once it is there."""
        if self.telegram is None or not self.telegram.ready or out is None:
            return False
        async with self._feed_lock:
            row = self.db.clip(clip_id)
            if row is None:
                return False
            if row["telegram_message_id"] is not None:
                return True  # already sent while this call waited its turn
            decision = clip_gate(channel=ch, review=review, reviewed=reviewed, cfg=self.cfg.review,
                                 paused=self.telegram.paused, campaign=self.campaigns.get(ch.login), layout=layout,
                                 muted=self._muted(ch.login))
            if not self.posting_connected:
                waiting = [r for r in decision.reasons if r != "posting is paused"]
                decision = Decision(False, ("posting is not connected yet", *waiting))
            text = clip_message(clip_id=clip_id, login=ch.login, review=review, reviewed=reviewed, decision=decision,
                                seconds_after_moment=ready_after)
            self._feed_tries[clip_id] += 1
            message_id = await self.telegram.send_clip(
                out, text, self._buttons(clip_id),
                duration=(review.end_s - review.start_s) if review else None,
                silent=not decision.auto,  # only a clip that is about to post by itself makes the phone buzz
            )
            if message_id is None:
                return False
            self.db.update_clip(clip_id, telegram_message_id=message_id)
            return True

    async def _catch_up(self, *, announce: bool = True) -> None:
        """Send the clips that passed the review but never reached the feed: made before the owner's
        chat was connected, or while Telegram could not be reached. The newest few, oldest first."""
        if self.telegram is None or not self.telegram.ready:
            return
        waiting: list[tuple] = []
        for row in self.db.unsent_clips(time.time() - CATCH_UP_HOURS * 3600):
            ch = self.channels.get(row["login"])
            if ch is None or not row["out_path"] or not row["review"] or self._feed_tries[row["id"]] >= FEED_TRIES:
                continue
            try:
                review = Review.from_dict(json.loads(row["review"]))
            except (TypeError, ValueError):
                continue
            if review.worth_posting and Path(row["out_path"]).exists():
                waiting.append((row, ch, review))
        if not waiting:
            return
        sending = waiting[-CATCH_UP_CLIPS:]
        for row, _, _ in waiting[:-CATCH_UP_CLIPS]:
            self._feed_tries[row["id"]] = FEED_TRIES  # older than the newest few: left out, not queued
        if announce:
            made = ", ".join(_clock(row["created_at"])[:5] for row, _, _ in sending)
            which = "them" if len(sending) == len(waiting) else f"the newest {len(sending)}"
            await self.telegram.send_text(
                f"{len(waiting)} clip(s) passed the review but did not reach this chat. Sending {which} now (made at {made})."
            )
        for row, ch, review in sending:
            timings = json.loads(row["timings"] or "{}")
            await self._send_to_feed(row["id"], ch, out=Path(row["out_path"]), review=review, reviewed=True,
                                     ready_after=timings.get("screen_moment_to_done_s"), layout=row["layout"])

    async def _feed_retry(self) -> None:
        """Anything an earlier run left unsent goes out at start; after that, a clip whose send
        failed (Telegram unreachable for a minute) gets another go."""
        await self._catch_up()
        while True:
            await asyncio.sleep(FEED_RETRY_EVERY)
            if self.telegram is not None and await self.telegram.check():
                await self._catch_up(announce=False)

    def _recorder_snapshot(self, login: str) -> dict:
        recorder = self.recorders.get(login)
        if recorder is None:
            return {"state": "off", "detail": "chat only", "restarts": 0, "live_for": None, "buffer_seconds": 0.0,
                    "buffer_mb": 0.0, "last_write_age": None, "holes": 0}
        return recorder.snapshot()

    def _write_status(self, *, stopped: bool = False) -> None:
        status = {
            "updated": time.time(),
            "started": self.started,
            "running": not stopped,
            "recording": bool(self.recorders),
            "chat": {
                "connected": self.chat.connected,
                "joined": sorted(self.chat.joined),
                "reconnects": self.chat.reconnects,
            },
            "telegram": None if self.telegram is None else {
                "running": self.telegram.running,
                "token_rejected": self.telegram.token_rejected,
                "chat_connected": self.telegram.chat_id is not None,
                "failed_checks": self.telegram.poll_failures,
            },
            "posting": None if self.posting is None else {
                "connected": self.posting_connected,
                "accounts": self.posting.describe() if self.posting_connected and not stopped else "",
                "paused": self._paused(),
                "lined_up_only": self.lined_up_only,
            },
            "ai_spend_usd_today": round(self.budget.spent(), 4) if self.budget and not stopped else None,
            "ai_cap_usd": round(self.budget.cap_usd, 2) if self.budget else None,
            "alerts": self._alerts[-20:],
            "channels": {
                login: {
                    **self._recorder_snapshot(login),
                    "chat_per_min": self._per_minute.get(login),
                    "detector": self.detectors[login].last,
                    "skipped_by_hourly_cap": self.detectors[login].skipped_by_cap,
                    **{name: self.counts[login][name] for name in
                       ("moments", "cut", "rendered", "rejected", "screened_out", "dropped", "failed", "held_back")},
                }
                for login in self.channels
            },
        }
        tmp = self.cfg.status_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(status, indent=1), encoding="utf-8")
            tmp.replace(self.cfg.status_path)
        except OSError:
            pass  # a reader has the file open; the next write gets it

    # A chat spike becomes a clip ------------------------------------------------------
    def _worth_clipping_unreviewed(self, moment: Moment) -> bool:
        """With an AI review to be had, every moment is worth a look. Without one (no key, or the day's
        budget is spent) a clip comes out untitled and cannot post by itself, so only strong moments
        are clipped and only a few an hour. A moment asked for by hand always goes through."""
        reviewer = self.pipeline.reviewer if self.pipeline is not None else None
        if reviewer is not None and reviewer.budget.allows():
            return True
        if moment.unique_chatters == 0 and moment.z_peak == 0:  # requested with `inject`
            return True
        now = time.time()
        if reviewer is not None and self._budget_alert_day != reviewer.budget.today():
            self._budget_alert_day = reviewer.budget.today()
            self._alerts.append(
                f"Today's AI review budget (${reviewer.budget.cap_usd:.2f}) is spent. Until midnight only the strongest "
                f"moments are clipped, at most {self.cfg.review.unreviewed_per_hour} an hour, with no title or review. "
                "Raise daily_cap_gbp in config.toml and restart to carry on reviewing today."
            )
        strong = moment.strength >= self.cfg.detector.strong_at
        self._unreviewed_at = [t for t in self._unreviewed_at if t > now - 3600]
        if not strong or len(self._unreviewed_at) >= self.cfg.review.unreviewed_per_hour:
            return False
        self._unreviewed_at.append(now)
        return True

    async def _handle_moment(self, moment: Moment) -> None:
        emitted_at = time.time()
        login = moment.channel
        ch = self.channels[login]
        cut_cfg = self.cfg.cut
        counts = self.counts[login]
        counts["moments"] += 1
        recorder = self.recorders.get(login)
        if recorder is None or recorder.parked:
            # No footage to cut from: a chat-only channel, or one waiting its turn under max_live.
            self.db.add_moment(self.channel_ids[ch.key], moment, status="chat_only" if recorder is None else "parked")
            log.info("%s: moment at %s, z %.1f, %d chatters (%s, nothing cut)", login, _clock(moment.onset_ts),
                     moment.z_peak, moment.unique_chatters, "chat only" if recorder is None else "parked",
                     extra={"channel": login})
            return
        if not self._worth_clipping_unreviewed(moment):
            counts["held_back"] += 1
            self.db.add_moment(self.channel_ids[ch.key], moment, status="no_review")
            log.info("%s: moment at %s, z %.1f, %d chatters: not clipped, there is no AI review to be had and it is "
                     "not one of the hour's strongest", login, _clock(moment.onset_ts), moment.z_peak,
                     moment.unique_chatters, extra={"channel": login})
            return
        moment_id = self.db.add_moment(self.channel_ids[ch.key], moment)
        delta = ch.delta_s if ch.delta_s is not None else cut_cfg.delta_s
        start, end = clip_window(
            moment, delta_s=delta,
            pre_roll_s=cut_cfg.pre_roll_s, post_roll_s=cut_cfg.post_roll_s,
            min_s=cut_cfg.min_s, max_s=cut_cfg.max_s,
        )
        log.info(
            "%s: moment %d, z %.1f, %d chatters, %.0fs long; cutting %s to %s",
            login, moment_id, moment.z_peak, moment.unique_chatters, moment.duration, _clock(start), _clock(end),
            extra={"channel": login, "moment": moment_id},
        )
        index = self.recorders[login].index
        folder = self.cfg.clips_root / login / f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(moment.onset_ts))}-m{moment_id}"
        try:
            # The last segment needed may still be open; give it a few seconds to close.
            await asyncio.to_thread(index.wait_until, end, timeout=4 * self.cfg.recorder.segment_seconds)
            result = await asyncio.to_thread(index.cut, start, end, folder / "raw.ts")
        except (NoFootage, Hole) as e:
            counts["dropped"] += 1
            self.db.set_moment_status(moment_id, f"dropped:{type(e).__name__.lower()}")
            log.info("%s: moment %d dropped: %s", login, moment_id, e, extra={"channel": login, "moment": moment_id})
            return
        cut_at = time.time()
        on_screen = moment.peak_ts - delta  # when the moment happened, as near as chat can tell us
        timings = {
            "moment_closed_to_emitted_s": round(emitted_at - moment.close_ts, 2),
            "emitted_to_cut_s": round(cut_at - emitted_at, 2),
            "screen_moment_to_cut_s": round(cut_at - on_screen, 2),
        }
        details = {
            "moment_id": moment_id,
            "channel": login,
            "onset": moment.onset_ts, "peak": moment.peak_ts, "close": moment.close_ts,
            "z_peak": moment.z_peak, "score_peak": moment.score_peak, "baseline": moment.baseline,
            "unique_chatters": moment.unique_chatters,
            "wanted": {"start": start, "end": end},
            "raw": {"file": "raw.ts", "start": result.start, "end": result.end,
                    "segments": result.segments, "bytes": result.size},
            "timings": timings,
            "chat_sample": list(moment.chat_sample),
        }
        await asyncio.to_thread(_write_json, folder / "moment.json", details)
        clip_id = self.db.add_clip(moment_id, start_ts=result.start, end_ts=result.end,
                                   raw_path=str(result.path), timings=timings)
        self.db.set_moment_status(moment_id, "cut")
        counts["cut"] += 1
        log.info(
            "%s: moment %d cut: %.0fs, %.1f MB, %.1fs after the moment on screen",
            login, moment_id, result.duration, result.size / 1e6, timings["screen_moment_to_cut_s"],
            extra={"channel": login, "moment": moment_id, **timings},
        )

        job = ClipJob(
            clip_id=clip_id, moment_id=moment_id, channel=ch, folder=folder, raw=result.path, raw_start=result.start,
            onset_ts=moment.onset_ts, peak_ts=moment.peak_ts, close_ts=moment.close_ts, z_peak=moment.z_peak,
            unique_chatters=moment.unique_chatters, chat_sample=moment.chat_sample,
            campaign=self.campaigns.get(login),
        )
        async with self._slots:
            waited = time.time() - cut_at
            if waited > STALE_AFTER:
                counts["dropped"] += 1
                self.db.update_clip(clip_id, state="stale", error=f"waited {waited:.0f}s for a free slot")
                log.warning("%s: clip %d dropped after waiting %.0fs for a free slot", login, clip_id, waited)
                return
            outcome: ClipOutcome = await asyncio.to_thread(self.pipeline.process, job)
        done_at = time.time()
        timings = {**timings, **outcome.timings, "screen_moment_to_done_s": round(done_at - on_screen, 2)}
        review = outcome.review
        self.db.update_clip(
            clip_id,
            state=outcome.state,
            out_path=str(outcome.out) if outcome.out else None,
            layout=outcome.layout,
            transcript=outcome.transcript_text,
            review=review.to_dict() if review else None,
            confidence=review.confidence if review else None,
            hook_title=review.hook_title if review else None,
            timings=timings,
            error=outcome.reason if outcome.state == "failed" else None,
        )
        counts[outcome.state] += 1
        if (outcome.state == "rendered" and not outcome.reviewed and self.budget is not None and self.budget.allows()
                and outcome.reason.startswith("No AI review:")):
            # There was a key and budget left, so the review was tried and failed (out of credit, for one).
            self._review_failed(outcome.reason)
        if outcome.state == "rendered":
            log.info(
                "%s: clip %d ready %.0fs after the moment on screen (%s, %s): %s -> %s",
                login, clip_id, timings["screen_moment_to_done_s"], outcome.layout,
                f"score {review.score}, confidence {review.confidence}" if outcome.reviewed else "no AI review",
                (review.hook_title if review and review.hook_title else "(no title)"), outcome.out,
                extra={"channel": login, "clip": clip_id, **timings},
            )
            await self._send_to_feed(clip_id, ch, out=outcome.out, review=review, reviewed=outcome.reviewed,
                                     ready_after=timings.get("screen_moment_to_done_s"), layout=outcome.layout)
            await self._auto_post(clip_id, ch, review, outcome.reviewed, outcome.layout)
        else:
            log.info("%s: clip %d %s: %s", login, clip_id, outcome.state.replace("_", " "), outcome.reason,
                     extra={"channel": login, "clip": clip_id, **timings})


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))
