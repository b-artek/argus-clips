"""Where a finished clip may go, and sending it there.

The posting service does the uploading. This file keeps the record: which
accounts are connected, which clip has gone to which account, and what came of
it. One clip gets one post per account, however many times it is asked for.

Everything here blocks on the network, so the app calls it from a worker thread.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

from .config import DEFAULT_PAGE, CampaignCfg, ChannelCfg, PageCfg, norm_handle
from .db import Database
from .gate import closed_for
from .pipeline.review import Review
from .post.base import (FAILED, HELD, PLATFORM_NAMES, PLATFORMS, POSTED, Account, Metrics, Poster, PostError,
                        PostRequest, PostResult, refusal)

log = logging.getLogger(__name__)

ACTIVE = ("posting", "posted", "held")  # a post in one of these states is not asked for again


# Five (an earlier limit was eight). Instagram is widely reported to cap a post at five hashtags since
# December 2025; no statement from Instagram itself was found, so this is insurance, not a known rule.
# A campaign's own hashtags come first, so they are the ones kept.
MAX_HASHTAGS = 5


def day_and_time(ts: float) -> str:
    """A time as the owner reads it: "Thu 11:46"."""
    return time.strftime("%a %H:%M", time.localtime(ts))


def post_text(review: Review, channel: ChannelCfg, campaign: CampaignCfg | None = None,
              caption: str = "") -> tuple[str, str, tuple[str, ...]]:
    """Title, caption and tags for a clip's posts.

    A paid campaign clip tags the accounts the campaign asks for and carries the campaign's hashtags
    ahead of the review's own, and #ad last. Its disclosure is burned onto the video for the whole
    clip, and on TikTok the platform's own "Paid partnership" label goes on as well.

    Captions used to begin "Ad: ". That was dropped because viewers left a TikTok post within a
    second; the caption now opens on the hook.
    """
    handle = channel.handle or f"@{channel.login}"
    # `caption` is the owner's own wording from the dashboard. It replaces the reviewer's line only:
    # the credit, the accounts to tag and the hashtags (with #ad on a paid clip) are still added.
    first = " ".join(caption.split()) or review.caption or review.hook_title
    if "cutscene_reaction" in review.flags and not first.lower().startswith("spoiler"):
        first = f"Spoiler: {first}"  # said here and not left to the reviewer, so it is never missed
    disclosure = channel.disclosure or (campaign.disclosure if campaign else "")
    credit = campaign.overlay if campaign and campaign.overlay else f"{handle} on Twitch"
    mentions = [m if m.startswith("@") else f"@{m}" for m in (campaign.mentions if campaign else ())]
    extra = [m for m in mentions if m.lower() not in credit.lower().split()]
    lines = [first, " ".join([credit, *extra])]
    tags: list[str] = []
    for tag in (*(campaign.hashtags if campaign else ()), *review.hashtags):
        tag = tag.lstrip("#").strip().lower()
        if tag and tag not in tags:
            tags.append(tag)
    if disclosure:  # always kept, so it is never the one cut by the limit
        tags = [t for t in tags if t != "ad"][:MAX_HASHTAGS - 1] + ["ad"]
    tags = tags[:MAX_HASHTAGS]
    if tags:
        lines.append(" ".join(f"#{tag}" for tag in tags))
    return review.hook_title or review.caption[:60], "\n".join(lines), tuple(tags)


class Posting:
    def __init__(self, db: Database, poster: Poster, *, never_post: frozenset[str] = frozenset(),
                 campaigns: dict[str, CampaignCfg] | None = None, pages: tuple[PageCfg, ...] = ()):
        self.db = db
        self.pages = {p.name: p for p in pages}
        self._page_of_login = {login: p.name for p in pages for login in p.channels}
        self.poster = poster
        self.never_post = never_post  # channel logins marked never_post in config.toml
        self.campaigns = campaigns or {}  # channel login -> the rules of the campaign it is tied to
        self.connected = False

    def allowed(self, login: str) -> tuple[str, ...]:
        """The platforms a channel's clips may go to: all of them, or the ones its campaign accepts."""
        campaign = self.campaigns.get(login)
        return tuple(p for p in PLATFORMS if campaign is None or p in campaign.platforms)

    # Accounts --------------------------------------------------------------------------
    def connect(self) -> list[Account]:
        """Read the connected accounts from the service. Raises PostError if the service cannot be used."""
        accounts = self.poster.accounts()
        self.db.sync_accounts(self.poster.name, accounts)
        cut_off = self.db.fail_interrupted_posts()
        if cut_off:
            log.warning("%d post(s) were cut off by the last stop; they can be sent again", cut_off)
        self.connected = bool(accounts)
        return accounts

    def metrics(self, post_ref: str) -> Metrics | None:
        """A live post's views and reactions so far, or None while the service is still fetching them."""
        return self.poster.metrics(post_ref)

    # Pages ----------------------------------------------------------------------
    def page_names(self) -> list[str]:
        return [DEFAULT_PAGE, *self.pages]

    def page_of(self, clip_id: int) -> str:
        """The page a clip goes to: where the owner moved it, else its streamer's page, else Argus."""
        clip = self.db.clip(clip_id)
        if clip is None:
            return DEFAULT_PAGE
        chosen = clip["page"] if "page" in clip.keys() else None
        if chosen and (chosen == DEFAULT_PAGE or chosen in self.pages):
            return chosen
        return self._page_of_login.get(clip["login"], DEFAULT_PAGE)

    def page_of_account(self, account: sqlite3.Row) -> str:
        handle = norm_handle(account["handle"])
        return next((p.name for p in self.pages.values() if p.handle(account["platform"]) == handle), DEFAULT_PAGE)

    def page_connected(self, page: str) -> bool:
        """True when at least one of the page's own accounts is connected (the Argus page always is)."""
        if page not in self.pages:
            return True
        return any(self.page_of_account(a) == page for a in self.db.accounts())

    def account_for(self, platform: str, page: str | None = None) -> sqlite3.Row | None:
        """The account a platform's posts go to for a page: the page's own account when it is connected,
        otherwise the Argus page's (the first account no page has claimed)."""
        accounts = [a for a in self.db.accounts() if a["platform"] == platform]
        cfg = self.pages.get(page or "")
        want = cfg.handle(platform) if cfg is not None else ""
        if want:
            mine = next((a for a in accounts if norm_handle(a["handle"]) == want), None)
            if mine is not None:
                return mine
        claimed = {p.handle(platform) for p in self.pages.values()} - {""}
        return next((a for a in accounts if norm_handle(a["handle"]) not in claimed), None)

    def page_cap(self, platform: str, page: str | None) -> int:
        """A page's own daily limit for this platform: 0 when it has none, or when its own account is not
        connected and the post would go to the Argus page's account instead."""
        cfg = self.pages.get(page or "")
        if cfg is None or not cfg.daily_cap or not cfg.handle(platform):
            return 0
        account = self.account_for(platform, page)
        return cfg.daily_cap if account is not None and norm_handle(account["handle"]) == cfg.handle(platform) else 0

    def slots(self) -> list[tuple[str, str, sqlite3.Row]]:
        """Every connected account as (page, platform, account), the Argus page first."""
        order = {name: i for i, name in enumerate(self.page_names())}
        rows = [(self.page_of_account(a), a["platform"], a) for a in self.db.accounts()]
        return sorted(rows, key=lambda r: (order.get(r[0], 99), PLATFORMS.index(r[1]) if r[1] in PLATFORMS else 9))

    def platforms(self) -> list[str]:
        have = {a["platform"] for a in self.db.accounts()}
        return [p for p in PLATFORMS if p in have]

    def describe(self) -> str:
        accounts = self.db.accounts()
        if not accounts:
            return "no accounts connected"
        return ", ".join(f"{PLATFORM_NAMES.get(a['platform'], a['platform'])} {a['handle']}" for a in accounts)

    # A platform that has said to stay away ---------------------------------------------
    def closed_until(self, platform: str, page: str | None = None) -> float:
        """The time a platform's refusal said to wait until, for the page's account. 0, or a time already
        past, means it is open.

        Kept in the database, so a restart does not send Argus back to a platform that has asked for a day.
        Each account has its own; a single per-platform value applies to the default page.
        """
        account = self.account_for(platform, page)
        if account is None:
            return 0.0
        keys = [f"closed:{platform}:{account['id']}"]
        if self.page_of_account(account) == DEFAULT_PAGE:
            keys.append(f"closed:{platform}")
        best = 0.0
        for key in keys:
            try:
                best = max(best, float(self.db.get_setting(key) or 0))
            except ValueError:
                pass
        return best

    # What a clip still needs -----------------------------------------------------------
    def waiting(self, clip_id: int) -> list[str]:
        """Platforms with a connected account that this clip has not gone to (a failed post counts as not gone)."""
        clip = self.db.clip(clip_id)
        if clip is None or clip["state"] != "rendered" or clip["login"] in self.never_post:
            return []
        done = {p["platform"] for p in self.db.posts_for_clip(clip_id) if p["status"] in ACTIVE}
        allowed = self.allowed(clip["login"])
        return [p for p in self.platforms() if p not in done and p in allowed]

    def available(self, clip_id: int) -> list[str]:
        """The platforms a clip can be posted to now: not posted there yet, the account for its page
        connected (its own, or the Argus page's), and not closed by the platform."""
        page = self.page_of(clip_id)
        now = time.time()
        return [p for p in self.waiting(clip_id)
                if self.account_for(p, page) is not None and self.closed_until(p, page) <= now]

    def links(self, clip_id: int) -> dict[str, str]:
        return {p["platform"]: p["url"] for p in self.db.posts_for_clip(clip_id) if p["status"] == "posted" and p["url"]}

    # Sending ---------------------------------------------------------------------------
    def send(self, clip_id: int, platform: str, channel: ChannelCfg, *, mode: str, seen_by_owner: bool = False) -> PostResult:
        """Post one finished clip to one platform. `mode` is "auto" or "tap"."""
        clip = self.db.clip(clip_id)
        if clip is None:
            return PostResult(FAILED, error="that clip is no longer on record")
        if channel.never_post or clip["login"] in self.never_post:
            return PostResult(FAILED, error=f"{clip['login']} is marked never_post in config.toml")
        if clip["state"] != "rendered" or not clip["out_path"]:
            return PostResult(FAILED, error=f"the clip is {str(clip['state']).replace('_', ' ')}, not ready to post")
        try:
            stored = json.loads(clip["review"]) if clip["review"] else None
            review = Review.from_dict(stored) if isinstance(stored, dict) else None
        except (TypeError, ValueError):
            review = None
        if review is None or not (review.hook_title or review.caption):
            return PostResult(FAILED, error="this clip was made without the AI review, so it has no title or caption. "
                                            "Save the video and post it by hand")
        campaign = self.campaigns.get(clip["login"])
        if platform not in self.allowed(clip["login"]):
            return PostResult(FAILED, error=f"the campaign \"{campaign.name}\" does not take posts on "
                                            f"{PLATFORM_NAMES.get(platform, platform)}")
        own = clip["caption_override"] if "caption_override" in clip.keys() else None
        title, caption, tags = post_text(review, channel, campaign, own or "")
        return self.send_video(clip_id, platform, Path(clip["out_path"]), title=title, caption=caption, tags=tags,
                               mode=mode, seen_by_owner=seen_by_owner, page=self.page_of(clip_id),
                               paid_partnership=bool(campaign and campaign.tiktok_paid_label))

    def send_video(self, clip_id: int, platform: str, video: Path, *, title: str, caption: str,
                   tags: tuple[str, ...] = (), mode: str, seen_by_owner: bool = False, private: bool = False,
                   paid_partnership: bool = False, page: str | None = None) -> PostResult:
        account = self.account_for(platform, page)
        if account is None:
            return PostResult(FAILED, error=f"no {PLATFORM_NAMES.get(platform, platform)} account is connected")
        request = PostRequest(clip_id=clip_id, platform=platform, account_ref=account["provider_ref"], video=video,
                              title=title, caption=caption, tags=tags, private=private, seen_by_owner=seen_by_owner,
                              paid_partnership=paid_partnership)
        reason = refusal(request)
        if reason:  # checked before anything is recorded or sent
            return PostResult(FAILED, error=reason)
        closed = self.closed_until(platform, page)
        if closed > time.time():  # nothing is sent, whoever asked: more requests only add to the refusals
            return PostResult(FAILED, error=f"{PLATFORM_NAMES.get(platform, platform)} is closed until {day_and_time(closed)}. "
                                            "Nothing was sent")
        post_id = self.db.start_post(clip_id, account["id"], mode)
        if post_id is None:
            return PostResult(FAILED, error="this clip is already posted, or on its way, on that account")
        try:
            result = self.poster.post(request)
        except PostError as e:
            result = PostResult(FAILED, error=str(e), retry=True)
        except Exception as e:  # whatever went wrong, the post must not stay marked as on its way
            log.exception("posting clip %d to %s broke", clip_id, platform)
            result = PostResult(FAILED, error=f"an unexpected error ({type(e).__name__}); the log has the details")
        self.db.finish_post(post_id, status=result.status, url=result.url, provider_post_id=result.post_ref, error=result.error)
        rest = closed_for(result.error) if result.status == FAILED else 0.0
        if rest:
            self.db.set_setting(f"closed:{platform}:{account['id']}", f"{time.time() + rest:.0f}")
            log.warning("%s refused a post and said to wait: nothing more is sent there until %s", platform,
                        day_and_time(time.time() + rest))
        log.info("clip %d to %s (%s): %s%s", clip_id, platform, mode, result.status,
                 f": {result.error}" if result.error else "", extra={"clip": clip_id, "platform": platform})
        return result

    def recheck(self, post: sqlite3.Row) -> PostResult:
        """Ask the service about a post that was not live yet, and record the answer."""
        try:
            result = self.poster.check(post["provider_post_id"], post["platform"])
        except PostError as e:
            return PostResult(HELD, post_ref=post["provider_post_id"], error=str(e))
        if post["status"] == "posted":
            # Already live and only missing its link. Nothing the service says now may un-post it here,
            # or the clip could be sent a second time.
            if result.status == POSTED and result.url:
                self.db.finish_post(post["id"], status="posted", url=result.url)
                return result
            return PostResult(POSTED, post_ref=post["provider_post_id"])
        # A post that waited in a platform's queue went live now, not when it was asked for. Its time
        # is what the 24-hour counts and the view readings go by.
        went_live = time.time() if result.status == POSTED else None
        self.db.finish_post(post["id"], status=result.status, url=result.url, provider_post_id=result.post_ref,
                            error=result.error, posted_at=went_live)
        return result
