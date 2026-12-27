"""Posting through Zernio (zernio.com), which holds the connections to YouTube, Instagram and TikTok.

Written from docs.zernio.com (API reference) as read when this was written:

  GET  /accounts                              the connected accounts
  POST /media/presign                         where to upload a local file
  PUT  <uploadUrl>                            the upload itself: it goes to storage, with no API key
  POST /posts  with publishNow                publishes while the request waits, so it can take minutes
  GET  /posts/{id}                            where a post has got to
  GET  /accounts/{id}/tiktok/creator-info     what TikTok allows this account to do
  GET  /analytics?postId=                     a post's views and reactions (zernio.com/openapi.json)

Zernio cannot delete a post once it is live. Taking one down is done in the platform's own app.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path

import httpx

from .base import FAILED, HELD, PLATFORMS, POSTED, Account, Metrics, PostError, PostRequest, PostResult, refusal

log = logging.getLogger(__name__)

BASE_URL = "https://zernio.com/api/v1"
YOUTUBE_GAMING = "20"  # YouTube's category number for Gaming
WORKING = frozenset({"pending", "processing", "uploading", "publishing", "scheduled"})
TEMPORARY = frozenset({429, 500, 502, 503, 504})


class _TimedOut(Exception):
    pass


def fit_tags(tags: tuple[str, ...]) -> list[str]:
    """YouTube's limits: 100 characters a tag, 500 in all."""
    kept: list[str] = []
    total = 0
    for tag in tags:
        tag = tag.strip()[:100]
        if tag and tag not in kept and total + len(tag) <= 500:
            kept.append(tag)
            total += len(tag)
    return kept


def build_body(request: PostRequest, media_url: str, *, tiktok: dict | None = None) -> dict:
    """The JSON for POST /posts: one video to one account, published now."""
    entry: dict = {"platform": request.platform, "accountId": request.account_ref}
    body: dict = {
        "content": request.caption,
        "mediaItems": [{"type": "video", "url": media_url}],
        "platforms": [entry],
        "publishNow": True,
    }
    if request.platform == "youtube":
        entry["platformSpecificData"] = {
            "title": (request.title or request.caption)[:100],
            "visibility": "private" if request.private else "public",
            "categoryId": YOUTUBE_GAMING,
            "madeForKids": False,
        }
        if request.tags:
            body["tags"] = fit_tags(request.tags)
    elif request.platform == "instagram":
        # A single video with no contentType is published as a Reel. shareToFeed also shows it on the profile grid.
        entry["platformSpecificData"] = {"shareToFeed": True}
    elif request.platform == "tiktok":
        if not request.seen_by_owner:
            # The two flags below tell TikTok the account holder previewed the video and agreed to post it.
            raise PostError("refusing to build a TikTok post for a clip the owner has not seen")
        if request.private:
            # A test upload. Accounts connected through TikTok's Business app (every new connection)
            # can only publish videos publicly, so a private test goes to the account holder's TikTok
            # inbox as a draft instead: nothing is published, and they discard it in the app.
            body["tiktokSettings"] = {"draft": True, "content_preview_confirmed": True, "express_consent_given": True}
        else:
            body["tiktokSettings"] = {
                "privacy_level": "PUBLIC_TO_EVERYONE",
                "allow_comment": True,
                "allow_duet": True,
                "allow_stitch": True,
                **(tiktok or {}),
                "content_preview_confirmed": True,
                "express_consent_given": True,
            }
            if request.paid_partnership:
                # TikTok's own "Paid partnership" label. Zernio's TikTok page names the
                # field and its values but shows no example with it, so its place here, beside the other
                # TikTok settings, is the natural reading and not yet seen working. It is only sent for
                # a campaign that asks for it (tiktok_paid_label), and a refusal shows as a failed post.
                body["tiktokSettings"]["commercialContentType"] = "brand_content"
    return body


def _message(status: int, data: dict) -> str:
    for key in ("error", "message"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:300]
    return f"Zernio answered with HTTP {status}"


