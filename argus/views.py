"""How the posts are doing: when to read each post's numbers, and how to show them.

Before this, Argus never looked at a view count, so the score bar, the clip length and the choice
of streamers were all guesses. Benchmarking against other pages' published method logs every post
at 12, 24 and 72 hours and reviews them weekly; the same is done here. The posting
service already holds the numbers (`Poster.metrics`), so this only has to read them and keep them.

A reading is taken once a post passes each of the ages in MARKS_H. The newest reading for each post
is what `/top` in Telegram and `python -m argus report` show.
"""

from __future__ import annotations

import html
import json
import statistics
import time
from collections import defaultdict

from .post.base import PLATFORM_NAMES, PLATFORMS

MARKS_H = (1, 3, 6, 12, 24, 48, 72)  # ages, in hours, at which a post's numbers are read
WATCH_FOR_H = 96.0  # a post older than this is no longer asked about
TOP_WINDOW_H = 72.0  # `/top` looks at posts made in this many hours


def mark_due(age_h: float, last_mark: int | None) -> int | None:
    """The age mark a reading taken now belongs to, or None if the post has nothing new due.

    A post found late (Argus was off, or it was posted before this existed) gets one reading at the
    highest mark it has passed, not one for each mark it missed.
    """
    passed = [mark for mark in MARKS_H if age_h >= mark]
    if not passed or (last_mark is not None and passed[-1] <= last_mark):
        return None
    return passed[-1]


def by_clip(rows: list[dict], *, now: float | None = None) -> list[dict]:
    """One entry per clip from `Database.post_views`: its views on each platform and in all, most viewed first."""
    now = time.time() if now is None else now
    clips: dict[int, dict] = {}
    for row in rows:
        try:
            review = json.loads(row["review"]) if isinstance(row.get("review"), str) else (row.get("review") or {})
        except ValueError:
            review = {}
        clip = clips.setdefault(row["clip_id"], {
            "clip_id": row["clip_id"], "channel": row["channel"], "campaign": row.get("campaign") or "",
            "title": row.get("title") or "", "score": review.get("score"), "layout": row.get("layout"),
            "rating": row.get("rating"),
            "length_s": round(float(review.get("end_s") or 0) - float(review.get("start_s") or 0)),
            "posted_at": row["posted_at"], "views": {}, "likes": 0, "comments": 0, "shares": 0, "saves": 0,
        })
        clip["posted_at"] = min(clip["posted_at"], row["posted_at"])
        clip["views"][row["platform"]] = int(row.get("views") or 0)
        for name in ("likes", "comments", "shares", "saves"):
            clip[name] += int(row.get(name) or 0)
    for clip in clips.values():
        clip["total"] = sum(clip["views"].values())
        clip["hours"] = (now - clip["posted_at"]) / 3600
    return sorted(clips.values(), key=lambda c: (-c["total"], c["clip_id"]))


def _platform_totals(clips: list[dict]) -> dict[str, list[int]]:
    seen: dict[str, list[int]] = {p: [] for p in PLATFORMS}
    for clip in clips:
        for platform, views in clip["views"].items():
            seen.setdefault(platform, []).append(views)
    return {p: v for p, v in seen.items() if v}


def top_text(rows: list[dict], *, limit: int = 5, now: float | None = None) -> str:
    """The Telegram message for `/top`: where the views are, and the best clips of the last three days."""
    clips = by_clip(rows, now=now)
    if not clips:
        return ("No view counts yet. The first reading is taken about an hour after a clip is posted, "
                "then at 3, 6, 12, 24, 48 and 72 hours.")
    e = html.escape
    totals = _platform_totals(clips)
    lines = [
        f"<b>Views so far: {sum(c['total'] for c in clips):,}</b> on {len(clips)} clip(s) from the last {TOP_WINDOW_H / 24:.0f} days",
        " · ".join(f"{PLATFORM_NAMES.get(p, p)} {sum(v):,}" for p, v in totals.items()),
    ]
    for place, clip in enumerate(clips[:limit], start=1):
        where = ", ".join(f"{PLATFORM_NAMES.get(p, p).split()[0]} {clip['views'][p]:,}" for p in PLATFORMS if p in clip["views"])
        lines.append("")
        lines.append(f"{place}. <b>{e(clip['title'] or '(no title)')}</b> ({e(clip['channel'])})")
        lines.append(f"{clip['total']:,} views: {where} · {clip['likes']:,} likes · {clip['hours']:.0f} h old")
    lines.append("")
    lines.append("Each post is read at 1, 3, 6, 12, 24, 48 and 72 hours, so a new clip shows low at first.")
    return "\n".join(lines)


