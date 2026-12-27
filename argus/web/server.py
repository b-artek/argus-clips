"""The dashboard's web server, run inside Argus so the page and Telegram act through the same code.

A page to show which clips have been posted and which still need posting, with views and so on.
It is served on the PC and, with a password, on a phone on the home Wi-Fi. Tabs To post / Posted /
Skipped, post buttons per platform, a queue that spaces posts through the day, skip and rate, caption
editing, views, platform limits and the campaign pools.

Every action goes through Argus's own methods (`_telegram_action`, `Posting`, the database), so the
rules hold here exactly as in Telegram: TikTok only after the owner has watched the clip, a platform
that said "wait" is sent nothing, a clip goes to an account once.

Without DASHBOARD_PASSWORD in .env the server only listens on this PC (127.0.0.1).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import time
from pathlib import Path

from aiohttp import web

from .. import views
from ..gate import FLAG_WORDS, TIKTOK_VIDEOS_A_DAY
from ..pipeline.review import Review
from ..post.base import PLATFORM_NAMES, PLATFORMS
from ..posting import day_and_time, post_text

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("index.html")
COOKIE = "argus_dash"
COOKIE_DAYS = 30
MAX_CAPTION = 1000
LIST_HOURS = (24, 48, 168, 240)
POSTER_AT_S = 2.0  # the picture a card shows before it is played: this far into the finished clip
POSTER_WIDTH = 360


def poster(ffmpeg: str, clip_path: Path) -> bytes:
    """A small JPEG of the finished clip, for its card. The page shows these instead of loading every video:
    with 120+ video players on one page the browser fetched them all at once and the page crawled."""
    from ..pipeline.media import run

    proc = run([ffmpeg, "-hide_banner", "-v", "error", "-ss", f"{POSTER_AT_S:.1f}", "-i", str(clip_path),
                "-frames:v", "1", "-vf", f"scale={POSTER_WIDTH}:-2", "-f", "image2pipe", "-vcodec", "mjpeg",
                "-q:v", "5", "-"], timeout=30)
    return proc.stdout
SUBMIT_WINDOW_H = 72  # links older than this are no longer listed to send to a campaign's submit page


def token_for(password: str) -> str:
    """What the login cookie holds: derived from the password, so changing the password logs everyone out."""
    return hmac.new(password.encode("utf-8"), b"argus-dashboard-v1", hashlib.sha256).hexdigest()


# What the page shows -------------------------------------------------------------------------------
def _review(row) -> Review | None:
    try:
        data = json.loads(row["review"]) if row["review"] else None
        return Review.from_dict(data) if isinstance(data, dict) else None
    except (TypeError, ValueError):
        return None


def platform_cap(argus, platform: str, page: str | None = None) -> int:
    if hasattr(argus, "cap_for"):
        return argus.cap_for(platform, page)
    return TIKTOK_VIDEOS_A_DAY if platform == "tiktok" else argus.cfg.posting.cap_for(platform)


def clip_card(argus, row, metrics: dict, queued: set[tuple[int, str]]) -> dict:
    """Everything the page needs to draw one clip."""
    review = _review(row)
    clip_id = row["id"]
    channel = argus.channels.get(row["login"])
    campaign = argus.campaigns.get(row["login"])
    posts = {p["platform"]: p for p in argus.db.posts_for_clip(clip_id)}
    waiting = argus.posting.waiting(clip_id) if argus.posting is not None else []
    allowed = argus.posting.allowed(row["login"]) if argus.posting is not None else PLATFORMS
    connected = argus.posting.platforms() if argus.posting is not None else []
    platforms = []
    for platform in PLATFORMS:
        if platform not in connected:
            continue
        post = posts.get(platform)
        m = metrics.get((clip_id, platform))
        platforms.append({
            "platform": platform, "name": PLATFORM_NAMES[platform],
            "allowed": platform in allowed,
            "status": post["status"] if post else ("queued" if (clip_id, platform) in queued else ""),
            "queued": (clip_id, platform) in queued,
            "url": post["url"] if post and post["url"] else "",
            "error": post["error"] if post and post["status"] == "failed" and post["error"] else "",
            "can_post": platform in waiting,
            "views": m["views"] if m else None, "likes": m["likes"] if m else None,
            "shares": m["shares"] if m else None,
        })
    text = ""
    if review is not None and channel is not None:
        own = row["caption_override"] or ""
        text = post_text(review, channel, campaign, own)[1]
    live = any(p["status"] in ("posted", "held") for p in posts.values())
    page = argus.posting.page_of(clip_id) if argus.posting is not None else ""
    return {
        "page": page, "page_connected": argus.posting.page_connected(page) if argus.posting is not None else True,
        "id": clip_id, "made": row["created_at"], "made_text": day_and_time(row["created_at"]),
        "streamer": row["login"], "campaign": row["campaign"], "state": row["state"], "rating": row["rating"],
        "layout": row["layout"], "live": live,
        "score": review.score if review else None,
        "sure": round(review.confidence, 2) if review else None,
        "length": round(review.end_s - review.start_s) if review else None,
        "title": (review.hook_title if review else "") or row["hook_title"] or "",
        "what": review.what_happened if review else "",
        "flags": [FLAG_WORDS.get(f, f) for f in (review.flags if review else ())],
        "caption": (row["caption_override"] or (review.caption if review else "") or ""),
        "own_caption": bool(row["caption_override"]),
        "post_text": text,
        "platforms": platforms,
        "video": f"/media/{clip_id}.mp4",
        "poster": f"/poster/{clip_id}.jpg?v={_made_at(row)}",  # changes when the clip is remade
    }


def _made_at(row) -> int:
    try:
        return int(Path(row["out_path"]).stat().st_mtime) if row["out_path"] else 0
    except (OSError, IndexError, KeyError, TypeError):
        return 0


def clip_list(argus, tab: str, hours: float) -> list[dict]:
    rows = argus.db.clips_between(time.time() - hours * 3600)
    metrics = argus.db.latest_metrics(r["id"] for r in rows)
    queued = {(q["clip_id"], q["platform"]) for q in argus.db.queued()}
    cards = [clip_card(argus, row, metrics, queued) for row in rows]
    if tab == "skipped":
        return [c for c in cards if c["state"] == "skipped"]
    cards = [c for c in cards if c["state"] == "rendered"]
    if tab == "posted":
        def total(card):
            return sum(p["views"] or 0 for p in card["platforms"])
        return sorted((c for c in cards if c["live"]), key=lambda c: (-total(c), -c["made"]))
    # To post: nothing live yet. The best first, then the newest.
    return sorted((c for c in cards if not c["live"]), key=lambda c: (-(c["score"] or 0), -(c["sure"] or 0), -c["made"]))


def summary(argus) -> dict:
    now = time.time()
    week = views.by_clip(argus.db.post_views(now - 7 * 86400), now=now)
    day_views = sum(c["total"] for c in week if c["posted_at"] > now - 86400)
    limits = []
    if argus.posting is not None:
        queued = argus.db.queued()
        for page, platform, account in argus.posting.slots():
            rows = argus.db.recent_posts(platform, now - 86400, account["id"])
            closed = argus.posting.closed_until(platform, page)
            turn = argus.next_turn(platform, page=page) if hasattr(argus, "next_turn") else now
            limits.append({
                "page": page, "handle": account["handle"],
                "platform": platform, "name": PLATFORM_NAMES[platform],
                "live": sum(1 for r in rows if r["status"] == "posted"),
                "waiting_there": sum(1 for r in rows if r["status"] == "held"),
                "cap": platform_cap(argus, platform, page),
                "queued": sum(1 for q in queued if q["platform"] == platform
                              and argus.posting.page_of(q["clip_id"]) == page),
                "closed_until": day_and_time(closed) if closed > now else "",
                "next_turn": "now" if turn <= now + 30 else day_and_time(turn),
            })
    pools, to_submit = [], []
    everything = views.by_clip(argus.db.post_views(0), now=now)
    for campaign in getattr(argus.cfg, "campaigns", ()):
        if campaign.min_views:
            total = sum(c["total"] for c in everything if c["campaign"] == campaign.name)
            pools.append({"name": campaign.name, "views": total, "needs": campaign.min_views})
        targets = list(getattr(campaign, "submit_urls", ()) or ())
        if not targets:
            continue
        links = argus.db.query(
            """
            SELECT p.id, p.url, p.posted_at, a.platform, c.id AS clip_id, COALESCE(c.hook_title, '') AS title
            FROM posts p JOIN accounts a ON a.id = p.account_id JOIN clips c ON c.id = p.clip_id
            JOIN moments m ON m.id = c.moment_id JOIN channels ch ON ch.id = m.channel_id
            JOIN campaigns cp ON cp.id = ch.campaign_id
            WHERE cp.name = ? AND p.status = 'posted' AND p.url IS NOT NULL AND p.mode != 'test' AND p.posted_at > ?
            ORDER BY p.posted_at DESC
            """, (campaign.name, now - SUBMIT_WINDOW_H * 3600))
        for r in links:
            whole = bool(argus.db.get_setting(f"submitted:{r['id']}"))  # marked before there were two pools
            places = [{"n": i, "url": u, "done": whole or bool(argus.db.get_setting(f"submitted:{r['id']}:{i}"))}
                      for i, u in enumerate(targets)]
            if all(p["done"] for p in places):
                continue
            to_submit.append({
                "post_id": r["id"], "url": r["url"], "platform": PLATFORM_NAMES.get(r["platform"], r["platform"]),
                "clip_id": r["clip_id"], "title": r["title"], "when": day_and_time(r["posted_at"]),
                "posted_at": r["posted_at"], "campaign": campaign.name.replace(" (Reach)", ""), "places": places})
    to_submit.sort(key=lambda x: -x["posted_at"])
    best = [{"id": c["clip_id"], "streamer": c["channel"], "title": c["title"], "views": c["total"],
             "score": c["score"]} for c in week[:5]]
    paused = argus._paused() if hasattr(argus, "_paused") else False
    pages = argus.posting.page_names() if argus.posting is not None else []
    page_views = {name: 0 for name in pages}
    if len(pages) > 1:
        for c in week:
            name = argus.posting.page_of(c["clip_id"])
            page_views[name] = page_views.get(name, 0) + c["total"]
    return {"views_day": day_views, "views_week": sum(c["total"] for c in week), "best": best, "limits": limits,
            "pools": pools, "to_submit": to_submit, "paused": paused, "away": bool(getattr(argus, "away", False)),
            "pages": [{"name": p, "connected": argus.posting.page_connected(p), "views_week": page_views.get(p, 0)}
                      for p in pages],
            "now": day_and_time(now)}


def queue_list(argus) -> list[dict]:
    out = []
    for q in argus.db.queued():
        out.append({"clip_id": q["clip_id"], "platform": q["platform"], "name": PLATFORM_NAMES.get(q["platform"], q["platform"]),
                    "streamer": q["login"], "title": q["title"], "score": q["score"],
                    "queued": day_and_time(q["queued_at"])})
    return out


# Actions -------------------------------------------------------------------------------------------
async def act(argus, clip_id: int, action: str, body: dict) -> tuple[int, str]:
    """Do what a button on the page asked. Returns an HTTP status and the line to show."""
    clip = argus.db.clip(clip_id)
    if clip is None:
        return 404, "That clip is no longer on record."
    platform = str(body.get("platform") or "")
    seen = body.get("seen") is True
    if action in ("post", "queue"):
        if platform not in PLATFORMS:
            return 400, "Unknown platform."
        if platform == "tiktok" and not seen:
            return 409, "Watch the clip first: TikTok only takes clips you have seen."
        if argus.posting is None or not argus.posting.connected:
            return 409, "Posting is not connected."
        if platform not in argus.posting.waiting(clip_id):
            return 409, f"Nothing to post: it is already on {PLATFORM_NAMES[platform]}, skipped, or not allowed there."
        if action == "post":
            argus.db.queue_remove(clip_id, platform)
            return 200, await argus._telegram_action("post", clip_id, platform)
        if not argus.db.queue_add(clip_id, platform):
            return 200, f"Already lined up for {PLATFORM_NAMES[platform]}."
        page = argus.posting.page_of(clip_id)
        turn = argus.next_turn(platform, page=page) if hasattr(argus, "next_turn") else time.time()
        ahead = sum(1 for q in argus.db.queued(platform) if q["clip_id"] != clip_id)
        when = "its next free slot" if ahead else ("its next free slot, which is now" if turn <= time.time() + 30
                                                   else f"about {day_and_time(turn)}")
        return 200, f"Lined up for {PLATFORM_NAMES[platform]}. It posts at {when}, the best clip first."
    if action in ("post_all", "queue_all"):
        # Post to every platform at once. TikTok is included only once the clip has been watched in the page.
        if argus.posting is None or not argus.posting.connected:
            return 409, "Posting is not connected."
        ch = argus.channels.get(clip["login"])
        if ch is None:
            return 409, f"{clip['login']} is no longer on the streamer list, so its clips cannot be posted."
        waiting = argus.posting.waiting(clip_id)
        targets = [p for p in waiting if p != "tiktok" or seen]
        left_out = " TikTok was left out: watch the clip first." if "tiktok" in waiting and not seen else ""
        if not targets:
            return 409, "There is nowhere left to post this clip." + left_out
        now = time.time()
        later: list[str] = []
        if action == "post_all":
            # A platform that cannot take it now (closed, or TikTok's 15 a day used) gets it lined up instead.
            page = argus.posting.page_of(clip_id)

            def full(p):
                if argus.posting.closed_until(p, page) > now:
                    return True
                account = argus.posting.account_for(p, page)
                return p == "tiktok" and account is not None and len(
                    argus.db.recent_posts(p, now - 86400, account["id"])) >= TIKTOK_VIDEOS_A_DAY
            later = [p for p in targets if full(p)]
            go = [p for p in targets if p not in later]
            if go:  # each at its account's next turn: never two on one account at once
                answer = argus.post_when_free(clip_id, go)
                for p in later:
                    argus.db.queue_add(clip_id, p)
                if later:
                    answer += (" Lined up for " + " and ".join(PLATFORM_NAMES[p] for p in later)
                               + ": each goes out at that app's next free slot.")
                return 200, answer + left_out
        else:
            later = targets
        for p in later:
            argus.db.queue_add(clip_id, p)
        parts = []
        if action == "post_all" and len(later) < len(targets):
            parts.append("Posting to " + " and ".join(PLATFORM_NAMES[p] for p in targets if p not in later) + ".")
        if later:
            parts.append("Lined up for " + " and ".join(PLATFORM_NAMES[p] for p in later)
                         + ": each goes out at that app's next free slot.")
        return 200, " ".join(parts) + left_out
    if action == "remake":
        try:
            start_s, end_s = float(body.get("start_s")), float(body.get("end_s"))
            from ..pipeline.remake import Blur

            blurs = tuple(Blur(float(b["x"]), float(b["y"]), float(b["w"]), float(b["h"]), float(b["from"]), float(b["to"]))
                          for b in (body.get("blurs") or [])[:6])
        except (TypeError, ValueError, KeyError):
            return 400, "Check the numbers: start, end and each blur need a number."
        if not hasattr(argus, "remake_clip"):
            return 409, "Clips cannot be remade on this setup."
        message = await argus.remake_clip(clip_id, start_s=start_s, end_s=end_s, title=str(body.get("title") or ""),
                                          blurs=blurs)
        return (200 if message.startswith("Done") else 409), message
    if action == "suggest":
        import asyncio

        reviewer = getattr(getattr(argus, "pipeline", None), "reviewer", None)
        if reviewer is None:
            return 409, "The AI is not set up, so requests in words cannot be worked out."
        info = json.loads(await _edit_info(argus, clip_id))
        if not info["can_edit"]:
            return 409, info["why"]
        try:
            plan = await asyncio.to_thread(
                reviewer.suggest_edit, request=str(body.get("request") or ""), start_s=info["start_s"],
                end_s=info["end_s"], length_s=info["length_s"], title=info["title"], transcript=clip["transcript"] or "")
        except Exception as e:  # shown to the owner, so only the plain reason
            return 409, f"That could not be worked out: {str(e)[:160]}"
        return 200, json.dumps(plan)
    if action == "page":
        # Move a clip to another page before it is posted anywhere. Once it is live on one page it stays
        # there: the same clip on two pages looks like spam to the platforms and the campaigns.
        if argus.posting is None:
            return 409, "Posting is not connected."
        name = str(body.get("page") or "")
        if name not in argus.posting.page_names():
            return 400, "Unknown page."
        if any(p["status"] in ("posting", "posted", "held") for p in argus.db.posts_for_clip(clip_id)):
            return 409, "It is already posted on a page, so it stays there."
        argus.db.update_clip(clip_id, page=name)
        note = "" if argus.posting.page_connected(name) else " Its accounts are not connected yet, so it posts on Argus until they are."
        return 200, f"It will post on the {name} page.{note}"
    if action == "unqueue":
        argus.db.queue_remove(clip_id, platform or None)
        return 200, "Taken out of the queue."
    if action == "skip":
        argus.db.queue_remove(clip_id)
        reply = await argus._telegram_action("skip", clip_id, "")
        await argus._refresh_buttons(clip_id)
        return 200, reply
    if action == "unskip":
        if clip["state"] != "skipped":
            return 409, "That clip is not skipped."
        argus.db.update_clip(clip_id, state="rendered")
        await argus._refresh_buttons(clip_id)
        return 200, "Back in To post."
    if action in ("good", "bad"):
        reply = await argus._telegram_action(action, clip_id, "")
        await argus._refresh_buttons(clip_id)
        return 200, reply
    if action == "caption":
        text = " ".join(str(body.get("caption") or "").split())[:MAX_CAPTION]
        argus.db.update_clip(clip_id, caption_override=text or None)
        return 200, "Caption saved." if text else "Back to the reviewer's caption."
    return 400, "Unknown action."


async def _edit_info(argus, clip_id: int) -> str:
    """What the change panel needs: whether the clip can be changed, the recording's length, the current cut and title."""
    import asyncio

    clip = argus.db.clip(clip_id)
    why = argus.edit_blocker(clip_id) if hasattr(argus, "edit_blocker") else "Clips cannot be remade on this setup."
    review = _review(clip) if clip is not None else None
    info = {"can_edit": not why, "why": why, "length_s": 0.0,
            "start_s": review.start_s if review else 0.0, "end_s": review.end_s if review else 0.0,
            "title": review.hook_title if review else ""}
    if not why:
        from ..pipeline.remake import length_of

        try:
            info["length_s"] = round(await asyncio.to_thread(length_of, argus.cfg, Path(clip["out_path"]).parent), 1)
        except Exception as e:
            info.update(can_edit=False, why=str(e)[:200])
    return json.dumps(info)


