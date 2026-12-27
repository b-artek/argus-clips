"""Old footage is deleted by the keep rule: raw footage after 2 days unless its clip was
posted, everything after 10 days. Only Argus's own clip folders are ever touched."""

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from argus import cleanup
from argus.app import Argus
from argus.cleanup import Removal, carry_out, next_due, plan
from argus.config import ConfigError, KeepCfg, load_config
from argus.db import Database

NOW = time.mktime((2026, 11, 20, 12, 0, 0, 0, 0, -1))
DAY = 86400
RULE = dict(now=NOW, raw_days=2, clip_days=10)


def moment(root: Path, channel: str, days_old: float, number: int, *, clip: bool, raw: bool = True) -> Path:
    """A moment's folder as Argus leaves it, named for when the moment happened."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW - days_old * DAY))
    folder = root / channel / f"{stamp}-m{number}"
    folder.mkdir(parents=True)
    (folder / "moment.json").write_text("{}", encoding="utf-8")
    (folder / "clip.json").write_text("{}", encoding="utf-8")
    if raw:
        (folder / "raw.ts").write_bytes(b"r" * 4000)
    if clip:
        (folder / "clip.mp4").write_bytes(b"c" * 1500)
        (folder / "clip.ass").write_text("captions", encoding="utf-8")
    return folder


def names(removals: list[Removal], root: Path) -> list[str]:
    return sorted(f"{r.path.relative_to(root).as_posix()}{' (all)' if r.whole else ''}" for r in removals)


# The rule ---------------------------------------------------------------------------------
def test_nothing_under_two_days_old_is_touched(tmp_path):
    moment(tmp_path, "example_streamer_three", 1.9, 1, clip=False)
    moment(tmp_path, "example_streamer_three", 1.9, 2, clip=True)
    moment(tmp_path, "example_streamer_three", 0.01, 3, clip=False)  # still being worked on
    assert plan(tmp_path, **RULE) == []


def test_a_moment_the_review_turned_down_goes_whole_after_two_days(tmp_path):
    folder = moment(tmp_path, "example_streamer_four", 2.1, 1, clip=False)
    (removal,) = plan(tmp_path, **RULE)
    assert removal.path == folder and removal.whole and removal.why == "no_clip" and removal.size >= 4000


def test_a_finished_clip_loses_only_its_raw_footage_after_two_days(tmp_path):
    folder = moment(tmp_path, "example_streamer", 2.1, 1, clip=True)
    (removal,) = plan(tmp_path, **RULE)
    assert removal.path == folder / "raw.ts" and not removal.whole and removal.size == 4000 and removal.why == "raw"
    assert carry_out([removal], tmp_path) == (1, 4000)
    assert (folder / "clip.mp4").exists() and (folder / "clip.json").exists() and not (folder / "raw.ts").exists()
    assert plan(tmp_path, **RULE) == []  # nothing more until it is ten days old


def test_a_posted_clip_keeps_its_raw_footage_until_ten_days(tmp_path):
    posted = moment(tmp_path, "example_streamer_three", 9.9, 1, clip=True)
    moment(tmp_path, "example_streamer_three", 9.9, 2, clip=True)  # made at the same time, never posted
    assert names(plan(tmp_path, posted=[str(posted)], **RULE), tmp_path) == [f"example_streamer_three/{posted.name[:-1]}2/raw.ts"]
    # The database's copy of the path may differ in case or slashes from what is on disk.
    odd = str(posted).replace("\\", "/")
    odd = odd.upper() if os.name == "nt" else odd
    assert len(plan(tmp_path, posted=[odd], **RULE)) == 1


def test_everything_goes_after_ten_days_posted_or_not(tmp_path):
    posted = moment(tmp_path, "example_streamer_three", 10.1, 1, clip=True)
    unposted = moment(tmp_path, "example_streamer", 10.1, 2, clip=True, raw=False)
    rejected = moment(tmp_path, "example_streamer", 30, 3, clip=False)
    removals = plan(tmp_path, posted=[posted], **RULE)
    assert names(removals, tmp_path) == sorted(f"{f.parent.name}/{f.name} (all)" for f in (posted, unposted, rejected))
    assert {r.why for r in removals} == {"old"}
    done, freed = carry_out(removals, tmp_path)
    assert done == 3 and freed == sum(r.size for r in removals)
    assert not posted.exists() and not unposted.exists() and not rejected.exists()
    assert (tmp_path / "example_streamer_three").is_dir()  # the channel's folder stays


def test_a_limit_of_zero_days_means_never(tmp_path):
    moment(tmp_path, "a", 50, 1, clip=False)
    moment(tmp_path, "a", 50, 2, clip=True)
    assert plan(tmp_path, now=NOW, raw_days=0, clip_days=0) == []
    assert {r.why for r in plan(tmp_path, now=NOW, raw_days=2, clip_days=0)} == {"no_clip", "raw"}
    assert {r.why for r in plan(tmp_path, now=NOW, raw_days=0, clip_days=10)} == {"old"}


def test_when_the_next_footage_falls_due(tmp_path):
    assert next_due(tmp_path, **RULE) is None  # nothing on disk
    moment(tmp_path, "a", 1.5, 1, clip=False)  # due in half a day
    posted = moment(tmp_path, "a", 1.0, 2, clip=True)  # posted: due in nine days
    assert next_due(tmp_path, posted=[posted], **RULE) == pytest.approx(NOW + 0.5 * DAY, abs=2)
    moment(tmp_path, "a", 3.0, 3, clip=False)  # already due: not "next"
    assert next_due(tmp_path, posted=[posted], **RULE) == pytest.approx(NOW + 0.5 * DAY, abs=2)


# What is never touched --------------------------------------------------------------------
def test_only_argus_clip_folders_are_touched(tmp_path):
    manual = tmp_path / "manual"  # hand-made cuts and anything else kept there
    (manual / "debug_frames").mkdir(parents=True)
    (manual / "debug_frames" / "kf_0001.jpg").write_bytes(b"x")
    (manual / "test-cut.ts").write_bytes(b"x" * 100)
    os.utime(manual / "debug_frames", (NOW - 90 * DAY, NOW - 90 * DAY))
    notes = tmp_path / "example_streamer_three" / "notes"  # a folder somebody made inside a channel's folder
    notes.mkdir(parents=True)
    (notes / "raw.ts").write_bytes(b"x")
    (tmp_path / "example_streamer_three" / "20200101-000000-m1").write_text("a file with a folder's name", encoding="utf-8")
    (tmp_path / "20200101-000000-m2").mkdir()  # the right name at the wrong depth
    deep = tmp_path / "example_streamer_three" / "keep" / "20200101-000000-m3"
    deep.mkdir(parents=True)
    assert plan(tmp_path, **RULE) == []
    assert plan(tmp_path / "does-not-exist", **RULE) == []


def test_a_plan_that_points_anywhere_else_is_refused(tmp_path, caplog):
    clips = tmp_path / "clips"
    real = moment(clips, "example_streamer_three", 20, 1, clip=True)
    elsewhere = tmp_path / "other" / "example_streamer_three" / "20200101-000000-m9"
    elsewhere.mkdir(parents=True)
    (elsewhere / "raw.ts").write_bytes(b"x")
    wrong = [
        Removal(elsewhere, True, 1, "old"),  # outside the clips folder
        Removal(elsewhere / "raw.ts", False, 1, "raw"),
        Removal(clips, True, 1, "old"),  # the clips folder itself
        Removal(clips / "example_streamer_three", True, 1, "old"),  # a whole channel
        Removal(real / "clip.mp4", False, 1, "raw"),  # a file that is not raw footage
        Removal(real / "raw.ts", True, 1, "old"),  # a file passed off as a folder
        Removal(clips / "example_streamer_three" / ".." / ".." / "other" / "example_streamer_three" / elsewhere.name, True, 1, "old"),  # climbing out
    ]
    assert carry_out(wrong, clips) == (0, 0)
    assert elsewhere.exists() and (elsewhere / "raw.ts").exists()
    assert real.exists() and (real / "clip.mp4").exists() and (real / "raw.ts").exists()
    assert caplog.text.count("refusing to delete") == len(wrong)


def test_a_file_that_cannot_be_deleted_does_not_stop_the_rest(tmp_path, monkeypatch, caplog):
    stuck = moment(tmp_path, "a", 20, 1, clip=True)
    fine = moment(tmp_path, "a", 20, 2, clip=True)
    real_rmtree = cleanup.shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if Path(path) == stuck:
            raise PermissionError(13, "the file is open in another program")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cleanup.shutil, "rmtree", rmtree)
    done, _ = carry_out(plan(tmp_path, **RULE), tmp_path)
    assert done == 1 and stuck.exists() and not fine.exists()
    assert "it will be tried again" in caplog.text
    gone = Removal(fine, True, 1, "old")  # deleted by hand in the meantime: not an error
    assert carry_out([gone], tmp_path) == (0, 0)


# Settings, database and the running program -------------------------------------------------
def write_config(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f'[paths]\ndata_root = "{tmp_path.as_posix()}"\n{extra}\n[[channels]]\nlogin = "a"\n', encoding="utf-8")
    return path


def test_the_rule_is_two_and_ten_days_unless_config_says_otherwise(tmp_path):
    assert KeepCfg() == KeepCfg(raw_days=2.0, clip_days=10.0)
    assert load_config(write_config(tmp_path, ""), resolve_tools=False).keep == KeepCfg()
    cfg = load_config(write_config(tmp_path, "[keep]\nraw_days = 3\nclip_days = 14"), resolve_tools=False)
    assert (cfg.keep.raw_days, cfg.keep.clip_days) == (3, 14)


@pytest.mark.parametrize("keep, message", [
    ("raw_days = 12", "raw_days is larger than clip_days"),
    ("clip_days = -1", "0 or more"),
    ('raw_days = "two"', "number of days"),
    ("raw_hours = 5", "unknown setting"),
])
def test_a_keep_rule_that_makes_no_sense_is_refused(tmp_path, keep, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write_config(tmp_path, f"[keep]\n{keep}"), resolve_tools=False)


def test_the_database_knows_which_clips_were_posted(tmp_path):
    db = Database(":memory:")
    db.execute("INSERT INTO channels (id, platform, login) VALUES (1, 'twitch', 'a')")
    db.execute("INSERT INTO accounts (id, platform, handle) VALUES (1, 'tiktok', 'page'), (2, 'youtube', 'page')")
    for clip_id, status in ((1, "posted"), (2, "failed"), (3, "held"), (4, "posting"), (5, None)):
        db.execute("INSERT INTO moments (id, channel_id, onset_ts, peak_ts, close_ts, created_at) VALUES (?, 1, 0, 0, 0, 0)", (clip_id,))
        folder = tmp_path / "a" / f"20261117-01000{clip_id}-m{clip_id}"
        db.execute("INSERT INTO clips (id, moment_id, raw_path, out_path, created_at) VALUES (?, ?, ?, ?, 0)",
                   (clip_id, clip_id, str(folder / "raw.ts"), str(folder / "clip.mp4") if clip_id != 3 else None))
        if status:
            db.execute("INSERT INTO posts (clip_id, account_id, mode, status) VALUES (?, 1, 'tap', ?)", (clip_id, status))
    db.execute("INSERT INTO posts (clip_id, account_id, mode, status) VALUES (1, 2, 'tap', 'posted')")  # same clip, second account
    assert db.posted_clip_folders() == {str(tmp_path / "a" / f"20261117-01000{n}-m{n}") for n in (1, 3, 4)}


def test_the_running_program_applies_the_rule_and_survives_a_failure(tmp_path, caplog):
    posted = moment(tmp_path, "example_streamer_three", 3, 1, clip=True)
    unposted = moment(tmp_path, "example_streamer_three", 3, 2, clip=True)
    rejected = moment(tmp_path, "example_streamer_three", 3, 3, clip=False)
    fresh = moment(tmp_path, "example_streamer_three", 0.5, 4, clip=False)
    # Folder names carry the test's fixed date, so place them relative to the real clock instead.
    for folder, days_old in ((posted, 3), (unposted, 3), (rejected, 3), (fresh, 0.5)):
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - days_old * DAY))
        folder.rename(folder.with_name(f"{stamp}-m{folder.name.rsplit('-m', 1)[1]}"))
    posted, unposted, rejected, fresh = sorted((tmp_path / "example_streamer_three").iterdir(), key=lambda p: int(p.name.rsplit("-m", 1)[1]))

    argus = Argus.__new__(Argus)
    argus.cfg = SimpleNamespace(clips_root=tmp_path, keep=KeepCfg())
    argus.db = SimpleNamespace(posted_clip_folders=lambda: {str(posted)})
    with caplog.at_level("INFO"):
        argus._clean_old_footage()
    assert (posted / "raw.ts").exists() and (posted / "clip.mp4").exists()
    assert not (unposted / "raw.ts").exists() and (unposted / "clip.mp4").exists()
    assert not rejected.exists() and fresh.exists()
    assert "deleted old footage: 2 folder(s) or raw file(s)" in caplog.text

    def broken():
        raise RuntimeError("database is locked")

    argus.db = SimpleNamespace(posted_clip_folders=broken)
    argus._clean_old_footage()  # logged, not raised: the janitor carries on
    assert "could not clean up old footage" in caplog.text


def test_the_clear_out_keeps_posted_clips_and_eights_and_takes_the_rest(tmp_path):
    # Clear out clips scored below 8 that are not posted, plus turned-down moments.
    import json

    from argus.config import ChannelCfg
    from argus.events import Moment

    root = tmp_path / "clips"
    db = Database(tmp_path / "a.sqlite3")
    ch = ChannelCfg(login="example_streamer", basis="none")
    channel_id = db.sync_channels([ch])[ch.key]
    db.execute("INSERT INTO accounts (platform, handle, provider, provider_ref) VALUES ('youtube', 'a', 'z', 'r')")

    def made(number, score, *, posted=False, queued=False):
        folder = moment(root, "example_streamer", 0.5, number, clip=True)
        moment_id = db.add_moment(channel_id, Moment("example_streamer", 1, 2, 3, 5.0, 20.0, 4.0, 12))
        clip_id = db.add_clip(moment_id, start_ts=1, end_ts=2, raw_path=str(folder / "raw.ts"))
        db.update_clip(clip_id, state="rendered", out_path=str(folder / "clip.mp4"), review=json.dumps({"score": score}))
        if posted:
            db.execute("INSERT INTO posts (clip_id, account_id, mode, status, posted_at) VALUES (?, 1, 'tap', 'posted', 1)", (clip_id,))
        if queued:
            db.queue_add(clip_id, "youtube")
        return folder, clip_id

    eight, eight_id = made(1, 8)
    posted_seven, posted_id = made(2, 7, posted=True)
    seven, seven_id = made(3, 7, queued=True)
    rejected = moment(root, "example_streamer", 0.5, 4, clip=False)  # turned down before a clip was made
    fresh = moment(root, "example_streamer", 0.01, 5, clip=False)  # still being worked on

    removals = cleanup.below_bar(root, keep=db.folders_to_keep(8), now=NOW)
    assert {r.path for r in removals} == {seven, rejected} and all(r.whole for r in removals)
    assert db.clear_below(8) == (1, 1)
    assert carry_out(removals, root) == (2, sum(r.size for r in removals))
    assert eight.is_dir() and posted_seven.is_dir() and fresh.is_dir() and not seven.exists() and not rejected.exists()
    assert db.clip(seven_id)["state"] == "cleared" and db.clip(seven_id)["review"]  # the row and its score stay
    assert db.clip(eight_id)["state"] == db.clip(posted_id)["state"] == "rendered" and db.queued() == []
    db.close()
