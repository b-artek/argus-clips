"""The gate: may this clip post by itself, or does it wait for a tap?

Two questions, both answered with plain reasons so the Telegram feed can say
why a clip is waiting:

  clip_gate     is the clip itself safe to post without a person looking at it?
  account_gate  is this account allowed another automatic post right now?

TikTok is never automatic: its rules expect the account holder to have seen the
clip, so every TikTok post waits for a tap whatever the gate says.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .config import CampaignCfg, ChannelCfg, ReviewCfg
from .db import Database
from .pipeline.review import Review, hides_game

TAP_ONLY_PLATFORMS = frozenset({"tiktok"})
FACE_LAYOUTS = frozenset({"stack", "wide"})  # layouts that show the streamer's camera ("blur" means none was found)
DAILY_CAP = 8
MIN_GAP_S = 20 * 60

FLAG_WORDS = {
    "nudity": "nudity or sexual content",
    "slurs_or_hate": "slurs or hateful language",
    "real_world_harm": "real-world harm",
    "private_info": "private information",
    "minors": "a child is shown",
    "gambling": "gambling",
    "cutscene_or_spoiler": "a cutscene or story spoiler",
    "cutscene_reaction": "a cutscene the streamer reacts to",
    "music": "copyrighted music",
    "someone_elses_video": "it mostly shows someone else's video",
}


@dataclass(frozen=True, slots=True)
class Decision:
    auto: bool
    reasons: tuple[str, ...] = ()  # why it is waiting; empty when auto is True
    # Set when the only thing in the way is the gap between an account's posts: the seconds left of it.
    # Waiting that long and asking again is enough, where a daily limit would not be.
    retry_s: float = 0.0

    def __bool__(self) -> bool:
        return self.auto


def clip_gate(*, channel: ChannelCfg, review: Review | None, reviewed: bool, cfg: ReviewCfg,
              paused: bool = False, campaign: CampaignCfg | None = None, layout: str | None = None,
              muted: bool = False) -> Decision:
    """Every rule must pass for a clip to post without a tap.

    `campaign` is the paid campaign the channel is tied to and `layout` how the clip was laid out
    ("stack" has the facecam on top, "wide" is a stream that is all camera, "blur" means no face was found).
    `muted` is true when the owner has switched this streamer's auto-posting off from Telegram with /mute.
    """
    reasons: list[str] = []
    if muted:
        reasons.append(f"{channel.login} is muted: you switched its auto-posting off with /mute")
    if campaign is not None:
        if campaign.approve_first:
            reasons.append("the campaign approves each clip before it is posted: send it there first, then tap")
        if campaign.require_facecam and layout == "blur":
            reasons.append("the campaign needs the facecam on screen and none was found")
        if review is not None and reviewed:
            length = review.end_s - review.start_s
            if campaign.max_s and length > campaign.max_s + 0.5:
                reasons.append(f"it is {length:.0f} seconds long and the campaign takes {campaign.max_s:.0f} at most")
            if campaign.min_s and length < campaign.min_s - 0.5:
                reasons.append(f"it is {length:.0f} seconds long and the campaign wants {campaign.min_s:.0f} at least")
    if paused:
        reasons.append("posting is paused")
    if channel.never_post:
        reasons.append(f"{channel.login} is marked never_post, so its clips cannot be posted")
    elif not channel.auto_post:
        if channel.basis == "none":
            reasons.append(f"{channel.login} has no stated permission to clip, so its clips wait for you")
        else:
            reasons.append(f"auto-posting is switched off for {channel.login}")
    if review is None or not reviewed:
        reasons.append("the clip was not reviewed by the AI")
    else:
        if not review.worth_posting or not cfg.clears(review.score, review.confidence, cfg.min_score):
            reasons.append(f"the review scored it {review.score} out of 10")
        elif not cfg.clears(review.score, review.confidence, cfg.auto_post_min_score):
            reasons.append(f"the review scored it {review.score} out of 10, and only {cfg.auto_post_min_score} "
                           "or more posts by itself")
        if review.confidence < cfg.auto_post_confidence:
            reasons.append(f"the review was only {review.confidence:.0%} sure")
        for flag in review.flags:
            if flag == "cutscene_reaction" and cfg.cutscene_reactions_post:
                # A streamer reacting to a cutscene may post by
                # itself, but only with the streamer on camera. With no face it is bare game footage,
                # the kind that platform policies remove.
                if layout not in FACE_LAYOUTS:
                    reasons.append("it is a cutscene, and no facecam was found to show the streamer reacting")
                continue
            if flag == "nudity":
                # Never posts by itself. Where the streamer has a camera panel the game picture is blurred out.
                done = ("the game picture is blurred out in this clip: watch it before you tap"
                        if hides_game(review.flags, layout) else
                        "NOT blurred, there is no separate camera to keep: do not post it as it is")
                reasons.append(f"flagged: {FLAG_WORDS[flag]} ({done})")
                continue
            reasons.append(f"flagged: {FLAG_WORDS.get(flag, flag)}")
        if not review.hook_title:
            reasons.append("the review gave no title")
    return Decision(auto=not reasons, reasons=tuple(reasons))


def account_gate(db: Database, account_id: int, platform: str, *, now: float | None = None,
                 daily_cap: int = DAILY_CAP, min_gap_s: float = MIN_GAP_S) -> Decision:
    """Caps on one account: a daily limit and a minimum gap, counted over posts that went out or are going out."""
    if platform in TAP_ONLY_PLATFORMS:
        return Decision(False, (f"{platform.capitalize()} posts always wait for your tap",))
    now = time.time() if now is None else now
    rows = db.query(
        "SELECT posted_at FROM posts WHERE account_id = ? AND posted_at IS NOT NULL AND posted_at > ? "
        "AND status IN ('posting', 'posted', 'held') ORDER BY posted_at DESC",
        (account_id, now - 86400),
    )
    if len(rows) >= daily_cap:
        return Decision(False, (f"this account has reached its limit of {daily_cap} posts in 24 hours",))
    if rows and now - rows[0]["posted_at"] < min_gap_s:
        left = min_gap_s - (now - rows[0]["posted_at"])
        return Decision(
            False, (f"this account posted less than {min_gap_s / 60:.0f} minutes ago (free in {left / 60:.0f} min)",),
            retry_s=left,
        )
    return Decision(True)


# TikTok's own limit on an account connected through its Business app, which is how every account
# reaches it through Zernio: 15 videos in any 24 hours. Zernio does not refuse the sixteenth. It keeps
# it and publishes it when the oldest of the 15 is a day old (its API description).
# On one busy day 24 taps went into that queue unnoticed, which booked the
# account until late morning two days later.
TIKTOK_VIDEOS_A_DAY = 15


def next_slot(live: list[float], queued: int, now: float, *, cap: int = TIKTOK_VIDEOS_A_DAY,
              window_s: float = 86400.0) -> float:
    """When one more video would go out on an account that takes `cap` in any `window_s`.

    `live` holds the times its videos went out and `queued` is how many are already waiting their
    turn ahead of this one. The answer is `now` when there is room at once.
    """
    times = sorted(t for t in live if t > now - window_s)
    when = now
    for _ in range(queued + 1):
        when = now if len(times) < cap else max(now, times[-cap] + window_s)
        times.append(when)
    return when


UPLOAD_LIMIT_REST_S = 6 * 3600.0
_WAIT = re.compile(r"wait\s+(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", re.IGNORECASE)


def closed_for(error: str) -> float:
    """How long a platform has said to stay away, in seconds, read from a refused post. 0 when the
    refusal says nothing of the kind.

    Zernio's words once YouTube had turned uploads away: "This account is temporarily
    rate-limited. Please wait 23h 27m before posting again." Argus went on sending every clip, and
    31 more were refused that afternoon. YouTube's own words on the first refusal: "You have reached
    your daily YouTube upload limit. Please try again tomorrow."
    """
    text = (error or "").lower()
    if "rate-limited" in text or "rate limited" in text:
        found = _WAIT.search(text)
        hours, minutes = (int(g) if g else 0 for g in found.groups()) if found else (0, 0)
        return hours * 3600.0 + minutes * 60.0 if hours or minutes else 3600.0  # no time given: an hour
    if "upload limit" in text:
        return UPLOAD_LIMIT_REST_S  # "try again tomorrow": the next refusal, if there is one, gives the time
    return 0.0
