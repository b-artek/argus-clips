"""SQLite storage. Integer keys and JSON-as-text so it ports to Postgres later."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from .config import ChannelCfg
from .events import Moment

MIGRATIONS: tuple[str, ...] = (
    # 1: launch-week schema
    """
    CREATE TABLE campaigns (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        brief TEXT,
        disclosure_text TEXT,
        hashtags TEXT,
        starts_at REAL,
        ends_at REAL
    );
    CREATE TABLE channels (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        login TEXT NOT NULL,
        handle TEXT,
        basis TEXT NOT NULL DEFAULT 'none',
        basis_note TEXT,
        campaign_id INTEGER REFERENCES campaigns(id),
        enabled INTEGER NOT NULL DEFAULT 1,
        status TEXT,
        auto_post INTEGER NOT NULL DEFAULT 0,
        delta_s REAL,
        facecam_rect TEXT,
        detector_params TEXT,
        UNIQUE (platform, login)
    );
    CREATE TABLE moments (
        id INTEGER PRIMARY KEY,
        channel_id INTEGER NOT NULL REFERENCES channels(id),
        onset_ts REAL NOT NULL,
        peak_ts REAL NOT NULL,
        close_ts REAL NOT NULL,
        z_peak REAL,
        unique_chatters INTEGER,
        features TEXT,
        chat_sample TEXT,
        status TEXT NOT NULL DEFAULT 'new',
        created_at REAL NOT NULL
    );
    CREATE INDEX moments_channel_time ON moments (channel_id, onset_ts);
    CREATE TABLE clips (
        id INTEGER PRIMARY KEY,
        moment_id INTEGER NOT NULL REFERENCES moments(id),
        start_ts REAL,
        end_ts REAL,
        raw_path TEXT,
        out_path TEXT,
        layout TEXT,
        transcript TEXT,
        review TEXT,
        confidence REAL,
        hook_title TEXT,
        state TEXT NOT NULL DEFAULT 'cut',
        timings TEXT,
        error TEXT,
        created_at REAL NOT NULL
    );
    CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        platform TEXT NOT NULL,
        handle TEXT NOT NULL,
        provider TEXT,
        provider_ref TEXT,
        daily_cap INTEGER NOT NULL DEFAULT 8,
        enabled INTEGER NOT NULL DEFAULT 1,
        UNIQUE (platform, handle)
    );
    CREATE TABLE posts (
        id INTEGER PRIMARY KEY,
        clip_id INTEGER NOT NULL REFERENCES clips(id),
        account_id INTEGER NOT NULL REFERENCES accounts(id),
        mode TEXT,
        status TEXT,
        provider_post_id TEXT,
        url TEXT,
        posted_at REAL,
        taken_down_at REAL,
        error TEXT,
        UNIQUE (clip_id, account_id)
    );
    """,
    # 2: what the AI review has cost each day, for the daily cap
    """
    CREATE TABLE spend (
        day TEXT PRIMARY KEY,
        usd REAL NOT NULL DEFAULT 0,
        calls INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 3: small remembered settings (the Telegram chat, whether posting is paused) and each clip's feed message
    """
    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    ALTER TABLE clips ADD COLUMN telegram_message_id INTEGER;
    ALTER TABLE clips ADD COLUMN rating TEXT;
    """,
    # 4: how each live post is doing, read at set ages (argus/views.py). One row per reading.
    """
    CREATE TABLE post_metrics (
        id INTEGER PRIMARY KEY,
        post_id INTEGER NOT NULL REFERENCES posts(id),
        read_at REAL NOT NULL,
        age_h REAL NOT NULL,
        mark_h INTEGER NOT NULL,
        views INTEGER NOT NULL DEFAULT 0,
        likes INTEGER NOT NULL DEFAULT 0,
        comments INTEGER NOT NULL DEFAULT 0,
        shares INTEGER NOT NULL DEFAULT 0,
        saves INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX post_metrics_by_post ON post_metrics (post_id, read_at);
    """,
    # 5: the dashboard (argus/web): clips queued to post one at a time, and a caption the owner rewrote
    """
    CREATE TABLE post_queue (
        id INTEGER PRIMARY KEY,
        clip_id INTEGER NOT NULL REFERENCES clips(id),
        platform TEXT NOT NULL,
        queued_at REAL NOT NULL,
        UNIQUE (clip_id, platform)
    );
    ALTER TABLE clips ADD COLUMN caption_override TEXT;
    """,
    # 6: the away switch: a queued post is either the owner's (tap) or one held back while the owner is away (auto)
    """
    ALTER TABLE post_queue ADD COLUMN mode TEXT NOT NULL DEFAULT 'tap';
    """,
    # 7: themed pages: the page a clip goes to, when the owner moved it from its streamer's own
    """
    ALTER TABLE clips ADD COLUMN page TEXT;
    """,
)


