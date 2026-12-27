"""What every platform has to provide: something that records, and something that reads chat.

Twitch is the only implementation today. Kick and YouTube Live slot in behind the
same two interfaces once they can be read through their official routes.
"""

from __future__ import annotations

from typing import Callable, Protocol

from ..events import ChatEvent

# Recorder states
STARTING = "starting"  # processes launched, nothing known yet
WAITING = "waiting"  # channel is offline; polling for it to go live
LIVE = "live"  # writing segments
ADS = "ads"  # live, but an ad break is pausing the footage
RESTARTING = "restarting"  # stopped or stalled, about to start again
PARKED = "parked"  # live or not, it is not being recorded: enough higher-priority channels are (max_live)
DROPPED = "dropped"  # gave up after repeated failures: tried again every half hour, and worth a human's look
STOPPED = "stopped"

RECORDING = (LIVE, ADS)  # the states in which a recorder is pulling a stream down


def plan_slots(ranked: list[tuple[str, str, bool]], max_live: int) -> tuple[list[str], list[str]]:
    """Which recorders to park and which to bring back, to keep at most `max_live` streams recording.

    `ranked` lists every recorder as (login, state, parked), most important first: the order the
    channels have in config.toml. Returns (logins to park, logins to unpark).

    A recorder that is waiting for its channel to go live costs nothing, so it is never parked.
    When too many are recording, the least important of them are parked. When there is room, the
    most important parked ones are brought back, one per free place: one that turns out to be
    offline just waits, and the next call brings back the next.
    """
    if max_live <= 0:  # no limit
        return [], [login for login, _, parked in ranked if parked]
    recording = [login for login, state, parked in ranked if state in RECORDING and not parked]
    if len(recording) > max_live:
        return recording[max_live:], []
    free = max_live - len(recording)
    # A recorder brought back a moment ago is still starting up and will take a place if its channel is live.
    free -= sum(1 for _, state, parked in ranked if not parked and state in (STARTING, RESTARTING))
    parked_now = [login for login, _, parked in ranked if parked]
    return [], parked_now[:max(0, free)]

OnChat = Callable[[ChatEvent], None]
OnState = Callable[[str, str, str], None]  # channel login, new state, detail


class Recorder(Protocol):
    login: str
    state: str

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def is_alive(self) -> bool: ...


class ChatSource(Protocol):
    connected: bool

    async def run(self) -> None: ...
