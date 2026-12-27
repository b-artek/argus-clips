import pytest

from argus.config import ConfigError, load_config, load_env, secret
from argus.db import Database
from argus.events import Moment


def write(tmp_path, text: str):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_and_channels(tmp_path):
    cfg = load_config(write(tmp_path, """
[paths]
data_root = "D:/somewhere"

[detector]
z_trigger = 5.5

[[channels]]
login = "@SomeStreamer"
basis = "campaign"
campaign = "Launch week"
auto_post = true

[[channels]]
login = "other"
enabled = false
"""), resolve_tools=False)
    assert str(cfg.data_root).replace("\\", "/") == "D:/somewhere"
    assert cfg.detector.z_trigger == 5.5
    assert cfg.detector.window_s == 10  # untouched settings keep their defaults
    assert [c.login for c in cfg.channels] == ["somestreamer", "other"]
    assert [c.login for c in cfg.enabled_channels()] == ["somestreamer"]
    assert cfg.channels[0].auto_post and cfg.channels[1].basis == "none"
    assert cfg.posting.daily_cap == 8  # the usual limit on what an account posts by itself in a day
    assert cfg.posting.min_gap_minutes == 20 and not cfg.review.cutscene_reactions_post and cfg.review.launch_note == ""
    launch = load_config(write(tmp_path, "[posting]\ndaily_cap = 25\nmin_gap_minutes = 10\n"), resolve_tools=False)
    assert launch.posting.daily_cap == 25 and launch.posting.min_gap_minutes == 10


@pytest.mark.parametrize("text, expected", [
    ("[detector]\nz_triger = 5\n", "unknown setting"),
    ("[postin]\nx = 1\n", "unknown section"),
    ("[posting]\ndaily_cap = 0\n", "whole number, 1 or more"),
    ("[posting]\ndaily_cap = 12.5\n", "whole number, 1 or more"),
    ("[posting]\ndaily_limit = 25\n", "unknown setting"),
    ("[posting]\nmin_gap_minutes = 0\n", "number of minutes, 1 or more"),
    ("[[channels]]\nhandle = 'x'\n", "login is required"),
    ("[[channels]]\nlogin = 'a'\nbasis = 'maybe'\n", "basis must be one of"),
    ("[[channels]]\nlogin = 'a'\nplatform = 'kick'\n", "not supported yet"),
    ("[[channels]]\nlogin = 'a'\n[[channels]]\nlogin = 'A'\n", "listed twice"),
    ("[detector\n", "not valid TOML"),
])
def test_mistakes_are_rejected_with_a_clear_message(tmp_path, text, expected):
    with pytest.raises(ConfigError, match=expected):
        load_config(write(tmp_path, text), resolve_tools=False)


def test_env_file_fills_missing_secrets_only(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# comment\nARGUS_TEST_A=from-file\nARGUS_TEST_B=\nARGUS_TEST_C = 'quoted'\n", encoding="utf-8")
    monkeypatch.setenv("ARGUS_TEST_A", "already-set")
    monkeypatch.delenv("ARGUS_TEST_B", raising=False)
    monkeypatch.delenv("ARGUS_TEST_C", raising=False)
    load_env(env)
    assert secret("ARGUS_TEST_A") == "already-set"
    assert secret("ARGUS_TEST_B") is None  # an empty value counts as not filled in
    assert secret("ARGUS_TEST_C") == "quoted"
    monkeypatch.delenv("ARGUS_TEST_C", raising=False)


def test_database_mirrors_the_allowlist(tmp_path):
    cfg = load_config(write(tmp_path, """
[[channels]]
login = "one"
basis = "campaign"
campaign = "Launch week"
auto_post = true

[[channels]]
login = "two"
"""), resolve_tools=False)
    db = Database(tmp_path / "argus.sqlite3")
    ids = db.sync_channels(cfg.channels)
    assert set(ids) == {"twitch:one", "twitch:two"}
    rows = {r["login"]: r for r in db.query("SELECT * FROM channels")}
    assert rows["one"]["basis"] == "campaign" and rows["one"]["auto_post"] == 1
    assert db.query("SELECT name FROM campaigns")[0]["name"] == "Launch week"

    # A channel removed from the file is disabled, not deleted, and keeps its id.
    again = db.sync_channels(cfg.channels[:1])
    assert again["twitch:one"] == ids["twitch:one"]
    rows = {r["login"]: r for r in db.query("SELECT * FROM channels")}
    assert rows["one"]["enabled"] == 1 and rows["two"]["enabled"] == 0

    moment = Moment("one", 100.0, 104.0, 110.0, z_peak=7.5, score_peak=40.0, baseline=4.0,
                    unique_chatters=33, chat_sample=("LMAO", "clip it"))
    moment_id = db.add_moment(ids["twitch:one"], moment)
    db.add_clip(moment_id, start_ts=80.0, end_ts=112.0, raw_path="raw.ts", timings={"x": 1})
    db.set_moment_status(moment_id, "cut")
    found = db.moments_since(0)
    assert len(found) == 1 and found[0]["login"] == "one" and found[0]["status"] == "cut"
    db.close()

    # Opening it again runs no migration twice.
    Database(tmp_path / "argus.sqlite3").close()