class Database:
    """One connection shared across threads behind a lock. Writes are tiny, so this is enough."""

    def __init__(self, path: Path | str):
        self.path = Path(path) if path != ":memory:" else path
        if isinstance(self.path, Path):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA foreign_keys=ON")
        self._con.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            version = self._con.execute("PRAGMA user_version").fetchone()[0]
            for number, script in enumerate(MIGRATIONS, start=1):
                if number > version:
                    self._con.executescript(f"BEGIN;\n{script}\nPRAGMA user_version={number};\nCOMMIT;")

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._con.execute(sql, tuple(params))

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._con.execute(sql, tuple(params)).fetchall()

    # Channels -----------------------------------------------------------------
    def sync_channels(self, channels: Iterable[ChannelCfg]) -> dict[str, int]:
        """Mirror the allowlist from config.toml. Channels removed from the file are disabled, never deleted."""
        ids: dict[str, int] = {}
        with self._lock:
            self._con.execute("BEGIN")
            self._con.execute("UPDATE channels SET enabled = 0")
            for ch in channels:
                campaign_id = None
                if ch.campaign:
                    self._con.execute("INSERT OR IGNORE INTO campaigns (name) VALUES (?)", (ch.campaign,))
                    campaign_id = self._con.execute("SELECT id FROM campaigns WHERE name = ?", (ch.campaign,)).fetchone()[0]
                self._con.execute(
                    """
                    INSERT INTO channels (platform, login, handle, basis, basis_note, campaign_id, enabled, auto_post, delta_s)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (platform, login) DO UPDATE SET
                        handle = excluded.handle, basis = excluded.basis, basis_note = excluded.basis_note,
                        campaign_id = excluded.campaign_id, enabled = excluded.enabled,
                        auto_post = excluded.auto_post, delta_s = excluded.delta_s
                    """,
                    (ch.platform, ch.login, ch.handle, ch.basis, ch.basis_note, campaign_id,
                     int(ch.enabled), int(ch.auto_post), ch.delta_s),
                )
                row = self._con.execute(
                    "SELECT id FROM channels WHERE platform = ? AND login = ?", (ch.platform, ch.login)
                ).fetchone()
                ids[ch.key] = row[0]
            self._con.execute("COMMIT")
        return ids

    def set_channel_status(self, channel_id: int, status: str) -> None:
        self.execute("UPDATE channels SET status = ? WHERE id = ?", (status, channel_id))

    # Moments and clips --------------------------------------------------------
    def add_moment(self, channel_id: int, m: Moment, *, status: str = "new") -> int:
        features = {"score_peak": m.score_peak, "baseline": m.baseline, "duration": m.duration}
        cur = self.execute(
            """
            INSERT INTO moments (channel_id, onset_ts, peak_ts, close_ts, z_peak, unique_chatters,
                                 features, chat_sample, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (channel_id, m.onset_ts, m.peak_ts, m.close_ts, m.z_peak, m.unique_chatters,
             json.dumps(features), json.dumps(list(m.chat_sample), ensure_ascii=False), status, time.time()),
        )
        return int(cur.lastrowid)

    def set_moment_status(self, moment_id: int, status: str) -> None:
        self.execute("UPDATE moments SET status = ? WHERE id = ?", (status, moment_id))

    def add_clip(self, moment_id: int, *, start_ts: float, end_ts: float, raw_path: str,
                 state: str = "cut", timings: dict | None = None) -> int:
        cur = self.execute(
            "INSERT INTO clips (moment_id, start_ts, end_ts, raw_path, state, timings, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (moment_id, start_ts, end_ts, raw_path, state, json.dumps(timings or {}), time.time()),
        )
        return int(cur.lastrowid)

    def update_clip(self, clip_id: int, **fields: Any) -> None:
        """Set columns on a clip. Dicts and lists are stored as JSON."""
        allowed = {"start_ts", "end_ts", "out_path", "layout", "transcript", "review", "confidence",
                   "hook_title", "state", "timings", "error", "telegram_message_id", "rating", "caption_override", "page"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"not clip columns: {sorted(unknown)}")
        if not fields:
            return
        values = [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in fields.values()]
        self.execute(f"UPDATE clips SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", (*values, clip_id))

    def clip(self, clip_id: int) -> sqlite3.Row | None:
        rows = self.query(
            """
            SELECT c.*, ch.login, ch.handle, m.onset_ts FROM clips c
            JOIN moments m ON m.id = c.moment_id JOIN channels ch ON ch.id = m.channel_id WHERE c.id = ?
            """,
            (clip_id,),
        )
        return rows[0] if rows else None

    def unsent_clips(self, since_ts: float) -> list[sqlite3.Row]:
        """Finished clips made since then that never reached the Telegram feed, oldest first."""
        return self.query(
            """
            SELECT c.*, ch.login, ch.handle, m.onset_ts FROM clips c
            JOIN moments m ON m.id = c.moment_id JOIN channels ch ON ch.id = m.channel_id
            WHERE c.state = 'rendered' AND c.telegram_message_id IS NULL AND c.created_at >= ?
            ORDER BY c.created_at
            """,
            (since_ts,),
        )

    def clip_states_since(self, since_ts: float) -> dict[str, int]:
        rows = self.query("SELECT state, COUNT(*) AS n FROM clips WHERE created_at >= ? GROUP BY state", (since_ts,))
        return {r["state"]: r["n"] for r in rows}

    # Accounts and posts -----------------------------------------------------------
    def sync_accounts(self, provider: str, accounts: Iterable[Any]) -> None:
        """Mirror the posting service's connected accounts (each has platform, handle and ref).
        Ones that are no longer connected are disabled, never deleted, so their posts keep their history."""
        with self._lock:
            self._con.execute("BEGIN")
            self._con.execute("UPDATE accounts SET enabled = 0 WHERE provider = ?", (provider,))
            for account in accounts:
                self._con.execute(
                    """
                    INSERT INTO accounts (platform, handle, provider, provider_ref, enabled) VALUES (?, ?, ?, ?, 1)
                    ON CONFLICT (platform, handle) DO UPDATE SET
                        provider = excluded.provider, provider_ref = excluded.provider_ref, enabled = 1
                    """,
                    (account.platform, account.handle, provider, account.ref),
                )
            self._con.execute("COMMIT")

    def accounts(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM accounts WHERE enabled = 1 ORDER BY id")

    def start_post(self, clip_id: int, account_id: int, mode: str) -> int | None:
        """Claim the one post a clip may have on an account. None if it is already posted, held or on its way:
        that is what stops a double tap, or a retry racing the first attempt, from posting twice.
        A post that failed may be claimed again."""
        with self._lock:
            row = self._con.execute(
                "SELECT id, status FROM posts WHERE clip_id = ? AND account_id = ?", (clip_id, account_id)
            ).fetchone()
            if row is None:
                cur = self._con.execute(
                    "INSERT INTO posts (clip_id, account_id, mode, status, posted_at) VALUES (?, ?, ?, 'posting', ?)",
                    (clip_id, account_id, mode, time.time()),
                )
                return int(cur.lastrowid)
            if row["status"] != "failed":
                return None
            self._con.execute(
                "UPDATE posts SET mode = ?, status = 'posting', posted_at = ?, error = NULL WHERE id = ?",
                (mode, time.time(), row["id"]),
            )
            return int(row["id"])

    def finish_post(self, post_id: int, *, status: str, url: str = "", provider_post_id: str = "", error: str = "",
                    posted_at: float | None = None) -> None:
        """`posted_at` moves the post's time, for one that went live long after it was asked for."""
        self.execute(
            "UPDATE posts SET status = ?, url = COALESCE(NULLIF(?, ''), url), "
            "provider_post_id = COALESCE(NULLIF(?, ''), provider_post_id), error = NULLIF(?, ''), "
            "posted_at = COALESCE(?, posted_at) WHERE id = ?",
            (status, url, provider_post_id, error, posted_at, post_id),
        )

    def fail_interrupted_posts(self) -> int:
        """Posts still marked as on their way when Argus starts were cut off by a stop or a crash."""
        cur = self.execute(
            "UPDATE posts SET status = 'failed', error = 'interrupted when Argus stopped' WHERE status = 'posting'"
        )
        return cur.rowcount

    def posts_for_clip(self, clip_id: int) -> list[sqlite3.Row]:
        return self.query(
            """
            SELECT p.*, a.platform, a.handle FROM posts p JOIN accounts a ON a.id = p.account_id
            WHERE p.clip_id = ? ORDER BY p.id
            """,
            (clip_id,),
        )

    def posted_clip_folders(self) -> set[str]:
        """The folders of clips that have been posted, or are on their way. Their raw footage is kept longer."""
        rows = self.query(
            """
            SELECT DISTINCT COALESCE(c.out_path, c.raw_path) AS path FROM posts p JOIN clips c ON c.id = p.clip_id
            WHERE p.status IN ('posting', 'posted', 'held')
            """
        )
        return {str(Path(r["path"]).parent) for r in rows if r["path"]}

    # The clear-out (clips not being posted, below the bar) ---------------------------------------------------------------------------------
    _ACTIVE_POST = "EXISTS (SELECT 1 FROM posts p WHERE p.clip_id = c.id AND p.status IN ('posting', 'posted', 'held'))"
    _SCORE = "COALESCE(CAST(json_extract(c.review, '$.score') AS INTEGER), 0)"

    def folders_to_keep(self, bar: int) -> set[str]:
        """The folders of clips that are posted (or on their way) or scored at least `bar`."""
        rows = self.query(
            f"SELECT COALESCE(c.out_path, c.raw_path) AS path FROM clips c WHERE {self._ACTIVE_POST} OR {self._SCORE} >= ?",
            (bar,),
        )
        return {str(Path(r["path"]).parent) for r in rows if r["path"]}

    def clear_below(self, bar: int) -> tuple[int, int]:
        """Mark unposted clips under `bar` as cleared, so the dashboard and the feed leave them out, and take
        them out of the posting queue. The rows themselves stay: scores and reviews are what tuning uses.
        Returns (clips marked, queue entries removed)."""
        with self._lock:
            unqueued = self._con.execute(
                f"DELETE FROM post_queue WHERE clip_id IN (SELECT c.id FROM clips c WHERE {self._SCORE} < ? "
                f"AND NOT {self._ACTIVE_POST})", (bar,)).rowcount
            marked = self._con.execute(
                f"UPDATE clips SET state = 'cleared' WHERE id IN (SELECT c.id FROM clips c WHERE "
                f"c.state IN ('rendered', 'skipped') AND {self._SCORE} < ? AND NOT {self._ACTIVE_POST})", (bar,)).rowcount
            self._con.commit()
        return marked, unqueued

    def held_posts(self) -> list[sqlite3.Row]:
        """Posts the service has taken but that are not live yet, or are live with no link yet."""
        return self.query(
            """
            SELECT p.*, a.platform, a.handle FROM posts p JOIN accounts a ON a.id = p.account_id
            WHERE p.provider_post_id IS NOT NULL
              AND (p.status = 'held' OR (p.status = 'posted' AND p.url IS NULL AND p.posted_at > ?))
            ORDER BY p.id
            """,
            (time.time() - 6 * 3600,),
        )

    def posts_between(self, start_ts: float, end_ts: float) -> list[dict]:
        """Live posts made in a period, with what the morning digest needs. Test uploads are left out."""
        rows = self.query(
            """
            SELECT p.url, a.platform, ch.login AS channel, COALESCE(cp.name, '') AS campaign,
                   COALESCE(c.hook_title, '') AS title
            FROM posts p JOIN accounts a ON a.id = p.account_id
            JOIN clips c ON c.id = p.clip_id JOIN moments m ON m.id = c.moment_id
            JOIN channels ch ON ch.id = m.channel_id LEFT JOIN campaigns cp ON cp.id = ch.campaign_id
            WHERE p.status = 'posted' AND p.url IS NOT NULL AND p.mode != 'test' AND p.posted_at >= ? AND p.posted_at < ?
            ORDER BY p.posted_at
            """,
            (start_ts, end_ts),
        )
        return [dict(r) for r in rows]

    # How posts are doing ---------------------------------------------------------
    def posts_to_measure(self, since_ts: float) -> list[sqlite3.Row]:
        """Live posts made since then, each with the highest age mark it has a reading for (None if none)."""
        return self.query(
            """
            SELECT p.id, p.clip_id, p.provider_post_id, p.posted_at, a.platform,
                   (SELECT MAX(x.mark_h) FROM post_metrics x WHERE x.post_id = p.id) AS last_mark
            FROM posts p JOIN accounts a ON a.id = p.account_id
            WHERE p.status = 'posted' AND p.provider_post_id IS NOT NULL AND p.mode != 'test' AND p.posted_at > ?
            ORDER BY p.posted_at
            """,
            (since_ts,),
        )

    def add_post_metrics(self, post_id: int, *, mark_h: int, age_h: float, views: int, likes: int, comments: int,
                         shares: int, saves: int, read_at: float | None = None) -> None:
        self.execute(
            "INSERT INTO post_metrics (post_id, read_at, age_h, mark_h, views, likes, comments, shares, saves) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (post_id, time.time() if read_at is None else read_at, age_h, mark_h, views, likes, comments, shares, saves),
        )

    def post_views(self, since_ts: float) -> list[dict]:
        """The latest reading for each live post made since then, with what a report needs to know about its clip."""
        rows = self.query(
            """
            SELECT p.id AS post_id, p.clip_id, p.posted_at, p.mode, a.platform, ch.login AS channel,
                   COALESCE(cp.name, '') AS campaign, COALESCE(c.hook_title, '') AS title, c.review, c.layout, c.rating,
                   x.views, x.likes, x.comments, x.shares, x.saves, x.read_at, x.age_h
            FROM posts p JOIN accounts a ON a.id = p.account_id
            JOIN clips c ON c.id = p.clip_id JOIN moments m ON m.id = c.moment_id
            JOIN channels ch ON ch.id = m.channel_id LEFT JOIN campaigns cp ON cp.id = ch.campaign_id
            JOIN post_metrics x ON x.id = (SELECT y.id FROM post_metrics y WHERE y.post_id = p.id ORDER BY y.read_at DESC LIMIT 1)
            WHERE p.status = 'posted' AND p.mode != 'test' AND p.posted_at > ?
            ORDER BY p.posted_at
            """,
            (since_ts,),
        )
        return [dict(r) for r in rows]

    # The posting queue (argus/web) ------------------------------------------------
    def queue_add(self, clip_id: int, platform: str, mode: str = "tap") -> bool:
        """Queue a clip for a platform. False if it is already queued there.

        mode "tap" is the owner's own choice; "auto" is a clip that would have posted by itself but was
        held back while the owner was away. It still posts as an automatic post, so never to TikTok.
        """
        cur = self.execute("INSERT OR IGNORE INTO post_queue (clip_id, platform, queued_at, mode) VALUES (?, ?, ?, ?)",
                           (clip_id, platform, time.time(), mode))
        return cur.rowcount == 1

    def queue_remove(self, clip_id: int, platform: str | None = None) -> int:
        if platform is None:
            return self.execute("DELETE FROM post_queue WHERE clip_id = ?", (clip_id,)).rowcount
        return self.execute("DELETE FROM post_queue WHERE clip_id = ? AND platform = ?", (clip_id, platform)).rowcount

    def queued(self, platform: str | None = None) -> list[sqlite3.Row]:
        """Queued posts, the order they go out in: the best clip first (the review's score), then the freshest
        moment (a late post is one copy among hundreds), then how sure the review was, then
        the one queued first."""
        rows = self.query(
            """
            SELECT q.*, ch.login, COALESCE(c.hook_title, '') AS title,
                   CAST(json_extract(c.review, '$.score') AS INTEGER) AS score,
                   CAST(json_extract(c.review, '$.confidence') AS REAL) AS confidence
            FROM post_queue q JOIN clips c ON c.id = q.clip_id JOIN moments m ON m.id = c.moment_id
            JOIN channels ch ON ch.id = m.channel_id
            WHERE (? IS NULL OR q.platform = ?)
            ORDER BY q.platform, COALESCE(score, 0) DESC, COALESCE(c.end_ts, 0) DESC, COALESCE(confidence, 0) DESC,
                     q.queued_at
            """,
            (platform, platform),
        )
        return rows

    def recent_posts(self, platform: str, since_ts: float, account_id: int | None = None) -> list[sqlite3.Row]:
        """A platform's posts (one account's, if given) that went out, or are on their way or waiting in its
        queue, since then."""
        return self.query(
            "SELECT p.* FROM posts p JOIN accounts a ON a.id = p.account_id WHERE a.platform = ? "
            "AND (? IS NULL OR a.id = ?) "
            "AND p.status IN ('posting', 'posted', 'held') AND p.posted_at > ? ORDER BY p.posted_at",
            (platform, account_id, account_id, since_ts),
        )

    def clips_between(self, since_ts: float) -> list[sqlite3.Row]:
        """Finished and skipped clips made since then, newest first, for the dashboard."""
        return self.query(
            """
            SELECT c.id, c.created_at, c.state, c.review, c.layout, c.rating, c.out_path, c.caption_override,
                   c.hook_title, ch.login, ch.handle, COALESCE(cp.name, '') AS campaign
            FROM clips c JOIN moments m ON m.id = c.moment_id JOIN channels ch ON ch.id = m.channel_id
            LEFT JOIN campaigns cp ON cp.id = ch.campaign_id
            WHERE c.created_at > ? AND c.state IN ('rendered', 'skipped') AND c.out_path IS NOT NULL
            ORDER BY c.created_at DESC
            """,
            (since_ts,),
        )

    def latest_metrics(self, clip_ids: Iterable[int]) -> dict[tuple[int, str], sqlite3.Row]:
        """The newest view reading of each post of these clips, by (clip, platform)."""
        ids = [int(i) for i in clip_ids]
        if not ids:
            return {}
        rows = self.query(
            f"""
            SELECT p.clip_id, a.platform, x.views, x.likes, x.comments, x.shares, x.saves, x.read_at
            FROM posts p JOIN accounts a ON a.id = p.account_id
            JOIN post_metrics x ON x.id = (SELECT y.id FROM post_metrics y WHERE y.post_id = p.id ORDER BY y.read_at DESC LIMIT 1)
            WHERE p.clip_id IN ({",".join("?" * len(ids))})
            """,
            ids,
        )
        return {(r["clip_id"], r["platform"]): r for r in rows}

    # Remembered settings ---------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        rows = self.query("SELECT value FROM settings WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def settings_starting(self, prefix: str) -> dict[str, str]:
        """Every remembered setting whose name starts with `prefix` and that has a value, by name."""
        rows = self.query("SELECT key, value FROM settings WHERE substr(key, 1, ?) = ? AND value != '' ORDER BY key",
                          (len(prefix), prefix))
        return {r["key"]: r["value"] for r in rows if r["value"]}

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # AI spend -------------------------------------------------------------------
    def add_spend(self, day: str, usd: float) -> float:
        """Add to a day's AI spend and return the new total."""
        with self._lock:
            self._con.execute(
                "INSERT INTO spend (day, usd, calls) VALUES (?, ?, 1) "
                "ON CONFLICT (day) DO UPDATE SET usd = usd + excluded.usd, calls = calls + 1",
                (day, usd),
            )
            return float(self._con.execute("SELECT usd FROM spend WHERE day = ?", (day,)).fetchone()[0])

    def spend_on(self, day: str) -> float:
        rows = self.query("SELECT usd FROM spend WHERE day = ?", (day,))
        return float(rows[0]["usd"]) if rows else 0.0

    def total_spend(self) -> float:
        """Everything spent on AI review since the first day on record."""
        return float(self.query("SELECT COALESCE(SUM(usd), 0) AS usd FROM spend")[0]["usd"])

    def audio_seconds_since(self, since_ts: float) -> float:
        """Seconds of footage cut since then. Every cut that reaches the pipeline is sent whole for
        transcription, so this is the audio the transcription service was sent."""
        rows = self.query(
            "SELECT COALESCE(SUM(end_ts - start_ts), 0) AS seconds FROM clips "
            "WHERE created_at > ? AND start_ts IS NOT NULL AND end_ts IS NOT NULL AND state != 'stale'",
            (since_ts,),
        )
        return float(rows[0]["seconds"])

    def moments_since(self, since_ts: float) -> list[sqlite3.Row]:
        return self.query(
            """
            SELECT m.*, c.login FROM moments m JOIN channels c ON c.id = m.channel_id
            WHERE m.onset_ts >= ? ORDER BY m.onset_ts
            """,
            (since_ts,),
        )
