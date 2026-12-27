"""Twitch chat over IRC (TLS), read-only.

One connection serves every channel. By default it logs in anonymously; if Twitch
ever refuses that, set TWITCH_CHAT_NICK and TWITCH_CHAT_TOKEN in .env to log in
as a normal account instead. Messages are stamped with the local clock on arrival
so they share a clock with the recording.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Iterable

from ..detect.lexicon import BOTS
from ..events import ChatEvent
from .base import OnChat

log = logging.getLogger(__name__)

HOST = "irc.chat.twitch.tv"
PORT = 6697
JOIN_BATCH = 15  # Twitch allows 20 joins per 10 seconds; stay under it
JOIN_PAUSE = 11.0
SILENCE_LIMIT = 150.0  # with our own pings every 60 s, this much silence means the link is dead
PING_EVERY = 60.0


class ChatAuthError(Exception):
    """Twitch refused the login. Retrying will not help."""


@dataclass(slots=True)
class IrcMessage:
    tags: dict[str, str]
    prefix: str
    command: str
    params: list[str]


def parse_line(line: str) -> IrcMessage | None:
    line = line.rstrip("\r\n")
    if not line:
        return None
    tags: dict[str, str] = {}
    if line.startswith("@"):
        raw_tags, _, line = line[1:].partition(" ")
        for item in raw_tags.split(";"):
            key, _, value = item.partition("=")
            tags[key] = value
    prefix = ""
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
    trailing: str | None = None
    if line.startswith(":"):
        line, trailing = "", line[1:]
    elif " :" in line:
        line, _, trailing = line.partition(" :")
    parts = line.split()
    if not parts:
        return None
    params = parts[1:]
    if trailing is not None:
        params.append(trailing)
    return IrcMessage(tags, prefix, parts[0].upper(), params)


def count_emotes(tag: str) -> int:
    """The emotes tag looks like 25:0-4,12-16/1902:6-10."""
    if not tag:
        return 0
    return sum(len(part.partition(":")[2].split(",")) for part in tag.split("/") if ":" in part)


def to_event(msg: IrcMessage, now: float, hasher: Callable[[str], str]) -> ChatEvent | None:
    """A chat message or raid notice as a ChatEvent; anything else (and bots) as None."""
    if msg.command == "PRIVMSG" and len(msg.params) >= 2:
        login = msg.prefix.partition("!")[0].lower()
        if login in BOTS:
            return None
        text = msg.params[1]
        if text.startswith("\x01ACTION ") and text.endswith("\x01"):
            text = text[8:-1]  # a /me message
        text = text.strip()
        if not text:
            return None
        return ChatEvent(
            ts=now,
            channel=msg.params[0].lstrip("#").lower(),
            user=hasher(msg.tags.get("user-id") or login),
            text=text,
            emotes=count_emotes(msg.tags.get("emotes", "")),
        )
    if msg.command == "USERNOTICE" and msg.tags.get("msg-id") == "raid" and msg.params:
        return ChatEvent(
            ts=now,
            channel=msg.params[0].lstrip("#").lower(),
            user="",
            text=f"raid of {msg.tags.get('msg-param-viewerCount', '?')}",
            kind="raid",
        )
    return None


class TwitchChat:
    def __init__(self, logins: Iterable[str], on_event: OnChat, *, hasher: Callable[[str], str],
                 nick: str | None = None, token: str | None = None):
        self.logins = sorted({login.lower() for login in logins})
        self.on_event = on_event
        self.hasher = hasher
        self.nick = nick
        self.token = token
        self.connected = False
        self.joined: set[str] = set()
        self.counts: Counter[str] = Counter()
        self.last_data = 0.0
        self.reconnects = 0

    async def run(self) -> None:
        """Stay connected forever. Raises only when Twitch refuses the login."""
        delay = 2.0
        while True:
            started = time.monotonic()
            try:
                await self._session()
            except ChatAuthError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network errors of every kind: reconnect
                log.warning("chat connection lost: %s: %s", type(e).__name__, e)
            finally:
                self.connected = False
                self.joined.clear()
            if time.monotonic() - started > 300:
                delay = 2.0  # it was healthy for a while; start the backoff again
            self.reconnects += 1
            await asyncio.sleep(delay + random.uniform(0, 1))
            delay = min(delay * 2, 60.0)

    async def _session(self) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(HOST, PORT, ssl=True), timeout=20)
        try:
            def send(line: str) -> None:
                writer.write((line + "\r\n").encode("utf-8"))

            send("CAP REQ :twitch.tv/tags twitch.tv/commands")
            if self.token and self.nick:
                token = self.token if self.token.startswith("oauth:") else f"oauth:{self.token}"
                send(f"PASS {token}")
                send(f"NICK {self.nick.lower()}")
            else:
                send(f"NICK justinfan{random.randint(10000, 99999)}")
            await writer.drain()

            joiner: asyncio.Task | None = None
            pinger = asyncio.create_task(self._ping(writer))
            try:
                while True:
                    raw = await asyncio.wait_for(reader.readline(), timeout=SILENCE_LIMIT)
                    if not raw:
                        raise ConnectionError("Twitch closed the connection")
                    now = time.time()
                    self.last_data = now
                    msg = parse_line(raw.decode("utf-8", errors="replace"))
                    if msg is None:
                        continue
                    if msg.command == "PING":
                        send(f"PONG :{msg.params[-1] if msg.params else 'tmi.twitch.tv'}")
                        await writer.drain()
                    elif msg.command == "001":
                        self.connected = True
                        log.info("chat connected, joining %d channel(s)", len(self.logins))
                        joiner = asyncio.create_task(self._join_all(writer))
                    elif msg.command == "JOIN" and msg.params:
                        self.joined.add(msg.params[0].lstrip("#").lower())
                    elif msg.command == "RECONNECT":
                        raise ConnectionError("Twitch asked us to reconnect")
                    elif msg.command == "NOTICE" and msg.params and "authentication failed" in msg.params[-1].lower():
                        raise ChatAuthError(msg.params[-1])
                    else:
                        event = to_event(msg, now, self.hasher)
                        if event is not None:
                            self.counts[event.channel] += 1
                            self.on_event(event)
            finally:
                pinger.cancel()
                if joiner is not None:
                    joiner.cancel()
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=5)
            except Exception:
                pass

    async def _join_all(self, writer: asyncio.StreamWriter) -> None:
        for i in range(0, len(self.logins), JOIN_BATCH):
            if i:
                await asyncio.sleep(JOIN_PAUSE)
            batch = self.logins[i:i + JOIN_BATCH]
            writer.write(("JOIN " + ",".join(f"#{login}" for login in batch) + "\r\n").encode("utf-8"))
            await writer.drain()
        await asyncio.sleep(20)
        missing = sorted(set(self.logins) - self.joined)
        if missing:
            log.warning("chat did not join: %s (check the spelling, or the channel may not exist)", ", ".join(missing))

    async def _ping(self, writer: asyncio.StreamWriter) -> None:
        while True:
            await asyncio.sleep(PING_EVERY)
            writer.write(b"PING :argus\r\n")
            await writer.drain()
