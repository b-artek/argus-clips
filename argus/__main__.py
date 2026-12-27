"""Command line: python -m argus <command>.

  run       start watching every channel in config.toml
  status    what a running Argus is doing right now
  stop      stop a running Argus cleanly, wherever it was started from
  check     confirm the settings, tools and keys are in place
  cut       save the last N seconds of a channel's buffer (manual test)
  inject    make a running Argus clip the last 40 seconds of a channel
  replay    run logged chat back through the detector
  cleanup   what the clean-up of old footage would delete
  accounts  list the accounts the posting service can post to
  post-test upload a private ten-second test card to one platform
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib
import json
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .buffer import Hole, NoFootage, SegmentIndex
from .chatlog import read_chat_log
from .config import ConfigError, load_config, load_env, secret
from .logs import setup_logging

SECRETS = ("ANTHROPIC_API_KEY", "ANTHROPIC_WORKSPACE_ID", "GROQ_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
           "ZERNIO_API_KEY")


def _clock(ts: float | None) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "-"


def cmd_run(args: argparse.Namespace) -> int:
    from .app import Argus, StopRequested

    cfg = load_config(args.config)
    setup_logging(cfg.logs_root, verbose=args.verbose)
    app = Argus(cfg, record=not args.chat_only)
    # Ending on purpose returns 0, which tells tools\run-argus.ps1 not to start it again.
    # Anything else that ends the run is a crash, and the non-zero code makes that script restart it.
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        logging.getLogger("argus").info("stopped by the keyboard")
    except StopRequested:
        logging.getLogger("argus").info("stopped on request")
    return 0


def _running(cfg) -> bool:
    if not cfg.status_path.exists():
        return False
    try:
        status = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(status.get("running")) and time.time() - status.get("updated", 0) < 60


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, resolve_tools=False)
    if not _running(cfg):
        print("Argus is not running.")
        return 0
    cfg.stop_path.write_text("", encoding="ascii")
    print("Asked Argus to stop. Waiting for it to finish what it is doing...")
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(1)
        if not _running(cfg) and not cfg.stop_path.exists():
            print("Argus has stopped. It stays stopped until it is started again.")
            return 0
    print("Argus has not confirmed within a minute. Check `status`; closing its window stops it for certain.")
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, resolve_tools=False)
    if not cfg.status_path.exists():
        print("Argus has not run yet (no status file).")
        return 1
    status = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    age = time.time() - status["updated"]
    if not status.get("running") or age > 60:
        print(f"Argus is NOT running. Last seen {_clock(status['updated'])} ({age / 60:.0f} minutes ago).")
    else:
        print(f"Argus is running. Up {(time.time() - status['started']) / 3600:.1f} hours.")
    chat = status["chat"]
    print(f"Chat: {'connected' if chat['connected'] else 'DISCONNECTED'}, {len(chat['joined'])} channel(s) joined, "
          f"{chat['reconnects']} reconnect(s)")
    if "telegram" in status:  # absent in a status file written by an older version
        telegram = status["telegram"]
        if telegram is None:
            print("Telegram: off (no TELEGRAM_BOT_TOKEN in .env, or the token was refused at start-up)")
        elif telegram.get("token_rejected"):
            print("Telegram: DOWN. The bot token was rejected. Paste the new one into .env and restart Argus.")
        elif not telegram["chat_connected"]:
            print("Telegram: the bot is listening, but nobody has messaged it yet. Open the bot and press Start.")
        else:
            print(f"Telegram: {'connected to your chat' if telegram['running'] else 'NOT RUNNING'}")
    if "posting" in status:
        posting = status["posting"]
        if posting is None:
            print("Posting: off (no ZERNIO_API_KEY in .env). Clips wait to be posted by hand.")
        elif not posting["connected"]:
            print("Posting: NOT CONNECTED (Zernio has no accounts, or could not be reached)")
        else:
            state = ("paused until /resume" if posting["paused"] else
                     "LINED-UP ONLY: what you lined up posts, nothing new by itself (/auto to undo)"
                     if posting.get("lined_up_only") else "ON, passing clips post by themselves")
            print(f"Posting: {state}. Accounts: {posting['accounts']}")
    if not status.get("recording", True):
        print("Chat-only mode: no video is being recorded.")
    if status.get("ai_cap_usd"):
        print(f"AI review spend today: ${status.get('ai_spend_usd_today') or 0:.2f} of ${status['ai_cap_usd']:.2f}")
    print(f"{'channel':<18}{'state':<12}{'buffer':>8}{'chat/min':>10}{'z':>7}{'moments':>9}{'clips':>7}{'rejected':>10}{'dropped':>9}")
    for login, ch in status["channels"].items():
        detector = ch.get("detector") or {}
        rejected = ch.get("rejected", 0) + ch.get("screened_out", 0)
        dropped = ch.get("dropped", 0) + ch.get("failed", 0)
        print(f"{login:<18}{ch['state']:<12}{ch['buffer_seconds']:>7.0f}s{ch.get('chat_per_min') or 0:>10}"
              f"{detector.get('z', 0):>7.1f}{ch['moments']:>9}{ch.get('rendered', 0):>7}{rejected:>10}{dropped:>9}")
    held_back = sum(ch.get("held_back", 0) for ch in status["channels"].values())
    capped = sum(ch.get("skipped_by_hourly_cap", 0) for ch in status["channels"].values())
    if held_back:
        print(f"{held_back} moment(s) were not clipped because there was no AI review to be had (budget spent, or no key).")
    if capped:
        print(f"{capped} moment(s) were held back by the hourly limit.")
    for alert in status.get("alerts", []):
        print(f"ALERT: {alert}")
    return 0


# Everything a running Argus loads sooner or later. Several are only imported when first used, so a
# start that looks fine can still fail at the first clip. streamlink runs as its own program but from
# this same Python, and `streamlink --version` does not load the part that opens a Twitch stream:
# Windows Smart App Control has been seen blocking a file that part needs; --version still passed,
# and every channel was dropped. Loading its Twitch plugin here is the real test.
PROGRAM_PARTS = ("argus.app", "numpy", "cv2", "anthropic", "groq", "telegram", "httpx", "streamlink.plugins.twitch")
BLOCKED_BY_WINDOWS = ("Application Control", "0x11c7", "4551")  # how the block reads, depending on who reports it


def _what_will_not_load(cfg) -> list[str]:
    """Reasons a fresh copy of Argus could not run on this machine right now, in plain words.

    Windows Smart App Control can start blocking one of Python's binary files from one day to the
    next, including a numpy file that loaded the day before. A copy that is already
    running is not affected, a new one is, so this is checked before the running copy is stopped.
    A mistake in the code is caught the same way.
    """
    problems = []
    for name in PROGRAM_PARTS:
        try:
            importlib.import_module(name)
        except Exception as e:  # whatever stops it loading is the answer
            full = " ".join(f"{type(e).__name__}: {e}".split())
            reason = full[:220]
            if any(mark in full for mark in BLOCKED_BY_WINDOWS):
                reason += " (Windows Smart App Control is blocking a file Argus needs)"
            problems.append(f"{name} does not load: {reason}")
    for label, command in (("ffmpeg", [cfg.tools.ffmpeg, "-version"]), ("streamlink", [*cfg.tools.streamlink, "--version"])):
        try:
            done = subprocess.run(command, capture_output=True, timeout=30,
                                  creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
            if done.returncode != 0:
                tail = done.stderr.decode("utf-8", errors="replace").strip().splitlines()[-1:]
                problems.append(f"{label} does not start: {' '.join(tail)[:200] or 'exit code ' + str(done.returncode)}")
        except (OSError, subprocess.TimeoutExpired) as e:
            problems.append(f"{label} does not start: {type(e).__name__}: {e}"[:240])
    return problems


def cmd_check(args: argparse.Namespace) -> int:
    ok = True
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"PROBLEM  {e}")
        return 1
    recorded = [c for c in cfg.enabled_channels() if c.record]
    print(f"ok       config: {len(recorded)} channel(s) to record, "
          f"{len(cfg.enabled_channels()) - len(recorded)} chat only, {len(cfg.channels)} listed")
    print(f"ok       ffmpeg: {cfg.tools.ffmpeg}")
    print(f"ok       ffprobe: {cfg.tools.ffprobe}")
    print(f"ok       streamlink: {' '.join(cfg.tools.streamlink)}")
    for problem in _what_will_not_load(cfg):
        ok = False
        print(f"PROBLEM  {problem}")
    if ok:
        print("ok       every part of the program loads, and ffmpeg and streamlink start")
    try:
        cfg.data_root.mkdir(parents=True, exist_ok=True)
        probe = cfg.data_root / ".write-test"
        probe.write_text("ok", encoding="ascii")
        probe.unlink()
        free_gb = shutil.disk_usage(cfg.data_root).free / 1e9
        need_gb = len(recorded) * cfg.recorder.buffer_minutes * 60 * 1.1 / 1000 + 5
        flag = "ok      " if free_gb > need_gb else "PROBLEM "
        ok = ok and free_gb > need_gb
        print(f"{flag} data folder: {cfg.data_root}, {free_gb:.0f} GB free (needs about {need_gb:.0f} GB)")
    except OSError as e:
        ok = False
        print(f"PROBLEM  data folder {cfg.data_root} is not writable: {e}")
    for name in SECRETS:
        value = secret(name)
        # Only whether it is set and how long it is. Never the value.
        print(f"{'ok      ' if value else 'missing '} {name}" + (f" ({len(value)} characters)" if value else ""))
    for ch in cfg.channels:
        note = "" if ch.enabled else " (disabled)"
        if not ch.record:
            print(f"         channel {ch.login}: chat only, not recorded{note}")
            continue
        risky = "  <- auto-posting with no stated permission" if ch.auto_post and ch.basis == "none" else ""
        posting = "posting blocked (never_post)" if ch.never_post else f"auto-post {'on' if ch.auto_post else 'off'}"
        print(f"         channel {ch.login}: basis {ch.basis}, {posting}{note}{risky}")
    return 0 if ok else 1


def cmd_cut(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, resolve_tools=False)
    login = args.channel.lower().lstrip("@")
    index = SegmentIndex(cfg.buffer_root / "twitch" / login, segment_seconds=cfg.recorder.segment_seconds)
    end = index.covered_until()
    if end is None:
        print(f"No footage in the buffer for {login}. Is Argus running and the channel live?")
        return 1
    out = Path(args.out) if args.out else cfg.clips_root / "manual" / f"{login}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(end))}.ts"
    try:
        result = index.cut(end - args.last, end, out)
    except (NoFootage, Hole) as e:
        print(f"Could not cut: {e}")
        return 1
    print(f"Saved {result.duration:.0f}s ({result.size / 1e6:.1f} MB, {result.segments} segments, "
          f"{_clock(result.start)} to {_clock(result.end)}) to {result.path}")
    return 0


def cmd_inject(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, resolve_tools=False)
    login = args.channel.lower().lstrip("@")
    recorded = {c.login for c in cfg.enabled_channels() if c.record}
    if login not in recorded:
        print(f"{login} is not a recorded channel in config.toml. Recorded: {', '.join(sorted(recorded)) or 'none'}")
        return 1
    if not cfg.status_path.exists() or time.time() - json.loads(cfg.status_path.read_text(encoding="utf-8"))["updated"] > 60:
        print("Argus is not running, so nothing would pick this up. Start it first.")
        return 1
    cfg.inject_root.mkdir(parents=True, exist_ok=True)
    (cfg.inject_root / login).write_text("", encoding="ascii")
    print(f"Asked Argus to clip the last 40 seconds of {login}. Watch `status`, or the clips folder, for the result.")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    from .detect.spike import replay

    cfg = load_config(args.config, resolve_tools=False)
    login = args.channel.lower().lstrip("@")
    day = args.date or time.strftime("%Y%m%d")
    path = cfg.chat_root / login / f"{day}.jsonl"
    if not path.exists():
        print(f"No chat log at {path}")
        return 1
    detector_cfg = cfg.detector
    for override in args.set or []:
        key, _, value = override.partition("=")
        fields = {f.name: f.type for f in dataclasses.fields(detector_cfg)}
        if key not in fields:
            print(f"Unknown detector setting {key}. Choose from: {', '.join(fields)}")
            return 1
        current = getattr(detector_cfg, key)
        detector_cfg = dataclasses.replace(detector_cfg, **{key: type(current)(float(value))})
    events = read_chat_log(path, login)
    if not events:
        print("The chat log is empty.")
        return 1
    moments = replay(events, detector_cfg, channel=login)
    hours = (events[-1].ts - events[0].ts) / 3600
    print(f"{login} {day}: {len(events)} messages over {hours:.1f} hours "
          f"({len(events) / max(hours * 60, 1):.0f} a minute) -> {len(moments)} moment(s), "
          f"{len(moments) / max(hours, 0.01):.1f} an hour")
    print(f"{'onset':<10}{'peak':<10}{'length':>7}{'z':>7}{'score':>7}{'normal':>8}{'chatters':>9}  sample")
    for m in moments:
        sample = " | ".join(m.chat_sample[len(m.chat_sample) // 2:][:4])[:70]
        print(f"{_clock(m.onset_ts):<10}{_clock(m.peak_ts):<10}{m.duration:>6.0f}s{m.z_peak:>7.1f}{m.score_peak:>7.0f}"
              f"{m.baseline:>8.1f}{m.unique_chatters:>9}  {sample}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """How the posts are doing: every clip's views, then medians by streamer, score, length and layout."""
    from . import views
    from .db import Database

    cfg = load_config(args.config, resolve_tools=False)
    db = Database(cfg.db_path)
    try:
        rows = db.post_views(time.time() - args.days * 86400)
    finally:
        db.close()
    print(views.report_text(rows, pools={c.name: c.min_views for c in cfg.campaigns if c.min_views}))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    """Say what the clean-up of old footage would delete. With --delete, do it now instead of waiting for Argus."""
    from . import cleanup
    from .db import Database

    cfg = load_config(args.config, resolve_tools=False)
    keep = cfg.keep
    db = Database(cfg.db_path)
    try:
        posted = db.posted_clip_folders()
    finally:
        db.close()
    now = time.time()
    rule = dict(now=now, raw_days=keep.raw_days, clip_days=keep.clip_days, posted=posted)
    folders = [folder for folder, _ in cleanup.clip_folders(cfg.clips_root)]
    total = sum(cleanup.size_of(folder) for folder in folders)

    def days(n: float) -> str:
        return f"after {n:g} day{'' if n == 1 else 's'}" if n else "never"

    print(f"Rule ([keep] in config.toml): raw footage goes {days(keep.raw_days)} unless its clip was posted; "
          f"everything in a clip's folder goes {days(keep.clip_days)}.")
    posted_keys = {cleanup.path_key(p) for p in posted}
    print(f"On disk now: {len(folders)} clip folder(s), {total / 1e9:.1f} GB. "
          f"{sum(1 for f in folders if cleanup.path_key(f) in posted_keys)} of them hold a posted clip.")
    removals = cleanup.plan(cfg.clips_root, **rule)
    if not removals:
        print("Nothing is due to be deleted yet.")
    else:
        labels = {"old": f"whole folders older than {keep.clip_days:g} days",
                  "no_clip": f"whole folders older than {keep.raw_days:g} days with no clip made",
                  "raw": f"raw footage older than {keep.raw_days:g} days whose clip has not been posted"}
        print(f"Due now: {len(removals)} item(s), {sum(r.size for r in removals) / 1e9:.1f} GB.")
        for why, label in labels.items():
            group = [r for r in removals if r.why == why]
            if group:
                print(f"  {len(group):4d}  {label} ({sum(r.size for r in group) / 1e9:.1f} GB)")
    due = cleanup.next_due(cfg.clips_root, **rule)
    if due is not None:
        print(f"The next footage falls due on {time.strftime('%a %d %b at %H:%M', time.localtime(due))}.")
    if not args.delete:
        if removals:
            print("Nothing was deleted. A running Argus does this by itself every hour; add --delete to do it now.")
        return 0
    done, freed = cleanup.carry_out(removals, cfg.clips_root)
    print(f"Deleted {done} item(s), {freed / 1e9:.1f} GB freed.")
    return 0 if done == len(removals) else 1


