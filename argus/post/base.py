"""What a posting service has to do, in the terms the rest of Argus uses.

A service (Zernio today) is asked for the connected accounts and is handed one
request per clip per account. The rules that must hold whichever service is in
use live here, in `refusal`, so that no adapter can forget them.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

PLATFORMS = ("youtube", "instagram", "tiktok")
PLATFORM_NAMES = {"youtube": "YouTube Shorts", "instagram": "Instagram Reels", "tiktok": "TikTok"}

# What became of a post.
POSTED = "posted"  # live, with a link
HELD = "held"  # the service has it but it is not live yet (still processing, or queued behind its hourly cap)
FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Account:
    ref: str  # the service's own id for the connected account
    platform: str
    handle: str


@dataclass(frozen=True, slots=True)
class PostRequest:
    clip_id: int
    platform: str
    account_ref: str
    video: Path
    title: str  # short; YouTube shows it as the video's title
    caption: str  # the text under the post, hashtags included
    tags: tuple[str, ...] = ()
    private: bool = False  # a test upload nobody else can see
    seen_by_owner: bool = False  # the owner watched this clip and tapped to post it
    paid_partnership: bool = False  # mark it with the platform's own paid-partnership label, where it has one

    @property
    def key(self) -> str:
        """The same for every attempt at this post, so the service can drop a repeat instead of posting twice."""
        return f"argus-clip-{self.clip_id}-{self.platform}-{self.account_ref}{'-test' if self.private else ''}"


@dataclass(frozen=True, slots=True)
class PostResult:
    status: str  # POSTED, HELD or FAILED
    url: str = ""
    post_ref: str = ""  # the service's id for the post, to ask about it later
    error: str = ""
    retry: bool = False  # the failure looked temporary: worth another go
    # HELD because the platform's own daily limit is full: the service keeps the post and publishes
    # it when a place frees, which can be many hours away.
    queued: bool = False


@dataclass(frozen=True, slots=True)
class Metrics:
    """How a live post is doing, as the platform reports it through the service."""

    views: int = 0
    likes: int = 0
    comments: int = 0
    shares: int = 0
    saves: int = 0


class PostError(Exception):
    """The posting service could not be used at all (bad key, no network, an answer that makes no sense)."""


class Poster(Protocol):
    name: str

    def accounts(self) -> list[Account]:
        """The connected accounts Argus may post to."""

    def post(self, request: PostRequest) -> PostResult:
        """Upload and publish one clip to one account. Blocks until the service answers."""

    def check(self, post_ref: str, platform: str) -> PostResult:
        """Where a post that was HELD has got to."""

    def metrics(self, post_ref: str) -> Metrics | None:
        """A live post's views and reactions so far. None while the service is still fetching them."""


def refusal(request: PostRequest) -> str | None:
    """Why this post must not be sent, whichever service is in use. None when it may go."""
    if request.platform not in PLATFORMS:
        return f"{request.platform} is not a platform Argus posts to"
    if request.platform == "tiktok" and not request.seen_by_owner:
        # TikTok's rules require the account holder to have previewed the video and agreed to post it.
        return "TikTok posts need your tap: this clip has not been seen"
    if request.platform == "instagram" and request.private:
        return "Instagram has no private upload, so there is nothing to test privately"
    if not request.video.is_file():
        return "the video file is missing (old clips are deleted: see [keep] in config.toml)"
    if not request.caption.strip() and not request.title.strip():
        return "the clip has no title or caption"
    return None
