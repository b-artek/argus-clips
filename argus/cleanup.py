"""Old footage is deleted, by the rules below.

Every moment that reaches the review gets a folder, `clips/<channel>/<date>-<time>-m<number>`,
holding the raw footage it was cut from (`raw.ts`, 40 to 75 MB) and, if a clip was made, the
finished video (`clip.mp4`). Nothing else on the disk grows, and nothing deleted it: 9 GB in the
first day and a half.

The rule:
- Raw footage goes after `raw_days` (2), unless the clip made from it has been posted.
- A folder with no finished clip in it (the review turned the moment down) has nothing else worth
  keeping, so the whole folder goes with its raw footage.
- Everything goes after `clip_days` (10), posted or not.

Only files are removed. The database keeps its record of every moment, review and post.

Only folders with the name Argus gives a moment's folder are ever touched, and only inside the
clips folder. Hand-made cuts in `clips/manual`, and anything else someone has put there, are left alone.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

log = logging.getLogger(__name__)

CLIP_FOLDER = re.compile(r"^(\d{8}-\d{6})-m\d+$")  # e.g. 20260101-013516-m518: the moment's local time and number
RAW = "raw.ts"
FINISHED = "clip.mp4"
DAY = 86400.0


@dataclass(frozen=True, slots=True)
class Removal:
    path: Path  # a moment's folder, or the raw footage inside one
    whole: bool  # True: the folder and everything in it
    size: int  # bytes it frees
    why: str  # "old", "no_clip" or "raw"


def folder_time(name: str) -> float | None:
    """When the moment happened, from its folder's name. None if the name is not one Argus gives."""
    match = CLIP_FOLDER.match(name)
    if match is None:
        return None
    try:
        return time.mktime(time.strptime(match.group(1), "%Y%m%d-%H%M%S"))
    except (ValueError, OverflowError):
        return None


def clip_folders(clips_root: Path) -> Iterator[tuple[Path, float]]:
    """Every moment's folder under the clips folder, with when its moment happened."""
    if not clips_root.is_dir():
        return
    for channel in sorted(clips_root.iterdir()):
        if not _real_dir(channel):
            continue
        for folder in sorted(channel.iterdir()):
            when = folder_time(folder.name)
            if when is not None and _real_dir(folder):
                yield folder, when


def plan(clips_root: Path, *, now: float, raw_days: float, clip_days: float,
         posted: Iterable[str | Path] = ()) -> list[Removal]:
    """What the rule says should go now. Deletes nothing. `posted` holds the folders of posted clips.
    A limit of 0 days switches that part of the rule off."""
    keep_raw = {path_key(p) for p in posted}
    removals: list[Removal] = []
    for folder, when in clip_folders(clips_root):
        age = (now - when) / DAY
        raw = folder / RAW
        if clip_days > 0 and age >= clip_days:
            removals.append(Removal(folder, True, size_of(folder), "old"))
        elif raw_days > 0 and age >= raw_days:
            if not (folder / FINISHED).is_file():
                removals.append(Removal(folder, True, size_of(folder), "no_clip"))
            elif raw.is_file() and path_key(folder) not in keep_raw:
                removals.append(Removal(raw, False, raw.stat().st_size, "raw"))
    return removals


def below_bar(clips_root: Path, *, keep: Iterable[str | Path], now: float, min_age_s: float = 3600.0) -> list[Removal]:
    """Every moment's folder not in `keep`, whole, for clearing out clips that are not being posted
    and fall below the bar. `keep` holds the folders of
    posted clips and of clips at the bar or above (`Database.folders_to_keep`). A folder younger than
    `min_age_s` is left alone, in case its moment is still being worked on. Deletes nothing."""
    keep_keys = {path_key(p) for p in keep}
    return [Removal(folder, True, size_of(folder), "below_bar") for folder, when in clip_folders(clips_root)
            if path_key(folder) not in keep_keys and now - when >= min_age_s]


def next_due(clips_root: Path, *, now: float, raw_days: float, clip_days: float,
             posted: Iterable[str | Path] = ()) -> float | None:
    """When the next thing falls due that is not due yet. None if nothing ever will."""
    keep_raw = {path_key(p) for p in posted}
    times: list[float] = []
    for folder, when in clip_folders(clips_root):
        finished = (folder / FINISHED).is_file()
        raw_goes_early = not finished or ((folder / RAW).is_file() and path_key(folder) not in keep_raw)
        if raw_days > 0 and raw_goes_early:
            times.append(when + raw_days * DAY)
        if clip_days > 0:
            times.append(when + clip_days * DAY)
    upcoming = [t for t in times if t > now]
    return min(upcoming) if upcoming else None


def carry_out(removals: Iterable[Removal], clips_root: Path) -> tuple[int, int]:
    """Delete what was planned. Returns (how many went, bytes freed).

    Each one is checked again here: it must be a moment's folder directly under a channel's folder
    in `clips_root`, or the raw footage inside one. Anything else is refused, whatever the plan says.
    """
    root = path_key(clips_root)
    done = freed = 0
    for removal in removals:
        if not _is_ours(removal, root):
            log.error("refusing to delete %s: it is not a clip folder or the raw footage in one", removal.path)
            continue
        try:
            if removal.whole:
                shutil.rmtree(removal.path)
            else:
                removal.path.unlink()
        except FileNotFoundError:
            continue  # already gone
        except OSError as e:
            log.warning("could not delete %s (%s); it will be tried again", removal.path, e)
            continue
        done += 1
        freed += removal.size
    return done, freed


def _is_ours(removal: Removal, root: str) -> bool:
    try:
        parts = Path(os.path.relpath(path_key(removal.path), root)).parts
    except ValueError:  # on another drive
        return False
    if not parts or parts[0] == ".." or len(parts) < 2 or CLIP_FOLDER.match(parts[1]) is None:
        return False
    if removal.whole:
        return len(parts) == 2 and _real_dir(removal.path)
    return len(parts) == 3 and parts[2] == RAW


def _real_dir(path: Path) -> bool:
    """A directory that is really there, not a link or junction to somewhere else."""
    return path.is_dir() and not path.is_symlink() and not os.path.isjunction(path)


def path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def size_of(folder: Path) -> int:
    total = 0
    for item in folder.rglob("*"):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            pass
    return total
