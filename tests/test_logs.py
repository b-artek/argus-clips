import json
import logging

from argus.logs import MASK, redact, setup_logging

# Made-up values with the same shapes as real keys.
FAKE_TELEGRAM = "1234567890:" + "A" * 35
FAKE_ANTHROPIC = "sk-ant-api03-" + "b" * 40
FAKE_GROQ = "gsk_" + "c" * 40


def test_redact_masks_key_shapes_and_leaves_ordinary_text():
    assert redact(f"Set Bot API URL: https://api.telegram.org/bot{FAKE_TELEGRAM}") == (
        f"Set Bot API URL: https://api.telegram.org/bot{MASK}")
    assert FAKE_ANTHROPIC not in redact(f"x-api-key: {FAKE_ANTHROPIC}")
    assert FAKE_GROQ not in redact(f"Authorization: Bearer {FAKE_GROQ}")
    assert "abcdefghijklmnopqrstuvwxyz" not in redact("authorization: bearer abcdefghijklmnopqrstuvwxyz")
    plain = "dodger: clip 12 ready 35s after the moment on screen at 16:00:44, 26.5 MB"
    assert redact(plain) == plain
    assert redact("moment 1794833243 on channel 12:47:23") == "moment 1794833243 on channel 12:47:23"


def test_no_secret_reaches_the_log_file_or_the_console(tmp_path, capsys):
    setup_logging(tmp_path, verbose=True)
    try:
        log = logging.getLogger("telegram.request")
        log.setLevel(logging.DEBUG)  # even if a library's debug logging is switched back on
        log.debug("Set Bot API URL: https://api.telegram.org/bot%s", FAKE_TELEGRAM)
        logging.getLogger("argus.test").info("calling with key %s", FAKE_ANTHROPIC, extra={"header": f"Bearer {FAKE_GROQ}"})
        for handler in logging.getLogger().handlers:
            handler.flush()
        written = (tmp_path / "argus.jsonl").read_text(encoding="utf-8")
        shown = capsys.readouterr().out
        for secret in (FAKE_TELEGRAM, FAKE_ANTHROPIC, FAKE_GROQ):
            assert secret not in written and secret not in shown
        assert MASK in written
        entries = [json.loads(line) for line in written.splitlines()]
        assert entries[-1]["header"] == MASK
    finally:
        logging.getLogger("telegram.request").setLevel(logging.NOTSET)
        for handler in list(logging.getLogger().handlers):
            handler.close()
            logging.getLogger().removeHandler(handler)


def test_a_secret_inside_an_error_traceback_is_masked_too(tmp_path, capsys):
    setup_logging(tmp_path)
    try:
        try:
            raise RuntimeError(f"request to https://api.telegram.org/bot{FAKE_TELEGRAM}/getUpdates failed")
        except RuntimeError:
            logging.getLogger("argus.test").exception("checking for messages failed")
        for handler in logging.getLogger().handlers:
            handler.flush()
        written = (tmp_path / "argus.jsonl").read_text(encoding="utf-8")
        shown = capsys.readouterr().out
        assert FAKE_TELEGRAM not in written and FAKE_TELEGRAM not in shown
        assert MASK in written and MASK in shown
        entry = json.loads(written.splitlines()[-1])  # still one valid JSON line
        assert entry["error"].startswith("Traceback") and MASK in entry["error"]
    finally:
        for handler in list(logging.getLogger().handlers):
            handler.close()
            logging.getLogger().removeHandler(handler)


def test_library_debug_logging_is_off_by_default(tmp_path):
    setup_logging(tmp_path)
    try:
        assert not logging.getLogger("telegram.request").isEnabledFor(logging.DEBUG)
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
        assert logging.getLogger("telegram.ext.Application").isEnabledFor(logging.INFO)
    finally:
        for handler in list(logging.getLogger().handlers):
            handler.close()
            logging.getLogger().removeHandler(handler)
