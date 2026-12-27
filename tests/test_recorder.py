"""The recorder's commands, and how it notices that ffmpeg has stopped writing."""

import io
import threading
import time
from types import SimpleNamespace

from argus.config import ChannelCfg, Config, Tools
from argus.sources.base import PARKED, plan_slots
from argus.sources.twitch_rec import TwitchRecorder, ffmpeg_command, streamlink_command


def config(tmp_path) -> Config:
    return Config(data_root=tmp_path, tools=Tools(ffmpeg="ffmpeg", ffprobe="ffprobe", streamlink=("streamlink",)))


def test_streamlink_never_opens_a_browser(tmp_path):
    command = streamlink_command(config(tmp_path), "streamer")
    assert command[command.index("--webbrowser") + 1] == "false"  # a browser check is failed, never worked around
    assert "https://www.twitch.tv/streamer" in command


def test_ffmpeg_copies_and_keeps_its_automatic_filters(tmp_path):
    command = ffmpeg_command(config(tmp_path))
    assert command[command.index("-c") + 1] == "copy"
    # Switching them off made every channel Twitch sends as fragmented MP4 fail at
    # its first frame, in a restart loop. See the note in ffmpeg_command.
    assert "-autobsf" not in " ".join(command)


def read(lines: bytes) -> threading.Event:
    recorder = TwitchRecorder.__new__(TwitchRecorder)
    recorder.login = "streamer"
    gave_up = threading.Event()
    recorder._read_ffmpeg(SimpleNamespace(stderr=io.BytesIO(lines)), gave_up)
    return gave_up


def test_the_recorder_notices_ffmpeg_giving_up():
    # What ffmpeg printed when two recorders went on looking alive while writing nothing.
    assert read(b"[h264 @ 0x1] Invalid NAL unit size (-1801233522 > 27091).\n"
                b"[segment @ 0x2] Error applying bitstream filters to an output packet for stream #0\n"
                b"[out#0/segment @ 0x3] Error muxing a packet\n"
                b"[out#0/segment @ 0x3] Task finished with error code: -1094995529\n").is_set()


# Who gets recorded when more channels are live than the connection can carry -----------------
def ranked(*entries: str) -> list[tuple[str, str, bool]]:
    """ "a:live" or "c:live:parked", most important first."""
    out = []
    for entry in entries:
        login, state, *rest = entry.split(":")
        out.append((login, state, bool(rest)))
    return out


def test_with_no_limit_nobody_is_parked():
    assert plan_slots(ranked("a:live", "b:live", "c:live"), 0) == ([], [])
    assert plan_slots(ranked("a:live", "b:parked:parked"), 0) == ([], ["b"])  # a limit that was lifted


def test_the_least_important_live_channels_are_parked():
    channels = ranked("a:live", "b:waiting", "c:ads", "d:live", "e:live", "f:live")
    assert plan_slots(channels, 3) == (["e", "f"], [])  # b is offline and costs nothing; an ad break still counts
    assert plan_slots(ranked("a:live", "b:live", "c:live"), 3) == ([], [])


def test_a_more_important_channel_going_live_takes_the_place_of_a_lesser_one():
    # b was offline and has just gone live: the last of the three recording gives way.
    assert plan_slots(ranked("a:live", "b:live", "c:live", "d:live", "e:parked:parked"), 3) == (["d"], [])


def test_a_free_place_brings_back_the_most_important_parked_channel():
    channels = ranked("a:waiting", "b:live", "c:live", "d:parked:parked", "e:parked:parked")
    assert plan_slots(channels, 3) == ([], ["d"])
    # d turned out to be offline (waiting), so the next call brings back e as well.
    assert plan_slots(ranked("a:waiting", "b:live", "c:live", "d:waiting", "e:parked:parked"), 3) == ([], ["e"])


