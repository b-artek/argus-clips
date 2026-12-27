import dataclasses
import random

from argus.config import DetectorCfg
from argus.detect.lexicon import is_hype, message_weight, wants_clip
from argus.detect.spike import SpikeDetector, clip_window, replay
from argus.events import ChatEvent, Moment

T0 = 1_800_000_000.0  # any fixed start time
CFG = DetectorCfg()


def steady(start: float, seconds: int, *, per_second: float = 2.0, users: int = 60, seed: int = 1) -> list[ChatEvent]:
    """Ordinary chat: different people saying different things at a steady pace."""
    rng = random.Random(seed)
    events = []
    t = start
    n = 0
    while t < start + seconds:
        t += rng.expovariate(per_second)
        n += 1
        events.append(ChatEvent(ts=t, channel="test", user=f"u{rng.randrange(users)}", text=f"just chatting {n}"))
    return events


def burst(at: float, *, people: int = 40, over: float = 5.0, text: str = "LMAOOO", seed: int = 2) -> list[ChatEvent]:
    rng = random.Random(seed)
    return sorted(
        (ChatEvent(ts=at + rng.uniform(0, over), channel="test", user=f"b{i}", text=text) for i in range(people)),
        key=lambda e: e.ts,
    )


def merged(*groups: list[ChatEvent]) -> list[ChatEvent]:
    return sorted((e for g in groups for e in g), key=lambda e: e.ts)


# Lexicon ------------------------------------------------------------------------
def test_weights():
    assert message_weight("hello there") == 1.0
    assert message_weight("LMAO") == 1.5
    assert message_weight("clip it") == 3.0
    assert message_weight("CLIP THAT LMAOOO") == 3.0  # capped
    assert message_weight("!uptime") == 0.0
    assert message_weight("   ") == 0.0


def test_hype_shapes():
    for text in ("W", "WWWW", "L", "KEKW", "hahahaha", "lol", "NOOOO", "?", "???", "bro what", "whaaat",
                 "WHAT IS THAT", "no way he did that", "LETS GOOO", "💀", "やばいwww", "草"):
        assert is_hype(text), text
    for text in ("what time is the stream tomorrow", "i think he should go left", "no", "well played",
                 "bro should really go to the garage first"):
        assert not is_hype(text), text
    assert is_hype("nice one", emotes=1)


def test_wants_clip():
    assert wants_clip("someone clip that")
    assert wants_clip("CLIPPED")
    assert not wants_clip("eclipse was great")


# Detector -----------------------------------------------------------------------
def test_steady_chat_makes_no_moments():
    assert replay(steady(T0, 1800), CFG) == []


def test_a_burst_makes_exactly_one_moment():
    spike_at = T0 + 600
    moments = replay(merged(steady(T0, 900), burst(spike_at)), CFG)
    assert len(moments) == 1
    m = moments[0]
    assert spike_at - 1 <= m.onset_ts <= spike_at + 6
    assert m.onset_ts <= m.peak_ts <= m.close_ts
    assert m.unique_chatters >= 30
    assert m.z_peak >= CFG.z_trigger
    assert any("LMAO" in text for text in m.chat_sample)


def test_no_moment_during_warmup():
    assert replay(merged(steady(T0, 300), burst(T0 + 40)), CFG) == []


def test_one_person_spamming_is_not_a_crowd():
    spam = [ChatEvent(ts=T0 + 600 + i * 0.05, channel="test", user="spammer", text="LMAO") for i in range(200)]
    assert replay(merged(steady(T0, 900), spam), CFG) == []


def test_too_few_chatters_is_not_a_moment():
    # Three regulars plus a burst of four is seven different people at most, under min_unique.
    assert replay(merged(steady(T0, 900, per_second=0.3, users=3), burst(T0 + 600, people=4)), CFG) == []


def test_quiet_channels_are_ignored():
    # 0.05 messages a second is under min_rate, however big the burst looks next to it.
    assert replay(merged(steady(T0, 900, per_second=0.05), burst(T0 + 600, people=20)), CFG) == []


def test_a_raid_suppresses_the_spike_it_causes():
    raid = [ChatEvent(ts=T0 + 598, channel="test", user="", text="raid of 500", kind="raid")]
    assert replay(merged(steady(T0, 900), raid, burst(T0 + 600)), CFG) == []


def test_cooldown_blocks_a_second_moment_straight_after():
    events = merged(steady(T0, 1200), burst(T0 + 600), burst(T0 + 660, seed=3))
    assert len(replay(events, CFG)) == 1


def test_two_well_separated_bursts_make_two_moments():
    events = merged(steady(T0, 1500), burst(T0 + 600), burst(T0 + 1100, seed=3))
    assert len(replay(events, CFG)) == 2


