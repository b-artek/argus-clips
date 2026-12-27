"""The rolling recording of one channel: an index of segment files, gap detection, clean-up and cutting.

The recorder writes MPEG-TS segments named by the local time they were opened
(20260101T214503.ts). A segment's start is its file name and its end is its
modification time, both on the same clock as the chat timestamps, so a chat
spike maps straight onto footage without any stream-internal timestamps.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

NAME_FORMAT = "%Y%m%dT%H%M%S"
SEGMENT_PATTERN = "%Y%m%dT%H%M%S.ts"  # passed to ffmpeg's segment muxer with -strftime 1


class NoFootage(Exception):
    """The buffer does not cover the requested time (recorder offline, or the time has been cleaned up)."""


class Hole(Exception):
    """The requested time spans a gap in the recording (ad break or recorder restart)."""


@dataclass(frozen=True, slots=True)
class Segment:
    path: Path
    start: float  # epoch seconds, from the file name (whole seconds)
    end: float  # epoch seconds, from the modification time
    size: int


@dataclass(frozen=True, slots=True)
class CutResult:
    path: Path
    start: float  # wall-clock time of the first frame, to within a second
    end: float
    segments: int
    size: int

    @property
    def duration(self) -> float:
        return self.end - self.start


def parse_segment_time(stem: str) -> float | None:
    try:
        return time.mktime(time.strptime(stem, NAME_FORMAT))
    except ValueError:
        return None


class SegmentIndex:
    """Reads the segment folder of one channel. Holds no state, so several processes can use it at once."""

    def __init__(self, folder: Path, *, segment_seconds: float = 4.0, hole_tolerance: float = 2.0):
        self.folder = Path(folder)
        self.segment_seconds = segment_seconds
        self.hole_tolerance = hole_tolerance

    def scan(self, *, include_open: bool = False, now: float | None = None) -> list[Segment]:
        """Segments in time order. The newest file is still being written unless it has gone quiet,
        so it is left out by default."""
        if not self.folder.exists():
            return []
        segments: list[Segment] = []
        with os.scandir(self.folder) as entries:
            for entry in entries:
                if not entry.name.endswith(".ts"):
                    continue
                start = parse_segment_time(entry.name[:-3])
                if start is None:
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue  # deleted by the janitor between listing and stat
                if stat.st_size == 0:
                    continue
                segments.append(Segment(Path(entry.path), start, stat.st_mtime, stat.st_size))
        segments.sort(key=lambda s: s.start)
        if segments and not include_open:
            now = time.time() if now is None else now
            # A segment that has not been written to for two segment lengths is closed
            # (the recorder stopped). Otherwise the newest one is still open.
            if now - segments[-1].end < 2 * self.segment_seconds:
                segments.pop()
        return segments

    def holes(self, segments: list[Segment]) -> list[tuple[float, float]]:
        """Gaps between consecutive segments, as (gap start, gap end)."""
        return [
            (a.end, b.start)
            for a, b in zip(segments, segments[1:])
            if b.start - a.end > self.hole_tolerance
        ]

    def covered_until(self, now: float | None = None) -> float | None:
        segments = self.scan(now=now)
        return segments[-1].end if segments else None

    def wait_until(self, t_end: float, *, timeout: float = 30.0, poll: float = 0.5) -> bool:
        """Block until closed segments reach t_end. Returns False on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            covered = self.covered_until()
            if covered is not None and covered >= t_end:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll)

    def select(self, t0: float, t1: float, *, now: float | None = None) -> list[Segment]:
        """The closed segments needed for [t0, t1]. Raises if the time is not fully and continuously covered."""
        if t1 <= t0:
            raise ValueError("t1 must be after t0")
        segments = self.scan(now=now)
        chosen = [s for s in segments if s.end > t0 and s.start < t1]
        if not chosen:
            raise NoFootage(f"no footage between {_clock(t0)} and {_clock(t1)}")
        # Names are whole seconds, so allow a second of slack at the head.
        if chosen[0].start > t0 + 1.0 + self.hole_tolerance:
            raise NoFootage(f"footage starts at {_clock(chosen[0].start)}, after the requested {_clock(t0)}")
        if chosen[-1].end < t1 - self.hole_tolerance:
            raise NoFootage(f"footage ends at {_clock(chosen[-1].end)}, before the requested {_clock(t1)}")
        gaps = self.holes(chosen)
        if gaps:
            start, end = gaps[0]
            raise Hole(f"gap in the recording from {_clock(start)} to {_clock(end)}")
        return chosen

    def cut(self, t0: float, t1: float, out_path: Path, *, now: float | None = None) -> CutResult:
        """Join the segments covering [t0, t1] into one MPEG-TS file.

        Segments from one recorder run carry continuous timestamps, so joining the
        bytes gives a valid stream. The result starts up to one segment before t0;
        precise trimming happens at render time.
        """
        chosen = self.select(t0, t1, now=now)
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".part")
        size = 0
        with open(tmp, "wb") as out:
            for seg in chosen:
                with open(seg.path, "rb") as src:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
                        size += len(chunk)
        os.replace(tmp, out_path)
        return CutResult(out_path, chosen[0].start, chosen[-1].end, len(chosen), size)

    def clean(self, keep_seconds: float, *, now: float | None = None) -> int:
        """Delete segments that ended more than keep_seconds ago. Returns how many were removed."""
        now = time.time() if now is None else now
        removed = 0
        for seg in self.scan(include_open=True, now=now):
            if now - seg.end <= keep_seconds:
                continue
            try:
                seg.path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except PermissionError:
                pass  # Windows: still open by ffmpeg or a cut in progress; the next pass gets it
        return removed

    def stats(self, *, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        segments = self.scan(include_open=True, now=now)
        if not segments:
            return {"segments": 0, "seconds": 0.0, "bytes": 0, "age": None, "holes": 0}
        return {
            "segments": len(segments),
            "seconds": round(segments[-1].end - segments[0].start, 1),
            "bytes": sum(s.size for s in segments),
            "age": round(now - segments[-1].end, 1),  # seconds since the newest write
            "holes": len(self.holes(segments)),
        }


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))