def test_a_recorder_that_is_still_starting_keeps_its_place():
    # d was brought back a moment ago and has not gone live yet: e must not be brought back for the same place.
    assert plan_slots(ranked("a:waiting", "b:live", "c:live", "d:starting", "e:parked:parked"), 3) == ([], [])
    # At start-up everything is starting at once and nothing is parked yet.
    assert plan_slots(ranked("a:starting", "b:starting", "c:starting", "d:starting"), 2) == ([], [])


def test_parking_stops_a_recorder_without_counting_as_a_failure(tmp_path):
    recorder = TwitchRecorder(ChannelCfg(login="streamer"), config(tmp_path))
    assert not recorder.parked
    recorder.park()
    assert recorder.parked
    recorder.start()  # parked from the first moment: it must idle, not launch anything
    try:
        deadline = time.monotonic() + 5
        while recorder.state != PARKED and time.monotonic() < deadline:
            time.sleep(0.05)
        assert recorder.state == PARKED and recorder.restarts == 0
    finally:
        recorder.stop()
        recorder.join(timeout=5)
    assert not recorder.is_alive()


def test_a_dropped_channel_is_tried_again_and_comes_back(tmp_path, monkeypatch):
    # Windows blocked a file streamlink needs, every start failed, and all 14 channels were
    # dropped for good. Once the cause is gone a dropped channel must come back without a restart.
    from argus.sources import base, twitch_rec

    monkeypatch.setattr(twitch_rec, "DROPPED_RETRY_S", 0.2)
    monkeypatch.setattr(twitch_rec, "Backoff", lambda: SimpleNamespace(next=lambda ran_for: 0.0, reset=lambda: None))
    seen: list[str] = []
    recorder = TwitchRecorder(ChannelCfg(login="streamer"), config(tmp_path), on_state=lambda login, state, detail: seen.append(state))
    runs = []

    def run_once():
        runs.append(1)
        if len(runs) <= 5:  # the fault is still there: five failed starts in a row
            recorder._last_error = "streamlink exited with code 1"
            return
        recorder._went_live = True  # the fault has gone
        recorder._set_state(base.LIVE, "1080p60")
        recorder._halt.wait(30)

    monkeypatch.setattr(recorder, "_run_once", run_once)
    recorder.start()
    try:
        deadline = time.monotonic() + 10
        while recorder.state != base.LIVE and time.monotonic() < deadline:
            time.sleep(0.02)
        assert recorder.state == base.LIVE
        assert seen.count(base.DROPPED) == 1 and seen.index(base.DROPPED) < seen.index(base.LIVE)
        assert len(runs) == 6  # five failures, the wait, then the try that worked
    finally:
        recorder.stop()
        recorder.join(timeout=5)
    assert not recorder.is_alive()


def test_stopping_does_not_wait_for_a_dropped_channels_next_try(tmp_path, monkeypatch):
    from argus.sources import base, twitch_rec

    monkeypatch.setattr(twitch_rec, "Backoff", lambda: SimpleNamespace(next=lambda ran_for: 0.0, reset=lambda: None))
    recorder = TwitchRecorder(ChannelCfg(login="streamer"), config(tmp_path))
    monkeypatch.setattr(recorder, "_run_once", lambda: setattr(recorder, "_last_error", "streamlink exited with code 1"))
    recorder.start()
    deadline = time.monotonic() + 10
    while recorder.state != base.DROPPED and time.monotonic() < deadline:
        time.sleep(0.02)
    assert recorder.state == base.DROPPED  # now half an hour from its next try
    recorder.stop()
    recorder.join(timeout=5)
    assert not recorder.is_alive()


def test_ordinary_ffmpeg_warnings_do_not_restart_the_recorder():
    assert not read(b"[in#0/mpegts @ 0x1] Packet corrupt (stream = 1, dts = 576317970), dropping it.\n"
                    b"[mpegts @ 0x2] Non-monotonic DTS in output stream 0:1\n").is_set()