def cmd_clearout(args: argparse.Namespace) -> int:
    """Clear every clip that is not being posted and scores below --below (default 8), from the
    dashboard and from the disk. Posted clips and clips at the bar or above are kept, and so are the
    database rows of the cleared ones (marked "cleared"). Without --delete it only reports."""
    from . import cleanup
    from .db import Database

    cfg = load_config(args.config, resolve_tools=False)
    db = Database(cfg.db_path)
    try:
        keep = db.folders_to_keep(args.below)
        removals = cleanup.below_bar(cfg.clips_root, keep=keep, now=time.time())
        print(f"Clips below {args.below} that were never posted: {len(removals)} folder(s), "
              f"{sum(r.size for r in removals) / 1e9:.1f} GB. Kept: {len(keep)} folder(s) of posted clips "
              f"or clips scoring {args.below} or more.")
        if not args.delete:
            print("Nothing was deleted. Add --delete to delete them and take them off the dashboard.")
            return 0
        marked, unqueued = db.clear_below(args.below)
        done, freed = cleanup.carry_out(removals, cfg.clips_root)
        print(f"Deleted {done} folder(s), {freed / 1e9:.1f} GB freed. {marked} clip(s) taken off the dashboard, "
              f"{unqueued} taken out of the posting queue.")
        return 0 if done == len(removals) else 1
    finally:
        db.close()