def parse_result(status: int, data: dict, platform: str) -> PostResult:
    """What a POST /posts or GET /posts/{id} answer means for one platform."""
    post = data.get("post") if isinstance(data.get("post"), dict) else {}
    entries = [e for e in post.get("platforms") or [] if isinstance(e, dict)]
    entry = next((e for e in entries if str(e.get("platform", "")).lower() == platform), entries[0] if entries else {})
    ref = str(post.get("_id") or post.get("id") or "")
    url = str(entry.get("platformPostUrl") or "")
    state = str(entry.get("status") or post.get("status") or "").lower()

    if status == 409:
        details = data.get("details") if isinstance(data.get("details"), dict) else {}
        existing = str(details.get("existingPostId") or "")
        if existing:  # Zernio already has this clip for this account, from an attempt whose answer never arrived
            return PostResult(HELD, post_ref=existing)
        return PostResult(FAILED, error=_message(status, data), retry=data.get("code") == "idempotency_conflict")
    if status < 300:
        if state == "published":
            return PostResult(POSTED, url=url, post_ref=ref)
        if state in WORKING:
            # Over a platform's daily limit Zernio keeps the post and says so here: "TikTok allows 15
            # video posts per account per day through the Business API. This post is queued and will
            # publish automatically after <time>." The time it gives is the next place to free up,
            # the same for every post in the queue, so it is not passed on.
            notice = str(entry.get("errorMessage") or "").lower()
            return PostResult(HELD, url=url, post_ref=ref, queued="queued" in notice and "publish automatically" in notice)
    results = [r for r in data.get("platformResults") or [] if isinstance(r, dict)]
    error = entry.get("errorMessage") or next(
        (r.get("error") for r in results if str(r.get("platform", "")).lower() == platform and r.get("error")), None
    ) or _message(status, data)
    return PostResult(FAILED, url=url, post_ref=ref, error=str(error)[:300], retry=status in TEMPORARY)