def _median(values: list[int]) -> str:
    return f"{statistics.median(values):,.0f}" if values else "-"


def _grouped(clips: list[dict], key, title: str) -> list[str]:
    groups: dict[str, list[int]] = defaultdict(list)
    for clip in clips:
        groups[str(key(clip))].append(clip["total"])
    lines = [f"\n{title:<22}{'clips':>6}{'median':>9}{'best':>9}{'total':>10}"]
    for name, totals in sorted(groups.items(), key=lambda kv: -statistics.median(kv[1])):
        lines.append(f"{name[:21]:<22}{len(totals):>6}{_median(totals):>9}{max(totals):>9,}{sum(totals):>10,}")
    return lines


def _length_band(clip: dict) -> str:
    length = clip["length_s"]
    if length <= 0:
        return "unknown length"
    return "under 30 s" if length < 30 else "30 to 44 s" if length < 45 else "45 to 59 s" if length < 60 else "60 s and over"


def report_text(rows: list[dict], *, pools: dict[str, int] | None = None, now: float | None = None) -> str:
    """Plain text for `python -m argus report`: every clip, then medians by streamer, score, length and layout.

    `pools` maps a campaign's name to the total views it needs before it pays out.
    """
    clips = by_clip(rows, now=now)
    if not clips:
        return "No view counts on record yet."
    lines = [f"{'clip':>5} {'streamer':<15}{'score':>5}{'len':>5} {'layout':<6}{'hours':>6}{'TikTok':>8}{'YouTube':>8}"
             f"{'Insta':>7}{'total':>8}{'likes':>6}{'shares':>7}{'saves':>6}  title"]
    for clip in clips:
        cells = "".join(f"{clip['views'].get(p, '-'):>{w}}" for p, w in (("tiktok", 8), ("youtube", 8), ("instagram", 7)))
        lines.append(f"{clip['clip_id']:>5} {clip['channel'][:14]:<15}{str(clip['score'] or '-'):>5}{clip['length_s']:>5} "
                     f"{str(clip['layout'] or '-'):<6}{clip['hours']:>6.0f}{cells}{clip['total']:>8}{clip['likes']:>6}"
                     f"{clip['shares']:>7}{clip['saves']:>6}  {clip['title'][:48]}")
    lines.append(f"\n{'platform':<22}{'posts':>6}{'median':>9}{'best':>9}{'total':>10}")
    for platform, views in _platform_totals(clips).items():
        lines.append(f"{PLATFORM_NAMES.get(platform, platform):<22}{len(views):>6}{_median(views):>9}{max(views):>9,}{sum(views):>10,}")
    lines += _grouped(clips, lambda c: c["channel"], "streamer")
    lines += _grouped(clips, lambda c: f"score {c['score']}" if c["score"] else "no review", "review score")
    lines += _grouped(clips, _length_band, "clip length")
    lines += _grouped(clips, lambda c: c["layout"] or "-", "layout")
    paid: dict[str, int] = defaultdict(int)
    for clip in clips:
        if clip["campaign"]:
            paid[clip["campaign"]] += clip["total"]
    if paid:
        lines.append(f"\n{'campaign':<36}{'views':>10}  needs")
        for name, total in sorted(paid.items(), key=lambda kv: -kv[1]):
            need = (pools or {}).get(name, 0)
            lines.append(f"{name[:35]:<36}{total:>10,}  " + (f"{need:,} ({total / need:.1%} of the way)" if need else "-"))
    lines.append("\nA handful of clips proves nothing: a median over fewer than about ten is a hint, not a result.")
    return "\n".join(lines)
