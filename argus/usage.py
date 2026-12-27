"""Warnings before an allowance runs out, so the owner hears at 70% and not when clips stop.

Three things can run out, and Argus can see how close each is:

  AI review today     the day's spend against daily_cap_gbp. At the cap nothing postable is made
                      until midnight.
  Anthropic credit    everything Argus has ever spent on reviews, against the credit that was loaded.
                      Argus cannot see the balance, so this is only as good as the figure written
                      in config.toml ([usage] anthropic_credit_usd). When the credit is gone every
                      review fails and nothing posts by itself.
  transcription       seconds of audio sent to Groq in the last 24 hours, against its daily
                      allowance. Past it, clips have no captions and the review has no speech to read.

Each is announced once at 70% and once at 90%, through the same alerts as everything else, so it
reaches the owner. The day's readings start again each day.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .config import ReviewCfg, UsageCfg
from .db import Database

LEVELS = (0.9, 0.7)  # highest first: a reading already past both is announced once, at the higher


@dataclass(frozen=True, slots=True)
class Reading:
    kind: str  # "ai_day", "ai_credit" or "audio"
    key: str  # what its warnings are remembered under; holds the day for the two that start again daily
    used: float
    limit: float

    @property
    def share(self) -> float:
        return self.used / self.limit if self.limit > 0 else 0.0


def readings(db: Database, review: ReviewCfg, usage: UsageCfg, *, now: float | None = None) -> list[Reading]:
    now = time.time() if now is None else now
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    found = [Reading("ai_day", f"ai_day:{day}", db.spend_on(day), review.daily_cap_gbp * review.usd_per_gbp)]
    if usage.anthropic_credit_usd > 0:
        found.append(Reading("ai_credit", "ai_credit", db.total_spend(), usage.anthropic_credit_usd))
    if usage.groq_audio_seconds_a_day > 0:
        found.append(Reading("audio", f"audio:{day}", db.audio_seconds_since(now - 86400), usage.groq_audio_seconds_a_day))
    return found


def describe(reading: Reading) -> str:
    share = f"{reading.share:.0%}"
    if reading.kind == "ai_day":
        return (f"AI review spend has reached {share} of today's cap (${reading.used:.2f} of ${reading.limit:.2f}). "
                "At the cap nothing postable is made until midnight. To raise it: daily_cap_gbp in config.toml, then restart.")
    if reading.kind == "ai_credit":
        return (f"Argus has spent ${reading.used:.2f} on AI review since it began, {share} of the ${reading.limit:.0f} of "
                "Anthropic credit written in config.toml. Argus cannot see your real balance: check it in the Anthropic "
                "Console and top up. If it runs out, nothing is reviewed and nothing posts by itself.")
    return (f"Transcription has used {share} of Groq's daily allowance ({reading.used / 3600:.1f} of "
            f"{reading.limit / 3600:.0f} hours of audio in the last 24 hours). Past it, clips have no captions and a worse "
            "review. Moving the Groq account to the Developer plan lifts the limit.")


def warnings(found: list[Reading], said: set[str]) -> list[str]:
    """The warnings now due: one for each reading that has passed a level it was not announced at.

    `said` remembers what has been announced and is added to here."""
    due: list[str] = []
    for reading in found:
        for level in LEVELS:
            if reading.share >= level:
                if f"{reading.key}:{level}" not in said:
                    due.append(describe(reading))
                said.update(f"{reading.key}:{lower}" for lower in LEVELS if lower <= level)
                break
    return due


def review_failure(reason: str) -> str:
    """What to tell the owner when reviews are failing. Fixed wording: the service's own error text is never passed on."""
    low = reason.lower()
    if "credit balance" in low or "billing" in low:
        why = "Anthropic says the credit has run out: top it up in the Anthropic Console."
    elif "rate limit" in low:
        why = "Anthropic's rate limit was hit: too many reviews at once for the account's tier."
    elif "key" in low:
        why = "The Anthropic API key was refused."
    else:
        why = "The reason is in the log on the PC."
    return ("The AI review is failing, so clips are coming out without a title or review and wait for your tap. "
            + why)
