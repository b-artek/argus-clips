"""Which of these Twitch channels are live right now, and how busy is their chat?

    python tools/live_check.py channel_a channel_b channel_c
    python tools/live_check.py --chat 45 channel_a channel_b channel_c     (also sample chat for 45 seconds)
    python tools/live_check.py --config                          (check the channels in config.toml)

Used to pick channels worth watching and to test changes against whatever is live.
It only reads public information, with the browser check disabled like the recorder.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from streamlink import Streamlink  # noqa: E402

from argus.config import load_config  # noqa: E402
from argus.sources.twitch_chat import TwitchChat  # noqa: E402


def check(login: str) -> dict:
    session = Streamlink()
    session.set_option("webbrowser", False)
    try:
        _, plugin_class, url = session.resolve_url(f"https://www.twitch.tv/{login}")
        plugin = plugin_class(session, url)
        streams = plugin.streams()
        if not streams:
            return {"login": login, "live": False}
        qualities = [q for q in streams if q not in ("best", "worst")]
        return {
            "login": login, "live": True,
            "category": plugin.get_category() or "", "title": (plugin.get_title() or "")[:60],
            "best": next((q for q in ("1080p60", "1080p", "936p60", "720p60", "720p") if q in streams), qualities[-1] if qualities else "?"),
        }
    except Exception as e:
        return {"login": login, "live": False, "error": f"{type(e).__name__}: {str(e)[:80]}"}


async def sample_chat(logins: list[str], seconds: float) -> dict[str, int]:
    chat = TwitchChat(logins, lambda ev: None, hasher=lambda uid: uid)
    task = asyncio.create_task(chat.run())
    # Joining takes 11 s per 15 channels; start counting once everything has had time to join.
    join_time = 11.0 * ((len(logins) - 1) // 15) + 5.0
    await asyncio.sleep(join_time)
    before = dict(chat.counts)
    await asyncio.sleep(seconds)
    task.cancel()
    return {login: chat.counts[login] - before.get(login, 0) for login in logins}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logins", nargs="*")
    parser.add_argument("--config", action="store_true", help="check the channels in config.toml")
    parser.add_argument("--chat", type=float, default=0, metavar="SECONDS", help="also sample chat for this long")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")

    logins = [login.lower().lstrip("@") for login in args.logins]
    if args.config:
        logins += [c.login for c in load_config(resolve_tools=False).channels]
    logins = list(dict.fromkeys(logins))
    if not logins:
        parser.error("give some channel names, or --config")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(check, logins))
    live = [r for r in results if r["live"]]
    rates: dict[str, int] = {}
    if args.chat and live:
        counts = asyncio.run(sample_chat([r["login"] for r in live], args.chat))
        rates = {login: round(n * 60 / args.chat) for login, n in counts.items()}
        live.sort(key=lambda r: -rates.get(r["login"], 0))

    print(f"{len(live)} of {len(results)} live")
    for r in live:
        rate = f"{rates[r['login']]:>5}/min  " if rates else ""
        print(f"  {r['login']:<20}{rate}{r['best']:<9}{r['category'][:24]:<26}{r['title']}")
    errors = [r for r in results if r.get("error")]
    for r in errors:
        print(f"  {r['login']:<20}ERROR {r['error']}")
    offline = [r["login"] for r in results if not r["live"] and not r.get("error")]
    if offline:
        print("offline: " + ", ".join(offline))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