class ZernioPoster:
    name = "zernio"

    def __init__(self, api_key: str, *, client: httpx.Client | None = None, base_url: str = BASE_URL):
        if not api_key:
            raise PostError("ZERNIO_API_KEY is empty")
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self._base = base_url.rstrip("/")
        # Publishing waits for the platform to take the video, so reads are given a long time.
        self._client = client or httpx.Client(timeout=httpx.Timeout(30.0, read=600.0, write=600.0))

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, path: str, *, headers: dict | None = None, **kwargs) -> tuple[int, dict]:
        try:
            response = self._client.request(method, self._base + path, headers={**self._auth, **(headers or {})}, **kwargs)
        except httpx.TimeoutException:
            raise _TimedOut from None
        except httpx.HTTPError as e:
            raise PostError(f"Zernio could not be reached ({type(e).__name__})") from None
        if response.status_code == 401:
            raise PostError("Zernio rejected the API key. Check ZERNIO_API_KEY in .env")
        try:
            data = response.json() if response.content else {}
        except ValueError:
            data = {}
        return response.status_code, data if isinstance(data, dict) else {}

    # Accounts --------------------------------------------------------------------------
    def accounts(self) -> list[Account]:
        try:
            status, data = self._call("GET", "/accounts")
        except _TimedOut:
            raise PostError("Zernio did not answer in time") from None
        if status != 200:
            raise PostError(_message(status, data))
        found: list[Account] = []
        for item in data.get("accounts") or []:
            if not isinstance(item, dict):
                continue
            platform = str(item.get("platform") or "").lower()
            ref = str(item.get("_id") or item.get("id") or "")
            if platform not in PLATFORMS or not ref or item.get("isActive") is False:
                continue
            handle = str(item.get("username") or item.get("displayName") or item.get("name") or ref)
            found.append(Account(ref=ref, platform=platform, handle=handle))
        return found

    # Posting ---------------------------------------------------------------------------
    def post(self, request: PostRequest) -> PostResult:
        reason = refusal(request)
        if reason:
            return PostResult(FAILED, error=reason)
        try:
            tiktok = None
            if request.platform == "tiktok":
                tiktok = self._tiktok_rules(request)
                if isinstance(tiktok, PostResult):
                    return tiktok
            media_url = self._upload(request.video, f"argus-clip-{request.clip_id}.mp4")
            body = build_body(request, media_url, tiktok=tiktok)
            status, data = self._call("POST", "/posts", json=body, headers={"Idempotency-Key": request.key})
        except _TimedOut:
            return PostResult(FAILED, retry=True,
                              error="Zernio did not answer in time. The post may still have gone out; trying again is safe")
        return parse_result(status, data, request.platform)

    def check(self, post_ref: str, platform: str) -> PostResult:
        try:
            status, data = self._call("GET", f"/posts/{post_ref}")
        except _TimedOut:
            return PostResult(HELD, post_ref=post_ref, error="Zernio did not answer in time")
        if status == 404:
            return PostResult(FAILED, post_ref=post_ref, error="Zernio no longer has this post")
        result = parse_result(status, data, platform)
        return result if result.post_ref else dataclasses.replace(result, post_ref=post_ref)

    def metrics(self, post_ref: str) -> Metrics | None:
        """A post's numbers from GET /analytics?postId=. Seen working for all three platforms.

        The first time a post is asked about, Zernio answers 202 while it fetches the numbers from the
        platform; asked again a minute later it has them. None means "not yet, ask again".
        """
        try:
            status, data = self._call("GET", "/analytics", params={"postId": post_ref}, timeout=30.0)
        except _TimedOut:
            return None
        if status == 202:
            return None
        if status != 200:
            raise PostError(_message(status, data))
        numbers = data.get("analytics") if isinstance(data.get("analytics"), dict) else {}

        def count(name: str) -> int:
            value = numbers.get(name)
            return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0

        return Metrics(views=count("views"), likes=count("likes"), comments=count("comments"),
                       shares=count("shares"), saves=count("saves"))

    def _tiktok_rules(self, request: PostRequest) -> dict | PostResult:
        """Ask what TikTok allows this account, and fit the post to it. A PostResult means: do not post."""
        status, data = self._call("GET", f"/accounts/{request.account_ref}/tiktok/creator-info", params={"mediaType": "video"})
        if status != 200:
            return PostResult(FAILED, error=f"could not read TikTok's rules for the account: {_message(status, data)}",
                              retry=status in TEMPORARY)
        creator = data.get("creator") if isinstance(data.get("creator"), dict) else {}
        if creator.get("canPostMore") is False:
            return PostResult(FAILED, error="TikTok says this account cannot post any more for now", retry=True)
        if request.private:
            return {}  # a test goes to the inbox as a draft, which has no privacy level or interaction settings
        allowed = [str(level.get("value")) for level in data.get("privacyLevels") or [] if isinstance(level, dict)]
        wanted = "PUBLIC_TO_EVERYONE"
        if allowed and wanted not in allowed:
            return PostResult(FAILED, error="TikTok does not allow public posts from this account through Zernio "
                                            f"(it allows: {', '.join(allowed)})")
        limits = data.get("postingLimits") if isinstance(data.get("postingLimits"), dict) else {}
        toggles = limits.get("interactionSettings") if isinstance(limits.get("interactionSettings"), dict) else {}

        def on(name: str) -> bool:  # an interaction the creator switched off in the app must stay off
            setting = toggles.get(name)
            return not (isinstance(setting, dict) and setting.get("enabled") is False)

        return {"privacy_level": wanted, "allow_comment": on("allow_comment"), "allow_duet": on("allow_duet"),
                "allow_stitch": on("allow_stitch")}

    def _upload(self, video: Path, name: str) -> str:
        """Put the file where the platforms can fetch it. Returns its public address."""
        status, data = self._call("POST", "/media/presign",
                                  json={"filename": name, "contentType": "video/mp4", "size": video.stat().st_size})
        if status != 200 or not data.get("uploadUrl") or not data.get("publicUrl"):
            raise PostError(f"Zernio would not take the upload: {_message(status, data)}")
        try:
            # Straight to storage: no API key on this request, and the upload address is never logged.
            response = self._client.put(str(data["uploadUrl"]), content=video.read_bytes(), headers={"Content-Type": "video/mp4"})
        except httpx.TimeoutException:
            raise _TimedOut from None
        except httpx.HTTPError as e:
            raise PostError(f"the upload failed ({type(e).__name__})") from None
        if response.status_code not in (200, 201, 204):
            raise PostError(f"the upload was refused (HTTP {response.status_code})")
        return str(data["publicUrl"])