# The server ----------------------------------------------------------------------------------------
LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Argus</title>
<style>body{margin:0;background:#0b0b0d;color:#f4f4f5;font:16px system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}
form{background:#18181b;padding:28px;border-radius:14px;width:min(320px,90vw)}h1{margin:0 0 16px;font-size:22px}
input,button{width:100%;box-sizing:border-box;padding:12px;border-radius:9px;border:1px solid #3f3f46;font-size:16px}
input{background:#09090b;color:#fff;margin-bottom:12px}button{background:#facc15;border:0;font-weight:700;cursor:pointer}
p{color:#f87171;margin:0 0 12px}</style></head><body><form method="post" action="/login"><h1>Argus</h1>{error}
<input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
<button>Open</button></form></body></html>"""


def build_app(argus, password: str | None) -> web.Application:
    """The web app. With a password every request needs the login cookie; without one, none does
    (the server is then only reachable from this PC)."""
    token = token_for(password) if password else ""

    @web.middleware
    async def guard(request: web.Request, handler):
        if token and request.path not in ("/login",) and not hmac.compare_digest(request.cookies.get(COOKIE, ""), token):
            if request.path.startswith(("/api/", "/media/", "/poster/")):
                return web.json_response({"message": "Log in again."}, status=401)
            raise web.HTTPFound("/login")
        response = await handler(request)
        response.headers.setdefault("Cache-Control", "no-store")  # a poster says it may be kept
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def login_form(request):
        return web.Response(text=LOGIN_PAGE.replace("{error}", ""), content_type="text/html")

    async def login(request):
        form = await request.post()
        given = str(form.get("password") or "")
        if not token or hmac.compare_digest(token_for(given), token):
            response = web.HTTPFound("/")
            if token:
                response.set_cookie(COOKIE, token, max_age=COOKIE_DAYS * 86400, httponly=True, samesite="Strict")
            raise response
        log.warning("dashboard: a wrong password was tried from %s", request.remote)
        await __import__("asyncio").sleep(1.5)  # slows guessing down
        return web.Response(text=LOGIN_PAGE.replace("{error}", "<p>Wrong password.</p>"), content_type="text/html",
                            status=401)

    async def page(request):
        return web.FileResponse(PAGE, headers={"Content-Type": "text/html; charset=utf-8"})

    async def api_clips(request):
        tab = request.query.get("tab", "topost")
        try:
            hours = float(request.query.get("hours", "48"))
        except ValueError:
            hours = 48.0
        hours = min(max(hours, 0.1), 24 * 30.0)  # from the last 10 minutes to 30 days
        return web.json_response({"clips": clip_list(argus, tab, hours)})

    async def api_summary(request):
        return web.json_response(summary(argus))

    async def api_queue(request):
        return web.json_response({"queue": queue_list(argus)})

    async def api_act(request):
        try:
            clip_id = int(request.match_info["clip_id"])
            body = await request.json() if request.can_read_body else {}
        except (ValueError, json.JSONDecodeError):
            return web.json_response({"message": "Bad request."}, status=400)
        status, message = await act(argus, clip_id, request.match_info["action"], body if isinstance(body, dict) else {})
        return web.json_response({"message": message}, status=status)

    async def api_submitted(request):
        try:
            post_id = int(request.match_info["post_id"])
            body = await request.json()
        except (ValueError, json.JSONDecodeError):
            return web.json_response({"message": "Bad request."}, status=400)
        place = body.get("place")
        key = f"submitted:{post_id}" if place is None else f"submitted:{post_id}:{int(place)}"
        argus.db.set_setting(key, "1" if body.get("submitted") else "")
        return web.json_response({"message": "Saved."})

    async def api_away(request):
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"message": "Bad request."}, status=400)
        message = argus.set_away(bool(body.get("away")))
        if getattr(argus, "telegram", None) is not None:
            await argus.telegram.send_text(html.escape(message))  # both places always agree
        return web.json_response({"message": message})

    async def api_edit_info(request):
        try:
            clip_id = int(request.match_info["clip_id"])
        except ValueError:
            raise web.HTTPNotFound()
        return web.Response(text=await _edit_info(argus, clip_id), content_type="application/json")

    posters: dict[int, tuple[int, bytes]] = {}  # clip -> (the clip file's time, its picture), kept in memory
    poster_turns = __import__("asyncio").Semaphore(2)  # a page of 120 cards must not start 120 ffmpegs at once

    async def poster_image(request):
        import asyncio

        try:
            clip_id = int(request.match_info["clip_id"])
        except ValueError:
            raise web.HTTPNotFound()
        clip = argus.db.clip(clip_id)
        if clip is None or not clip["out_path"]:
            raise web.HTTPNotFound()
        path = Path(clip["out_path"]).resolve()
        root = Path(getattr(argus.cfg, "data_root", path.parent)).resolve()
        if root not in path.parents or not path.is_file():  # only ever a clip inside the data folder
            raise web.HTTPNotFound()
        made = _made_at(clip)
        kept = posters.get(clip_id)
        if kept is None or kept[0] != made:
            async with poster_turns:
                kept = posters.get(clip_id)
                if kept is None or kept[0] != made:
                    try:
                        data = await asyncio.to_thread(poster, argus.cfg.tools.ffmpeg, path)
                    except Exception:
                        raise web.HTTPNotFound()
                    if len(posters) > 1000:
                        posters.clear()
                    kept = posters[clip_id] = (made, data)
        return web.Response(body=kept[1], content_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=604800"})  # the address changes on a remake

    async def still_image(request):
        import asyncio

        from ..pipeline.remake import still

        try:
            clip_id = int(request.match_info["clip_id"])
            at = float(request.query.get("t", "0"))
        except ValueError:
            raise web.HTTPNotFound()
        clip = argus.db.clip(clip_id)
        if clip is None or not clip["out_path"]:
            raise web.HTTPNotFound()
        try:
            data = await asyncio.to_thread(still, argus.cfg, Path(clip["out_path"]).parent, at)
        except Exception:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type="image/jpeg")

    async def media(request):
        try:
            clip_id = int(request.match_info["clip_id"])
        except ValueError:
            raise web.HTTPNotFound()
        clip = argus.db.clip(clip_id)
        if clip is None or not clip["out_path"]:
            raise web.HTTPNotFound()
        path = Path(clip["out_path"]).resolve()
        root = Path(getattr(argus.cfg, "data_root", path.parent)).resolve()
        if root not in path.parents or not path.is_file():  # only ever a clip inside the data folder
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "video/mp4"})

    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app.add_routes([
        web.get("/login", login_form), web.post("/login", login),
        web.get("/", page),
        web.get("/api/clips", api_clips), web.get("/api/summary", api_summary), web.get("/api/queue", api_queue),
        web.post("/api/clip/{clip_id}/{action}", api_act),
        web.post("/api/submitted/{post_id}", api_submitted),
        web.post("/api/away", api_away),
        web.get("/media/{clip_id}.mp4", media),
        web.get("/api/clip/{clip_id}/edit", api_edit_info),
        web.get("/still/{clip_id}.jpg", still_image),
        web.get("/poster/{clip_id}.jpg", poster_image),
    ])
    return app


async def serve(argus, *, port: int, open_to_network: bool, password: str | None) -> None:
    """Run the dashboard until cancelled."""
    import asyncio

    host = "0.0.0.0" if open_to_network and password else "127.0.0.1"
    runner = web.AppRunner(build_app(argus, password), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
        where = f"on this PC at http://localhost:{port}"
        if host == "0.0.0.0":
            where += f", and on the home network at port {port} (password needed)"
        elif open_to_network:
            where += " only: set DASHBOARD_PASSWORD in .env to open it to your phone"
        log.info("dashboard: open %s", where)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
