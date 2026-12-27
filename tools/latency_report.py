"""How fast is Argus? Reads the clips it has made and prints how long each step took.

    python tools/latency_report.py            (everything from the last 24 hours)
    python tools/latency_report.py --hours 6

"Moment to done" runs from when the moment happened on screen (as near as chat
can tell) to the finished file on disk. Posting time is not included yet.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from argus.config import load_config  # noqa: E402
from argus.db import Database  # noqa: E402

STEPS = [
    ("screen_moment_to_cut_s", "moment on screen -> raw clip saved"),
    ("stills_s", "stills"),
    ("facecam_and_transcript_s", "facecam + transcript"),
    ("screen_s", "AI screen"),
    ("review_s", "AI review"),
    ("render_s", "render"),
    ("total_s", "whole pipeline"),
    ("screen_moment_to_done_s", "moment on screen -> finished clip"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hours", type=float, default=24.0)
    args = parser.parse_args()
    cfg = load_config(resolve_tools=False)
    if not cfg.db_path.exists():
        print("No database yet: Argus has not run.")
        return 1
    db = Database(cfg.db_path)
    rows = db.query(
        "SELECT c.state, c.timings, ch.login FROM clips c JOIN moments m ON m.id = c.moment_id "
        "JOIN channels ch ON ch.id = m.channel_id WHERE c.created_at >= ?",
        (time.time() - args.hours * 3600,),
    )
    dropped = db.query("SELECT status, COUNT(*) AS n FROM moments WHERE created_at >= ? GROUP BY status",
                       (time.time() - args.hours * 3600,))
    db.close()
    if not rows:
        print(f"No clips in the last {args.hours:g} hours.")
        return 0

    states = Counter(r["state"] for r in rows)
    print(f"Last {args.hours:g} hours: {len(rows)} clip(s): " + ", ".join(f"{n} {s.replace('_', ' ')}" for s, n in states.most_common()))
    print("Moments by outcome: " + ", ".join(f"{r['n']} {r['status']}" for r in dropped))
    print()
    print(f"{'step':<38}{'clips':>6}{'median':>9}{'slowest':>9}")
    rendered = [json.loads(r["timings"] or "{}") for r in rows if r["state"] == "rendered"]
    for key, label in STEPS:
        values = [t[key] for t in rendered if key in t]
        if values:
            print(f"{label:<38}{len(values):>6}{statistics.median(values):>8.1f}s{max(values):>8.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