def test_strength_is_fair_to_big_chats_and_not_fooled_by_small_ones():
    # The best clip, rated "very good": a circus act on a streamer's stream. Their chat is big, so
    # three times normal was a hundred people reacting for a full minute. By ratio that was weak.
    bikes = Moment("example_streamer", 0, 20, 60, z_peak=5.8, score_peak=126.0, baseline=42.0, unique_chatters=89)
    # A small chat answering a question the streamer asked: eight times normal, over in 15 seconds.
    answers = Moment("small", 0, 5, 15, z_peak=9.0, score_peak=24.0, baseline=3.0, unique_chatters=14)
    assert bikes.score_peak / bikes.baseline < answers.score_peak / answers.baseline  # the old measure had it backwards
    assert bikes.strength >= CFG.strong_at > answers.strength
    assert Moment("s", 0, 0, 0, z_peak=0, score_peak=0, baseline=0, unique_chatters=0).strength == 0  # made by hand


def test_weak_moments_share_an_hourly_limit():
    cfg = dataclasses.replace(CFG, max_per_hour=2, cooldown_s=30)
    bursts = [burst(T0 + 600 + i * 300, seed=10 + i, people=25) for i in range(5)]
    moments = replay(merged(steady(T0, 2400), *bursts), cfg)
    assert len(moments) == 2 and all(m.strength < cfg.strong_at for m in moments)


def test_a_strong_moment_gets_through_an_hour_that_is_already_full():
    cfg = dataclasses.replace(CFG, max_per_hour=2, cooldown_s=30)
    weak = [burst(T0 + 600 + i * 300, seed=10 + i, people=25) for i in range(3)]  # the third is held back
    strong = burst(T0 + 1500, seed=20, people=150)
    moments = replay(merged(steady(T0, 2400), *weak, strong), cfg)
    assert len(moments) == 3
    assert moments[-1].strength >= cfg.strong_at and moments[-1].unique_chatters >= 100
    assert moments[-1].chat_sample  # the moment still carries its chat

    detector = SpikeDetector("test", cfg)
    seen = []
    for ev in merged(steady(T0, 2400), *weak, strong):
        seen.extend(detector.tick(ev.ts - 1))
        detector.add(ev)
    assert detector.skipped_by_cap == 1  # the held-back one is counted once, not once a second


def test_strong_moments_have_a_limit_too():
    cfg = dataclasses.replace(CFG, max_per_hour=2, cooldown_s=30)
    many = [burst(T0 + 600 + i * 240, seed=30 + i, people=150) for i in range(7)]
    assert len(replay(merged(steady(T0, 2700), *many), cfg)) == 4  # twice the hourly number, then no more


def test_a_long_moment_times_out():
    long_burst = merged(*[burst(T0 + 600 + i * 4, seed=20 + i, people=40) for i in range(40)])  # 160 s of mayhem
    moments = replay(merged(steady(T0, 1200), long_burst), CFG)
    assert moments
    assert moments[0].duration <= CFG.max_moment_s


def test_live_ticking_matches_replay():
    """Feeding events as they arrive and ticking each second gives what replay gives."""
    events = merged(steady(T0, 900), burst(T0 + 600))
    detector = SpikeDetector("test", CFG)
    found = []
    i = 0
    second = int(T0)
    while second <= int(events[-1].ts) + 120:
        while i < len(events) and events[i].ts <= second:
            detector.add(events[i])
            i += 1
        found.extend(detector.tick(second))
        second += 1
    assert [(m.onset_ts, m.peak_ts, m.close_ts) for m in found] == [
        (m.onset_ts, m.peak_ts, m.close_ts) for m in replay(events, CFG)
    ]


# Clip window --------------------------------------------------------------------
def moment(onset: float, peak: float, close: float) -> Moment:
    return Moment("test", onset, peak, close, z_peak=8.0, score_peak=50.0, baseline=5.0, unique_chatters=40)


WINDOW = dict(delta_s=6.0, pre_roll_s=20.0, post_roll_s=15.0, min_s=30.0, max_s=90.0)


def test_clip_window_shifts_back_by_the_reaction_delay():
    start, end = clip_window(moment(1000, 1004, 1012), **WINDOW)
    assert start == 1000 - 6 - 20
    assert end == max(1004 - 6 + 15, 1012 - 6)


def test_clip_window_never_shorter_than_min():
    start, end = clip_window(moment(1000, 1000, 1001), **dict(WINDOW, pre_roll_s=5.0, post_roll_s=5.0))
    assert end - start == 30.0
    assert end == 1000 - 6 + 5  # the ending is kept; the start moves back


def test_clip_window_never_longer_than_max():
    start, end = clip_window(moment(1000, 1050, 1090), **dict(WINDOW, max_s=60.0))
    assert end - start == 60.0
    assert end == 1090 - 6
