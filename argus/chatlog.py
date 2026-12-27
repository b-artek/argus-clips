"""Chat on disk: one JSON line per message, per channel, per day.

These logs are what the detector is tuned against (python -m argus replay).
Usernames never reach the disk: each is replaced by a hash salted with a random
value that stays on this machine. Logs older than 14 days are deleted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from typing import IO, Callable

from .events import ChatEvent

log = logging.getLogger(__name__)
KEEP_DAYS = 14


def make_hasher(data_root: Path) -> Callable[[str], str]:
    """A function that turns a user id into a short stable hash for this install."""
    salt_file = data_root / "salt.txt"
    if salt_file.exists():
        salt = salt_file.read_text(encoding="ascii").strip()
    else:
        data_root.mkdir(parents=True, exist_ok=True)
        salt = secrets.token_hex(16)
        salt_file.write_text(salt, encoding="ascii")

    def hasher(user_id: str) -> str:
        return hashlib.sha1(f"{salt}:{user_id}".encode("utf-8")).hexdigest()[:12]

    return hasher


class ChatLog:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._files: dict[str, tuple[str, IO[str]]] = {}

    def write(self, ev: ChatEvent) -> None:
        day = time.strftime("%Y%m%d", time.localtime(ev.ts))
        current = self._files.get(ev.channel)
        if current is None or current[0] != day:
            if current is not None:
                current[1].close()
            folder = self.root / ev.channel
            folder.mkdir(parents=True, exist_ok=True)
            handle = open(folder / f"{day}.jsonl", "a", encoding="utf-8", buffering=1)
            self._files[ev.channel] = current = (day, handle)
        entry = {"t": round(ev.ts, 3), "u": ev.user, "m": ev.text}
        if ev.emotes:
            entry["e"] = ev.emotes
        if ev.kind != "msg":
            entry["k"] = ev.kind
        current[1].write(json.dumps(entry, ensure_ascii=False) + "\n")

    def close(self) -> None:
        for _, handle in self._files.values():
            handle.close()
        self._files.clear()

    def clean(self, *, keep_days: int = KEEP_DAYS, now: float | None = None) -> int:
        """Delete day files older than keep_days. Returns how many were removed."""
        cutoff = time.strftime("%Y%m%d", time.localtime((now or time.time()) - keep_days * 86400))
        removed = 0
        if not self.root.exists():
            return 0
        for path in self.root.glob("*/*.jsonl"):
            if path.stem < cutoff:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed


def read_chat_log(path: Path, channel: str = "") -> list[ChatEvent]:
    """Load one day file back into events, in time order."""
    channel = channel or path.parent.name
    events: list[ChatEvent] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue  # a line cut short by a crash
            events.append(ChatEvent(
                ts=float(entry["t"]), channel=channel, user=entry.get("u", ""), text=entry.get("m", ""),
                kind=entry.get("k", "msg"), emotes=int(entry.get("e", 0)),
            ))
    events.sort(key=lambda e: e.ts)
    return events