def cmd_accounts(args: argparse.Namespace) -> int:
    from .post.base import PLATFORM_NAMES, PLATFORMS, PostError
    from .post.zernio import ZernioPoster

    key = secret("ZERNIO_API_KEY")
    if not key:
        print("missing  ZERNIO_API_KEY is not set in .env, so posting is off.")
        return 1
    try:
        accounts = ZernioPoster(key).accounts()
    except PostError as e:
        print(f"PROBLEM  {e}")
        return 1
    for account in accounts:
        print(f"ok       {PLATFORM_NAMES[account.platform]}: {account.handle}")
    missing = [PLATFORM_NAMES[p] for p in PLATFORMS if p not in {a.platform for a in accounts}]
    if missing:
        print(f"missing  no account connected in Zernio for: {', '.join(missing)}")
    return 0 if accounts else 1


def cmd_post_test(args: argparse.Namespace) -> int:
    """Upload a ten-second test card where only the account holder can see it, to prove the route works."""
    import subprocess

    from .post.base import PLATFORM_NAMES, PostError, PostRequest
    from .post.zernio import ZernioPoster

    cfg = load_config(args.config)
    key = secret("ZERNIO_API_KEY")
    if not key:
        print("ZERNIO_API_KEY is not set in .env, so there is nothing to test.")
        return 1
    name = PLATFORM_NAMES[args.platform]
    if args.platform == "instagram":
        print("Instagram has no private upload, so it cannot be tested this way. Test it with the first real clip.")
        return 1
    poster = ZernioPoster(key)
    try:
        account = next((a for a in poster.accounts() if a.platform == args.platform), None)
    except PostError as e:
        print(f"PROBLEM  {e}")
        return 1
    if account is None:
        print(f"No {name} account is connected in Zernio.")
        return 1
    video = cfg.data_root / "post-test" / "test-card.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    made = subprocess.run(
        [cfg.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", "10", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(video)],
        capture_output=True, text=True,
    )
    if made.returncode != 0 or not video.exists():
        print(f"Could not make the test video: {made.stderr.strip()[:300]}")
        return 1
    stamp = time.strftime("%d %b %H:%M:%S")
    request = PostRequest(
        clip_id=int(time.time()), platform=args.platform, account_ref=account.ref, video=video,
        title=f"Argus test {stamp}", caption=f"Argus private test upload, {stamp}. Safe to delete.",
        private=True, seen_by_owner=True,  # the person running this command is the account holder
    )
    how = "as a draft in your TikTok inbox (nothing is published)" if args.platform == "tiktok" else "as a private video"
    print(f"Uploading a 10-second test card to {name} ({account.handle}) {how}. This can take a minute or two.")
    try:
        result = poster.post(request)
    except PostError as e:
        print(f"PROBLEM  {e}")
        return 1
    if result.status == "failed":
        print(f"FAILED   {result.error}")
        return 1
    where = result.url or "(no link yet)"
    print(f"{'ok' if result.status == 'posted' else 'held'}       {name}: {where}")
    if args.platform == "tiktok":
        print("Open TikTok: the draft arrives as an inbox notification. Discard it there. It is not public.")
    else:
        print("Only the account holder can see it. Delete it in the app when you have looked.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m argus", description=f"Argus Clips {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="settings file (default: config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="start watching every channel in config.toml")
    p.add_argument("-v", "--verbose", action="store_true", help="show debug detail on the console")
    p.add_argument("--chat-only", action="store_true",
                   help="log chat and detect moments without recording video (uses almost no bandwidth)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="what a running Argus is doing")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stop", help="stop a running Argus cleanly, wherever it was started from")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("check", help="confirm settings, tools and keys are in place")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("cut", help="save the last N seconds of a channel's buffer")
    p.add_argument("--channel", required=True)
    p.add_argument("--last", type=float, default=60.0, help="seconds to save (default 60)")
    p.add_argument("--out", help="where to save it")
    p.set_defaults(func=cmd_cut)

    p = sub.add_parser("inject", help="make a running Argus clip the last 40 seconds of a channel, as if chat had spiked")
    p.add_argument("--channel", required=True)
    p.set_defaults(func=cmd_inject)

    p = sub.add_parser("replay", help="run logged chat back through the detector")
    p.add_argument("--channel", required=True)
    p.add_argument("--date", help="YYYYMMDD (default: today)")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="try a detector setting, e.g. --set z_trigger=5")
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("cleanup", help="what the clean-up of old footage would delete (deletes nothing by itself)")
    p.add_argument("--delete", action="store_true", help="delete what is due now, without waiting for Argus to do it")
    p.set_defaults(func=cmd_cleanup)

    p = sub.add_parser("clearout", help="delete clips that were never posted and scored under a bar (reports unless --delete)")
    p.add_argument("--below", type=int, default=8, help="the score a clip needs to be kept (default 8)")
    p.add_argument("--delete", action="store_true", help="delete them and take them off the dashboard")
    p.set_defaults(func=cmd_clearout)

    p = sub.add_parser("report", help="how the posts are doing: views by clip, streamer, score, length and layout")
    p.add_argument("--days", type=float, default=14.0, help="how far back to look (default 14)")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("accounts", help="list the accounts the posting service can post to")
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("post-test", help="upload a private ten-second test card to one platform")
    p.add_argument("--platform", required=True, choices=["youtube", "tiktok", "instagram"])
    p.set_defaults(func=cmd_post_test)

    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    load_env()
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"Settings problem: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
