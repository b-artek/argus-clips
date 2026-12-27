"""Decisions the running program makes between a chat spike and a clip."""

from types import SimpleNamespace

from argus.app import Argus
from argus.config import DetectorCfg, ReviewCfg
from argus.events import Moment


class FakeBudget:
    cap_usd = 5.08

    def __init__(self):
        self.left = True

    def allows(self) -> bool:
        return self.left

    @staticmethod
    def today() -> str:
        return "2026-11-19"


def app(budget: FakeBudget | None) -> Argus:
    argus = Argus.__new__(Argus)
    argus.cfg = SimpleNamespace(review=ReviewCfg(), detector=DetectorCfg())
    argus.pipeline = SimpleNamespace(reviewer=SimpleNamespace(budget=budget) if budget else None)
    argus._alerts, argus._unreviewed_at, argus._budget_alert_day = [], [], ""
    return argus


WEAK = Moment("s", 1, 4, 13, z_peak=6.0, score_peak=30.0, baseline=10.0, unique_chatters=25)  # a 12-second blip
STRONG = Moment("s", 1, 15, 46, z_peak=12.0, score_peak=80.0, baseline=10.0, unique_chatters=60)  # 45 seconds of it
BY_HAND = Moment("s", 1, 2, 3, z_peak=0.0, score_peak=0.0, baseline=0.0, unique_chatters=0)
assert WEAK.strength < DetectorCfg().strong_at <= STRONG.strength


def test_while_the_budget_lasts_every_moment_is_looked_at():
    argus = app(FakeBudget())
    assert all(argus._worth_clipping_unreviewed(m) for m in (WEAK, STRONG, WEAK, STRONG, STRONG))
    assert argus._alerts == []


def test_once_the_budget_is_spent_only_a_few_strong_moments_are_clipped():
    budget = FakeBudget()
    argus = app(budget)
    budget.left = False
    assert not argus._worth_clipping_unreviewed(WEAK)
    assert [argus._worth_clipping_unreviewed(STRONG) for _ in range(4)] == [True, True, False, False]  # two an hour
    assert argus._worth_clipping_unreviewed(BY_HAND)  # a clip asked for by hand is always made
    assert len(argus._alerts) == 1 and "budget ($5.08) is spent" in argus._alerts[0]  # said once, not per moment

    argus._unreviewed_at = [t - 3601 for t in argus._unreviewed_at]  # an hour later there is room again
    assert argus._worth_clipping_unreviewed(STRONG)


def test_a_dropped_channel_is_announced_once_until_it_works_again():
    argus = Argus.__new__(Argus)
    argus.channels, argus._alerts, argus._dropped = {}, [], set()
    for _ in range(3):  # dropped, tried again half an hour later, dropped again
        argus._on_recorder_state("example_streamer_three", "dropped", "streamlink exited with code 1")
    assert len(argus._alerts) == 1
    assert argus._alerts[0].startswith("example_streamer_three was dropped: streamlink exited with code 1") and "30 minutes" in argus._alerts[0]
    argus._on_recorder_state("example_streamer_three", "waiting", "")  # it came back
    argus._on_recorder_state("example_streamer_three", "dropped", "ffmpeg exited with code 1")
    assert len(argus._alerts) == 2  # a new drop is news again


def test_with_no_key_at_all_the_same_limit_applies():
    argus = app(None)
    assert not argus._worth_clipping_unreviewed(WEAK)
    assert [argus._worth_clipping_unreviewed(STRONG) for _ in range(3)] == [True, True, False]
    assert argus._alerts == []  # there is no budget to announce
