"""The check that runs before a restart: could a fresh copy of Argus start on this machine right now?"""

from types import SimpleNamespace

from argus import __main__ as cli

CFG = SimpleNamespace(tools=SimpleNamespace(ffmpeg="ffmpeg.exe", streamlink=("streamlink.exe",)))


def tool(returncode=0, stderr=b""):
    return lambda command, **kwargs: SimpleNamespace(returncode=returncode, stderr=stderr)


def test_nothing_to_report_when_everything_loads(monkeypatch):
    monkeypatch.setattr(cli, "PROGRAM_PARTS", ("json", "sqlite3"))
    monkeypatch.setattr(cli.subprocess, "run", tool())
    assert cli._what_will_not_load(CFG) == []


def test_a_part_that_does_not_load_is_named(monkeypatch):
    monkeypatch.setattr(cli, "PROGRAM_PARTS", ("json", "argus_no_such_part"))
    monkeypatch.setattr(cli.subprocess, "run", tool())
    (problem,) = cli._what_will_not_load(CFG)
    assert problem.startswith("argus_no_such_part does not load: ModuleNotFoundError")


def test_a_file_blocked_by_windows_is_explained(monkeypatch):
    # The words Windows gives when it blocks one of numpy's files.
    def blocked(name):
        raise ImportError("DLL load failed while importing _mt19937: An Application Control policy has blocked this file.")

    monkeypatch.setattr(cli, "PROGRAM_PARTS", ("numpy",))
    monkeypatch.setattr(cli.importlib, "import_module", blocked)
    monkeypatch.setattr(cli.subprocess, "run", tool())
    (problem,) = cli._what_will_not_load(CFG)
    assert "numpy does not load" in problem and "Smart App Control is blocking a file Argus needs" in problem


def test_the_recorders_own_path_is_checked_and_its_block_is_recognised(monkeypatch):
    # Windows blocked a file streamlink needs to open a stream. `streamlink --version`
    # still worked, so only loading the Twitch plugin shows it. The error names a code, not the policy.
    assert "streamlink.plugins.twitch" in cli.PROGRAM_PARTS

    def blocked(name):
        raise OSError("Cannot load native module 'Crypto.Util._strxor': Not found '_strxor.cp312-win_amd64.pyd', "
                      "Cannot load '_strxor.pyd': cannot load library 'C:\\x\\_strxor.pyd': error 0x11c7")

    monkeypatch.setattr(cli, "PROGRAM_PARTS", ("streamlink.plugins.twitch",))
    monkeypatch.setattr(cli.importlib, "import_module", blocked)
    monkeypatch.setattr(cli.subprocess, "run", tool())
    (problem,) = cli._what_will_not_load(CFG)
    assert problem.startswith("streamlink.plugins.twitch does not load")
    assert "Smart App Control is blocking a file Argus needs" in problem


def test_a_tool_that_does_not_start_is_reported(monkeypatch):
    monkeypatch.setattr(cli, "PROGRAM_PARTS", ())
    monkeypatch.setattr(cli.subprocess, "run", tool(returncode=1, stderr=b"first line\nthis program is blocked"))
    problems = cli._what_will_not_load(CFG)
    assert problems == ["ffmpeg does not start: this program is blocked", "streamlink does not start: this program is blocked"]

    def missing(command, **kwargs):
        raise FileNotFoundError(2, "No such file", command[0])

    monkeypatch.setattr(cli.subprocess, "run", missing)
    assert all("does not start: FileNotFoundError" in p for p in cli._what_will_not_load(CFG))
