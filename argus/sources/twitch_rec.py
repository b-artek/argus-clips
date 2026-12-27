"""Records one Twitch channel into the rolling buffer.

streamlink reads the public stream and writes it to its standard output; ffmpeg
reads that and writes 4-second MPEG-TS segments named by the local time, without
re-encoding. Each channel has its own thread that starts the pair, watches it,
and restarts it when it ends or stalls.

streamlink always runs with --webbrowser false. If Twitch demands a browser check
for a channel, the recorder fails, and after repeated failures the channel is
dropped rather than worked around. A dropped channel is tried again every half
hour in exactly the same way, so one dropped for a passing reason comes back.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..buffer import SEGMENT_PATTERN, SegmentIndex
from ..config import ChannelCfg, Config
from ..supervisor import Backoff, FailureWindow
from . import base

log = logging.getLogger(__name__)

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
START_GRACE = 45.0  # seconds a live stream may take to produce its first segment
# ffmpeg says one of these when it has stopped writing for good, while its process stays alive.
FFMPEG_GAVE_UP = ("error muxing a packet", "task finished with error", "terminating thread with return code",
                  "conversion failed")
QUICK_RESTART_S = 3.0  # after ffmpeg gives up on a stream that had been recording properly
# A dropped channel is tried again this often. Dropping used to be for good, until Argus was restarted.
# Once, Windows blocked a file streamlink needs and all 14 channels were dropped within two
# minutes; they would have stayed dropped all night after the cause was fixed. Trying again changes
# nothing about how the stream is asked for, and half an hour apart is far gentler than the ordinary
# check on an offline channel, so a channel Twitch really is refusing is not being worked around.
DROPPED_RETRY_S = 1800.0


def streamlink_command(cfg: Config, login: str) -> list[str]:
    return [
        *cfg.tools.streamlink,
        "--no-config",
        "--stdout",
        "--webbrowser", "false",
        "--loglevel", "info",
        "--twitch-low-latency",
        "--retry-streams", str(cfg.recorder.offline_poll_seconds),
        "--retry-open", "3",
        f"https://www.twitch.tv/{login}",
        cfg.recorder.quality,
    ]


def ffmpeg_command(cfg: Config) -> list[str]:
    return [
        cfg.tools.ffmpeg,
        "-hide_banner", "-nostdin", "-loglevel", "warning",
        "-fflags", "+genpts+discardcorrupt",
        "-i", "pipe:0",
        "-map", "0:v:0", "-map", "0:a:0",
        "-c", "copy",
        # ffmpeg's automatic bitstream filters must stay on (do not add "-fflags -autobsf"). Twitch
        # sends some channels as fragmented MP4 instead of MPEG-TS (several channels did this),
        # and those need ffmpeg's own H.264 converter to be written as MPEG-TS at all. That converter
        # gives up for good when a timed-out download leaves a damaged fragment; the recorder notices
        # (FFMPEG_GAVE_UP) and restarts the pair within seconds.
        "-f", "segment",
        "-segment_time", str(cfg.recorder.segment_seconds),
        "-segment_format", "mpegts",
        "-strftime", "1",
        SEGMENT_PATTERN,  # relative: ffmpeg runs inside the channel's buffer folder
    ]


class TwitchRecorder(threading.Thread):
    def __init__(self, channel: ChannelCfg, cfg: Config, on_state: base.OnState | None = None):
        super().__init__(name=f"rec-{channel.login}", daemon=True)
        self.channel = channel
        self.login = channel.login
        self.cfg = cfg
        self.folder: Path = cfg.buffer_dir(channel)
        self.index = SegmentIndex(self.folder, segment_seconds=cfg.recorder.segment_seconds)
        self.on_state = on_state
        self.state = base.STARTING
        self.detail = ""
        self.restarts = 0
        self.live_since: float | None = None
        self.last_ad: float | None = None
        # Not named _stop: threading.Thread uses that name internally.
        self._halt = threading.Event()
        self._parked = threading.Event()
        self._state_changed = time.monotonic()
        self._went_live = False
        self._last_error = ""
        self._ffmpeg_gave_up = False

    # Control --------------------------------------------------------------------
    def stop(self) -> None:
        self._halt.set()

    @property
    def parked(self) -> bool:
        return self._parked.is_set()

    def park(self) -> None:
        """Stop pulling this stream down, without giving the channel up: `unpark` starts it again."""
        self._parked.set()

    def unpark(self) -> None:
        self._parked.clear()

    def _set_state(self, state: str, detail: str = "") -> None:
        if state == self.state and detail == self.detail:
            return
        if state != self.state:
            self._state_changed = time.monotonic()
        self.state, self.detail = state, detail
        if state in (base.LIVE, base.ADS):
            self.live_since = self.live_since or time.time()
        else:
            self.live_since = None
        level = logging.WARNING if state == base.DROPPED else logging.INFO
        log.log(level, "%s: %s%s", self.login, state, f" ({detail})" if detail else "", extra={"channel": self.login})
        if self.on_state is not None:
            try:
                self.on_state(self.login, state, detail)
            except Exception:
                log.exception("state callback failed")

    # Thread body ----------------------------------------------------------------
    def run(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        backoff = Backoff()
        failures = FailureWindow(limit=5, window=1800)
        while not self._halt.is_set():
            if self._parked.is_set():
                self._set_state(base.PARKED, "enough higher-priority channels are being recorded")
                self._halt.wait(2.0)
                continue
            started = time.monotonic()
            self._went_live = False
            self._last_error = ""
            try:
                self._run_once()
            except Exception as e:
                log.exception("%s: recorder error", self.login)
                self._last_error = f"{type(e).__name__}: {e}"
            if self._halt.is_set():
                break
            if self._parked.is_set():
                backoff.reset()  # parked on purpose: not a failure, and no delay when it comes back
                continue
            ran_for = time.monotonic() - started
            if self._went_live:
                failures.clear()
            elif self._last_error and failures.record():
                self._set_state(base.DROPPED, self._last_error)
                if self._halt.wait(DROPPED_RETRY_S):
                    break
                failures.clear()
                backoff.reset()
                continue
            self.restarts += 1
            if self._ffmpeg_gave_up and ran_for >= 30:
                delay = QUICK_RESTART_S  # the stream was fine and one bad stretch of data ended it: straight back
            else:
                delay = backoff.next(ran_for)
            self._set_state(base.RESTARTING, self._last_error or f"again in {delay:.0f}s")
            self._halt.wait(delay)
        self._set_state(base.STOPPED)

    def _fresh_age(self, run_started: float) -> float | None:
        """Seconds since this run last wrote footage, or None if it has written none yet."""
        age = self.index.stats()["age"]
        if age is None or time.time() - age < run_started:
            return None  # only leftovers from an earlier run are in the folder
        return age

    def _run_once(self) -> None:
        self._set_state(base.STARTING)
        run_started = time.time()
        streamlink = subprocess.Popen(
            streamlink_command(self.cfg, self.login),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
        try:
            ffmpeg = subprocess.Popen(
                ffmpeg_command(self.cfg),
                stdin=streamlink.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                cwd=self.folder, creationflags=_NO_WINDOW,
            )
        except Exception:
            _end(streamlink)
            raise
        streamlink.stdout.close()  # ffmpeg owns the read end now; streamlink sees a broken pipe if ffmpeg dies
        gave_up = threading.Event()  # one per run, so a slow reader from the last run cannot end this one
        self._ffmpeg_gave_up = False
        threading.Thread(target=self._read_streamlink, args=(streamlink,), daemon=True).start()
        threading.Thread(target=self._read_ffmpeg, args=(ffmpeg, gave_up), daemon=True).start()

        recent = 2 * self.cfg.recorder.segment_seconds + 2
        try:
            while not self._halt.wait(2.0):
                if self._parked.is_set():
                    return
                if gave_up.is_set():
                    self._ffmpeg_gave_up = True
                    self._last_error = "ffmpeg stopped writing after damaged stream data"
                    return
                if streamlink.poll() is not None or ffmpeg.poll() is not None:
                    if streamlink.returncode not in (None, 0) and not self._last_error:
                        self._last_error = f"streamlink exited with code {streamlink.returncode}"
                    if ffmpeg.returncode not in (None, 0) and not self._last_error and not self._went_live:
                        self._last_error = f"ffmpeg exited with code {ffmpeg.returncode}"
                    return
                in_state = time.monotonic() - self._state_changed
                if self.state == base.LIVE:
                    age = self._fresh_age(run_started)
                    if age is None:
                        if in_state > START_GRACE:
                            self._last_error = "live but no footage arrived"
                            return
                    elif age > self.cfg.recorder.stall_seconds:
                        self._last_error = f"stalled: nothing written for {age:.0f}s"
                        return
                elif self.state == base.ADS:
                    age = self._fresh_age(run_started)
                    if age is not None and age <= recent and in_state > recent:
                        self._set_state(base.LIVE, "footage resumed")
                    elif in_state > self.cfg.recorder.stall_seconds:
                        self._last_error = "ad break did not end"
                        return
        finally:
            _end(ffmpeg)
            _end(streamlink)

    # Output readers -------------------------------------------------------------
    def _read_streamlink(self, proc: subprocess.Popen) -> None:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            lower = line.lower()
            message = line.rpartition("] ")[2]  # drop the [module][level] prefix
            if "opening stream" in lower:
                self._went_live = True
                self._set_state(base.LIVE, message.partition(":")[2].strip())
            elif "waiting for streams" in lower:
                self._set_state(base.WAITING)
            elif "pre-roll" in lower or "advertisement" in lower or "mid-roll" in lower:
                self.last_ad = time.time()
                log.info("%s: %s", self.login, message, extra={"channel": self.login, "event": "ad"})
                if self.state == base.LIVE:
                    self._set_state(base.ADS, message)
            elif "stream ended" in lower:
                log.info("%s: stream ended", self.login, extra={"channel": self.login})
            elif lower.startswith("error") or "[error]" in lower:
                self._last_error = message[:300]
                log.warning("%s: streamlink: %s", self.login, message, extra={"channel": self.login})
            else:
                log.debug("%s: streamlink: %s", self.login, message)
        proc.stderr.close()

    def _read_ffmpeg(self, proc: subprocess.Popen, gave_up: threading.Event) -> None:
        shown = 0
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if not gave_up.is_set() and any(mark in line.lower() for mark in FFMPEG_GAVE_UP):
                gave_up.set()
                log.warning("%s: ffmpeg stopped writing (%s); restarting the recorder", self.login, line[:160],
                            extra={"channel": self.login})
            shown += 1
            if shown <= 20:  # ffmpeg can repeat the same timestamp warning thousands of times
                log.debug("%s: ffmpeg: %s", self.login, line)
        proc.stderr.close()

    def snapshot(self) -> dict:
        stats = self.index.stats()
        return {
            "state": self.state,
            "detail": self.detail,
            "restarts": self.restarts,
            "live_for": round(time.time() - self.live_since) if self.live_since else None,
            "buffer_seconds": stats["seconds"],
            "buffer_mb": round(stats["bytes"] / 1e6, 1),
            "last_write_age": stats["age"],
            "holes": stats["holes"],
        }


def _end(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass
