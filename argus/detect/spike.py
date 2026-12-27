"""Chat-spike detector.

Pure logic: it is fed chat events and told what time it is, and never reads the
clock itself. That is what lets tools/replay.py run it over logged chat and get
exactly what the live system would have produced.

Each second it scores the last `window_s` seconds of chat (each different chatter
counts once, weighted by what they said) and compares that with the channel's
own recent normal. A moment opens when chat is far above normal for a couple of
seconds, and closes when chat settles or the moment times out.
"""

from __future__ import annotations

import dataclasses
import math
import statistics
from collections import deque
from dataclasses import dataclass

from ..config import DetectorCfg
from ..events import ChatEvent, Moment
from .lexicon import message_weight, normalise

SAMPLE_BEFORE_S = 10  # chat kept from this long before the onset, for the reviewer
SAMPLE_MAX = 80
SAMPLE_CHARS = 120
MIN_BASELINE_SAMPLES = 30


@dataclass(slots=True)
class _Scored:
    ts: float
    user: str
    weight: float
    text: str


@dataclass(slots=True)
class _Open:
    onset: int
    peak_ts: int
    z_peak: float
    score_peak: float
    baseline: float
    unique_peak: int
    below_since: int | None = None


class SpikeDetector:
    def __init__(self, channel: str, cfg: DetectorCfg):
        self.channel = channel
        self.cfg = cfg
        self._keep_s = cfg.max_moment_s + cfg.window_s + SAMPLE_BEFORE_S + 20
        self._events: deque[_Scored] = deque()
        self._last_said: dict[str, tuple[float, str]] = {}
        self._scores: deque[tuple[int, float, int, bool]] = deque()  # second, score, messages, in a moment
        self._second: int | None = None  # last whole second processed
        self._first_second: int | None = None
        self._run = 0
        self._open: _Open | None = None
        self._cooldown_until = 0.0
        self._suppress_until = 0.0
        self._emitted: deque[float] = deque()
        self.skipped_by_cap = 0
        self.last: dict = {}  # latest numbers, for the status display

    # Input --------------------------------------------------------------------
    def add(self, ev: ChatEvent) -> None:
        """Events must arrive in time order."""
        if ev.kind == "raid":
            self._suppress_until = max(self._suppress_until, ev.ts + self.cfg.raid_suppress_s)
            return
        weight = message_weight(ev.text, ev.emotes)
        said = normalise(ev.text)
        previous = self._last_said.get(ev.user)
        if previous is not None and previous[1] == said and ev.ts - previous[0] <= self.cfg.window_s:
            weight = 0.0  # one person repeating themselves is not a crowd
        self._last_said[ev.user] = (ev.ts, said)
        self._events.append(_Scored(ev.ts, ev.user, weight, ev.text))

    def tick(self, now: float) -> list[Moment]:
        """Process every whole second up to `now`. Returns the moments that closed."""
        target = math.floor(now)
        if self._second is None:
            self._second = target - 1
            self._first_second = target
        closed: list[Moment] = []
        while self._second < target:
            self._second += 1
            moment = self._step(self._second)
            if moment is not None:
                closed.append(moment)
        return closed

    def recent_texts(self, since: float) -> tuple[str, ...]:
        """Chat since `since`, for a moment that was requested by hand rather than detected."""
        texts = [ev.text[:SAMPLE_CHARS] for ev in self._events if ev.ts >= since and ev.text and not ev.text.startswith("!")]
        return tuple(texts[-SAMPLE_MAX:])

    # One second ---------------------------------------------------------------
    def _step(self, s: int) -> Moment | None:
        cfg = self.cfg
        while self._events and self._events[0].ts <= s - self._keep_s:
            self._events.popleft()

        per_user: dict[str, float] = {}
        messages_this_second = 0
        for ev in reversed(self._events):
            if ev.ts > s:
                continue
            if ev.ts <= s - cfg.window_s:
                break
            if ev.ts > s - 1:
                messages_this_second += 1
            if ev.weight > 0 and ev.weight > per_user.get(ev.user, 0.0):
                per_user[ev.user] = ev.weight
        score = sum(per_user.values())
        unique = len(per_user)

        lo, hi = s - cfg.baseline_s, s - cfg.baseline_exclude_s
        while self._scores and self._scores[0][0] < lo:
            self._scores.popleft()
        window = [(sc, n) for (t, sc, n, in_moment) in self._scores if t <= hi and not in_moment]
        warm = (
            self._first_second is not None
            and s - self._first_second >= cfg.warmup_s
            and len(window) >= MIN_BASELINE_SAMPLES
        )
        if window:
            values = [sc for sc, _ in window]
            baseline = statistics.median(values)
            mad = statistics.median(abs(v - baseline) for v in values)
            rate = sum(n for _, n in window) / len(window)
        else:
            baseline, mad, rate = 0.0, 0.0, 0.0
        scale = max(1.4826 * mad, math.sqrt(baseline), 1.0)
        z = (score - baseline) / scale

        hot = (
            warm
            and rate >= cfg.min_rate
            and z >= cfg.z_trigger
            and score >= cfg.ratio_trigger * baseline
            and unique >= cfg.min_unique
            and s >= self._suppress_until
        )

        closed: Moment | None = None
        was_open = self._open is not None
        if self._open is None:
            self._run = self._run + 1 if hot else 0
            if self._run >= cfg.sustain_s and s >= self._cooldown_until:
                self._open = _Open(
                    onset=s - (cfg.sustain_s - 1), peak_ts=s, z_peak=z,
                    score_peak=score, baseline=baseline, unique_peak=unique,
                )
        else:
            o = self._open
            if z > o.z_peak:
                o.peak_ts, o.z_peak, o.score_peak = s, z, score
            o.unique_peak = max(o.unique_peak, unique)
            if z < cfg.end_z:
                if o.below_since is None:
                    o.below_since = s
                if s - o.below_since >= cfg.end_quiet_s:
                    closed = self._close(o, close_ts=o.below_since, now=s)
            else:
                o.below_since = None
            if self._open is not None and s - o.onset >= cfg.max_moment_s:  # still open: it has run its full length
                closed = self._close(o, close_ts=s, now=s)

        in_moment = was_open or self._open is not None  # including a moment the hourly limit held back
        self._scores.append((s, score, messages_this_second, in_moment))
        self.last = {
            "second": s, "score": round(score, 1), "baseline": round(baseline, 1), "z": round(z, 2),
            "unique": unique, "rate": round(rate, 2), "warm": warm, "open": self._open is not None,
        }
        return closed

    def _close(self, o: _Open, *, close_ts: int, now: int) -> Moment | None:
        """End the open moment. Returns it, or None when the hourly limit holds it back.

        The limit is applied here, once the moment's peak and length are known, and not when it opens.
        Weak moments share `max_per_hour`. A strong one (`Moment.strength` of `strong_at` or more) still
        gets through until twice that many have gone out, so an hour of small reactions cannot use up
        the room for the big one. An earlier version used the ratio of peak to normal; that put most
        of a small chat's moments in the strong class and most of a big chat's in the weak one, and on
        a sample of logged chat it lost 2 of the 10 clips the review passed. This loses none of them
        and lets the same number of moments through.
        """
        self._open = None
        self._run = 0
        self._cooldown_until = now + self.cfg.cooldown_s
        while self._emitted and self._emitted[0] < now - 3600:
            self._emitted.popleft()
        moment = Moment(
            channel=self.channel,
            onset_ts=float(o.onset),
            peak_ts=float(o.peak_ts),
            close_ts=float(max(close_ts, o.peak_ts)),
            z_peak=round(o.z_peak, 2),
            score_peak=round(o.score_peak, 1),
            baseline=round(o.baseline, 1),
            unique_chatters=o.unique_peak,
        )
        strong = moment.strength >= self.cfg.strong_at
        if len(self._emitted) >= self.cfg.max_per_hour * (2 if strong else 1):
            self.skipped_by_cap += 1
            return None
        texts = [
            ev.text[:SAMPLE_CHARS]
            for ev in self._events
            if o.onset - SAMPLE_BEFORE_S <= ev.ts <= close_ts + 2 and ev.text and not ev.text.startswith("!")
        ]
        if len(texts) > SAMPLE_MAX:  # spread the sample evenly across the moment
            step = len(texts) / SAMPLE_MAX
            texts = [texts[int(i * step)] for i in range(SAMPLE_MAX)]
        self._emitted.append(float(o.onset))
        return dataclasses.replace(moment, chat_sample=tuple(texts))


def replay(events: list[ChatEvent], cfg: DetectorCfg, *, channel: str = "") -> list[Moment]:
    """Run recorded chat (in time order) through a fresh detector."""
    detector = SpikeDetector(channel or (events[0].channel if events else ""), cfg)
    moments: list[Moment] = []
    for ev in events:
        # Finish every whole second strictly before this event, then add it.
        moments.extend(detector.tick(math.ceil(ev.ts) - 1))
        detector.add(ev)
    if events:
        moments.extend(detector.tick(events[-1].ts + cfg.max_moment_s + cfg.end_quiet_s + 1))
    return moments


def clip_window(moment: Moment, *, delta_s: float, pre_roll_s: float, post_roll_s: float,
                min_s: float, max_s: float) -> tuple[float, float]:
    """Where to cut the recording for a moment, as (start, end) on the wall clock.

    Chat reacts `delta_s` after something happens on screen, so everything shifts
    back by that much. The clip keeps its ending (the payoff) and grows or shrinks
    at the front.
    """
    start = moment.onset_ts - delta_s - pre_roll_s
    end = max(moment.peak_ts - delta_s + post_roll_s, moment.close_ts - delta_s)
    if end - start < min_s:
        start = end - min_s
    elif end - start > max_s:
        start = end - max_s
    return start, end
