import os
import time

import pytest

from argus.buffer import NAME_FORMAT, Hole, NoFootage, SegmentIndex

SEG = 4.0


def make_segment(folder, start: float, *, length: float = SEG, payload: bytes | None = None):
    """A fake segment: named by its start, modified at its end."""
    name = time.strftime(NAME_FORMAT, time.localtime(start)) + ".ts"
    path = folder / name
    path.write_bytes(payload if payload is not None else name.encode())
    os.utime(path, (start + length, start + length))
    return path


@pytest.fixture
def base():
    # A whole second well in the past, so nothing looks like it is still being written.
    return float(int(time.time()) - 3600)


def test_scan_orders_segments_and_skips_junk(tmp_path, base):
    for i in (2, 0, 1):
        make_segment(tmp_path, base + i * SEG)
    (tmp_path / "notes.txt").write_text("x")
    (tmp_path / "bad-name.ts").write_bytes(b"x")
    (tmp_path / time.strftime(NAME_FORMAT + ".ts", time.localtime(base + 40))).write_bytes(b"")  # empty file
    segments = SegmentIndex(tmp_path).scan(now=base + 600)
    assert [s.start for s in segments] == [base, base + SEG, base + 2 * SEG]
    assert segments[0].end == base + SEG


def test_newest_segment_is_treated_as_open_while_fresh(tmp_path, base):
    for i in range(3):
        make_segment(tmp_path, base + i * SEG)
    index = SegmentIndex(tmp_path)
    just_after = base + 3 * SEG + 1  # the last file was written 1 s ago
    assert len(index.scan(now=just_after)) == 2
    assert len(index.scan(now=just_after, include_open=True)) == 3
    assert len(index.scan(now=base + 600)) == 3  # recorder stopped long ago: everything is closed


def test_cut_joins_the_right_segments(tmp_path, base):
    for i in range(10):
        make_segment(tmp_path, base + i * SEG, payload=f"[{i}]".encode())
    index = SegmentIndex(tmp_path)
    result = index.cut(base + 9, base + 22, tmp_path / "out" / "raw.ts", now=base + 600)
    # 9..22 touches segments 2 (8-12), 3, 4 and 5 (20-24)
    assert result.path.read_bytes() == b"[2][3][4][5]"
    assert (result.start, result.end, result.segments) == (base + 8, base + 24, 4)
    assert result.duration == 16
    assert not (tmp_path / "out" / "raw.ts.part").exists()


def test_cut_refuses_a_gap(tmp_path, base):
    for i in (0, 1, 2, 6, 7, 8):  # segments 3-5 missing: an ad break
        make_segment(tmp_path, base + i * SEG)
    index = SegmentIndex(tmp_path)
    assert index.holes(index.scan(now=base + 600)) == [(base + 3 * SEG, base + 6 * SEG)]
    with pytest.raises(Hole):
        index.cut(base + 4, base + 30, tmp_path / "raw.ts", now=base + 600)
    # Either side of the gap is fine.
    assert index.cut(base + 1, base + 11, tmp_path / "a.ts", now=base + 600).segments == 3
    assert index.cut(base + 25, base + 35, tmp_path / "b.ts", now=base + 600).segments == 3


def test_cut_refuses_time_the_buffer_does_not_cover(tmp_path, base):
    for i in range(5):
        make_segment(tmp_path, base + i * SEG)
    index = SegmentIndex(tmp_path)
    with pytest.raises(NoFootage):  # entirely before the buffer
        index.cut(base - 100, base - 50, tmp_path / "raw.ts", now=base + 600)
    with pytest.raises(NoFootage):  # starts before the buffer does
        index.cut(base - 30, base + 10, tmp_path / "raw.ts", now=base + 600)
    with pytest.raises(NoFootage):  # runs past the end
        index.cut(base + 10, base + 60, tmp_path / "raw.ts", now=base + 600)
    with pytest.raises(NoFootage):  # nothing recorded at all
        SegmentIndex(tmp_path / "empty").cut(base, base + 10, tmp_path / "raw.ts")


def test_clean_removes_only_old_segments(tmp_path, base):
    for i in range(10):
        make_segment(tmp_path, base + i * SEG)
    index = SegmentIndex(tmp_path)
    now = base + 10 * SEG
    assert index.clean(keep_seconds=20, now=now) == 4  # those that ended more than 20 s ago
    assert [s.start for s in index.scan(include_open=True, now=now)] == [base + i * SEG for i in range(4, 10)]


def test_stats(tmp_path, base):
    assert SegmentIndex(tmp_path).stats()["segments"] == 0
    for i in range(3):
        make_segment(tmp_path, base + i * SEG, payload=b"x" * 100)
    stats = SegmentIndex(tmp_path).stats(now=base + 20)
    assert stats == {"segments": 3, "seconds": 12.0, "bytes": 300, "age": 8.0, "holes": 0}
