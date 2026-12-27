"""Warming accounts up, and spotting one that a platform has stopped showing.

Reviews of posting results found the accounts, not the clips, were the problem: each did well on its
first day and then stopped being shown (YouTube Shorts at 0 views for six days while public and
unrestricted, TikTok from a typical 659 down to 16 to 46, Instagram flat at the ~130 every reel gets).
Brand-new accounts had posted 10 to 31 re-uploads a day. So:

- An account is *warming* while it is young (its first post less than `[posting] warmup_days` ago) or
  while a warm-up set for it has not run out. A warming account posts at most its warm-up number a day,
  spread evenly over the day (24 h divided by that number between posts), and the best clip waiting
  takes each turn.
- An account whose last few posts all stayed under `suppressed_views` a day after going out is
  *suppressed*: it is rested (nothing posts to it for `rest_hours`), then warmed up again at 1 a day.
  If its posts since then still stay under that number when the warm-up ends, Argus stops posting to it
  by itself and says so. Nothing is deleted; keeping or dropping the account is the owner's call.

Kept in the database's settings, so a restart does not forget it:
  warmup:<account id>  {"until": time, "cap": n}   a warm-up set by hand or by a rest
  health:<account id>  {"stage": "resting" | "retired", "since": time}
  closed:<platform>:<account id>   the end of a rest (the same key a platform's own "wait" uses)
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass

from .config import PostingCfg
from .db import Database

DAY = 86400.0
REWARM_CAP = 1  # posts a day after a rest


def _read(db: Database, key: str) -> dict:
    try:
        value = json.loads(db.get_setting(key) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def set_warmup(db: Database, account_id: int, *, cap: int, until: float) -> None:
    db.set_setting(f"warmup:{account_id}", json.dumps({"until": round(until), "cap": int(cap)}))


def first_post(db: Database, account_id: int) -> float | None:
    rows = db.query("SELECT MIN(posted_at) AS t FROM posts WHERE account_id = ? AND status IN ('posted', 'held') "
                    "AND mode != 'test'", (account_id,))
    return rows[0]["t"] if rows and rows[0]["t"] is not None else None


def warmup_cap(db: Database, account_id: int, cfg: PostingCfg, now: float | None = None) -> int:
    """Posts a day the account is held to while warming up; 0 when it is not warming up."""
    now = time.time() if now is None else now
    caps = []
    set_by_hand = _read(db, f"warmup:{account_id}")
    if set_by_hand.get("until", 0) > now and int(set_by_hand.get("cap", 0)) > 0:
        caps.append(int(set_by_hand["cap"]))
    if cfg.warmup_cap > 0:
        first = first_post(db, account_id)
        if first is None or first > now - cfg.warmup_days * DAY:
            caps.append(cfg.warmup_cap)
    return min(caps) if caps else 0


def warmup_until(db: Database, account_id: int, cfg: PostingCfg) -> float:
    """When the account's warm-up ends (0 if it is not warming up). For the status message."""
    ends = [float(_read(db, f"warmup:{account_id}").get("until", 0))]
    if cfg.warmup_cap > 0:
        first = first_post(db, account_id)
        ends.append((first if first is not None else time.time()) + cfg.warmup_days * DAY)
    return max(ends)


def retired(db: Database, account_id: int) -> bool:
    """True when Argus has stopped posting to this account by itself (taps still go)."""
    return _read(db, f"health:{account_id}").get("stage") == "retired"


def resting(db: Database, account_id: int) -> bool:
    return _read(db, f"health:{account_id}").get("stage") == "resting"


def gap_s(cfg: PostingCfg, warm_cap: int) -> float:
    """The shortest time between two posts on an account: the usual gap, or a day shared evenly while warming."""
    base = cfg.min_gap_minutes * 60
    return max(base, DAY / warm_cap) if warm_cap > 0 else base


def readings(db: Database, account_id: int, *, since: float, before: float) -> list[int]:
    """The latest view count of each live post on the account made between `since` and `before`, newest first.
    Only posts with a reading taken when they were at least a day old count."""
    rows = db.query(
        """
        SELECT p.id, (SELECT x.views FROM post_metrics x WHERE x.post_id = p.id AND x.age_h >= 23
                      ORDER BY x.read_at DESC LIMIT 1) AS views
        FROM posts p WHERE p.account_id = ? AND p.status = 'posted' AND p.mode != 'test'
        AND p.posted_at > ? AND p.posted_at <= ? ORDER BY p.posted_at DESC
        """,
        (account_id, since, before),
    )
    return [int(r["views"]) for r in rows if r["views"] is not None]


@dataclass(frozen=True)
class Change:
    account: sqlite3.Row
    what: str  # "rested", "retired" or "recovered"
    views: tuple[int, ...]
    until: float = 0.0  # rested: the end of the rest; warmed again until then too


def check(db: Database, account: sqlite3.Row, cfg: PostingCfg, now: float | None = None) -> Change | None:
    """Look at one account's recent views and move it along: healthy, resting, warming again, or retired."""
    now = time.time() if now is None else now
    if cfg.suppressed_posts <= 0:
        return None
    key = f"health:{account['id']}"
    state = _read(db, key)
    stage = state.get("stage")
    if stage == "retired":
        return None
    if stage == "resting":
        since = float(state.get("since", now))
        back = since + cfg.rest_hours * 3600
        if now < back + cfg.warmup_days * DAY:
            return None  # still resting, or warming up again: judged when the warm-up ends
        seen = readings(db, account["id"], since=back, before=now - DAY)
        if seen and max(seen) >= cfg.suppressed_views:
            db.set_setting(key, "")
            return Change(account, "recovered", tuple(seen))
        db.set_setting(key, json.dumps({"stage": "retired", "since": round(now)}))
        return Change(account, "retired", tuple(seen))
    seen = readings(db, account["id"], since=0, before=now - DAY)[: cfg.suppressed_posts]
    if len(seen) < cfg.suppressed_posts or max(seen) >= cfg.suppressed_views:
        return None
    back = now + cfg.rest_hours * 3600
    db.set_setting(key, json.dumps({"stage": "resting", "since": round(now)}))
    current = float(db.get_setting(f"closed:{account['platform']}:{account['id']}") or 0)
    db.set_setting(f"closed:{account['platform']}:{account['id']}", f"{max(current, back):.0f}")
    set_warmup(db, account["id"], cap=REWARM_CAP, until=back + cfg.warmup_days * DAY)
    return Change(account, "rested", tuple(seen), until=back)
