"""Warnings at 70% and 90% of an allowance, so the owner hears before clips stop."""

import time
from types import SimpleNamespace

import pytest

from argus import usage
from argus.app import REVIEW_FAILURE_ALERT_EVERY, Argus
from argus.config import ChannelCfg, ConfigError, ReviewCfg, UsageCfg, load_config
from argus.db import Database
from argus.events import Moment
from argus.usage import Reading, readings, review_failure, warnings

REVIEW = ReviewCfg(daily_cap_gbp=10.0, usd_per_gbp=1.25)  # a cap of $12.50 a day
LIMITS = UsageCfg(anthropic_credit_usd=25.0, groq_audio_seconds_a_day=28_800)
NOW = time.mktime((2026, 11, 18, 14, 0, 0, 0, 0, -1))


def database(tmp_path) -> tuple[Database, int]:
    db = Database(tmp_path / "u.sqlite3")
    ids = db.sync_channels([ChannelCfg(login="streamer")])
    return db, db.add_moment(ids["twitch:streamer"], Moment("streamer", 1, 2, 3, 5.0, 20.0, 4.0, 12))


def cut(db: Database, moment_id: int, seconds: float, *, at: float, state: str = "rejected") -> None:
    clip_id = db.add_clip(moment_id, start_ts=1000.0, end_ts=1000.0 + seconds, raw_path="raw.ts")
    db.update_clip(clip_id, state=state)
    db.execute("UPDATE clips SET created_at = ? WHERE id = ?", (at, clip_id))


def test_readings_come_from_what_is_on_record(tmp_path):
    db, moment_id = database(tmp_path)
    db.add_spend("2026-11-16", 2.0)
    db.add_spend("2026-11-17", 6.5)
    db.add_spend("2026-11-18", 5.0)
    cut(db, moment_id, 3600, at=NOW - 3 * 3600)
    cut(db, moment_id, 1800, at=NOW - 23 * 3600)
    cut(db, moment_id, 9999, at=NOW - 25 * 3600)  # more than a day ago: no longer counts
    cut(db, moment_id, 9999, at=NOW - 60, state="stale")  # dropped before it was transcribed

    day, credit, audio = readings(db, REVIEW, LIMITS, now=NOW)
    assert (day.kind, day.key, day.used, day.limit) == ("ai_day", "ai_day:2026-11-18", 5.0, 12.5)
    assert (credit.kind, credit.used, credit.limit) == ("ai_credit", 13.5, 25.0) and credit.share == 0.54
    assert (audio.kind, audio.key, audio.used, audio.limit) == ("audio", "audio:2026-11-18", 5400.0, 28_800)

    only_day = readings(db, REVIEW, UsageCfg(), now=NOW)  # nothing written down: only the cap is watched
    assert [r.kind for r in only_day] == ["ai_day"]
    db.close()


def test_each_level_is_announced_once():
    said: set[str] = set()
    assert warnings([Reading("audio", "audio:d1", 0.69 * 28_800, 28_800)], said) == []
    (first,) = warnings([Reading("audio", "audio:d1", 0.71 * 28_800, 28_800)], said)
    assert "71% of Groq's daily allowance" in first and "5.7 of 8 hours" in first and "Developer plan" in first
    assert warnings([Reading("audio", "audio:d1", 0.80 * 28_800, 28_800)], said) == []  # still between the two
    (second,) = warnings([Reading("audio", "audio:d1", 0.93 * 28_800, 28_800)], said)
    assert "93%" in second
    assert warnings([Reading("audio", "audio:d1", 1.20 * 28_800, 28_800)], said) == []
    assert len(warnings([Reading("audio", "audio:d2", 0.75 * 28_800, 28_800)], said)) == 1  # a new day starts again


def test_a_reading_already_past_both_levels_is_said_once():
    said: set[str] = set()
    assert len(warnings([Reading("ai_day", "ai_day:d1", 12.0, 12.5)], said)) == 1  # 96%, as after a restart
    assert warnings([Reading("ai_day", "ai_day:d1", 12.4, 12.5)], said) == []


def test_what_each_warning_says():
    day = usage.describe(Reading("ai_day", "ai_day:d1", 26.67, 38.10))
    assert "70% of today's cap ($26.67 of $38.10)" in day and "until midnight" in day and "daily_cap_gbp" in day
    credit = usage.describe(Reading("ai_credit", "ai_credit", 17.5, 25.0))
    assert "spent $17.50" in credit and "70% of the $25 of Anthropic credit written in config.toml" in credit
    assert "cannot see your real balance" in credit  # the figure is the owner's, not Anthropic's


def test_failing_reviews_are_explained_without_passing_on_the_services_words():
    out_of_credit = review_failure("No AI review: the Anthropic API rejected the request: Your credit balance is too low "
                                   "to access the Anthropic API. req_011CSECRETLOOKINGID")
    assert "credit has run out" in out_of_credit and "req_" not in out_of_credit and "wait for your tap" in out_of_credit
    assert "rate limit" in review_failure("No AI review: the Anthropic API rate limit was hit")
    assert "key was refused" in review_failure("No AI review: the Anthropic API key was rejected")
    assert "log on the PC" in review_failure("No AI review: could not reach the Anthropic API")


def test_the_running_program_sends_them_as_alerts(tmp_path, caplog):
    db, moment_id = database(tmp_path)
    argus = Argus.__new__(Argus)
    argus.db, argus._alerts, argus._usage_said, argus._review_failure_said = db, [], set(), 0.0
    argus.cfg = SimpleNamespace(review=REVIEW, usage=LIMITS)

    argus._usage_watch()
    assert argus._alerts == []  # nothing used yet
    db.add_spend(time.strftime("%Y-%m-%d"), 9.0)  # 72% of today's $12.50; 36% of the credit
    cut(db, moment_id, 21_000, at=time.time() - 600)  # 73% of the day's audio
    for _ in range(3):  # the check runs every minute and says each thing once
        argus._usage_watch()
    assert len(argus._alerts) == 2
    assert "72% of today's cap" in argus._alerts[0] and "73% of Groq's daily allowance" in argus._alerts[1]

    argus._review_failed("No AI review: the Anthropic API rejected the request: Your credit balance is too low")
    argus._review_failed("No AI review: the Anthropic API rejected the request: Your credit balance is too low")
    assert len(argus._alerts) == 3 and "credit has run out" in argus._alerts[2]  # once an hour, not once a clip
    argus._review_failure_said -= REVIEW_FAILURE_ALERT_EVERY + 1
    argus._review_failed("No AI review: the Anthropic API rate limit was hit")
    assert len(argus._alerts) == 4

    db.close()  # a broken check is logged and never stops the loop that calls it
    argus._usage_watch()
    assert "the usage check failed" in caplog.text and len(argus._alerts) == 4


def test_the_allowances_are_settings(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[usage]\nanthropic_credit_usd = 25\ngroq_audio_seconds_a_day = 28800\n", encoding="utf-8")
    cfg = load_config(path, resolve_tools=False)
    assert cfg.usage == UsageCfg(anthropic_credit_usd=25, groq_audio_seconds_a_day=28800)
    path.write_text("", encoding="utf-8")
    assert load_config(path, resolve_tools=False).usage == UsageCfg()  # nothing written down, nothing watched but the cap
    path.write_text("[usage]\nanthropic_credit_usd = -1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="0 or more"):
        load_config(path, resolve_tools=False)
