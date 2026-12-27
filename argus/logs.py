"""Logging: readable lines on the console, JSON lines in a daily file."""

from __future__ import annotations

import json
import logging
import logging.handlers
import re
import sys
import time
from pathlib import Path

_STANDARD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}

# Anything shaped like a key or token is masked before a log line is written anywhere.
# Libraries log request URLs and headers at debug level, and a Telegram bot's URL contains its token.
_SECRET_SHAPES = re.compile(
    r"(?<!\d)\d{8,11}:[A-Za-z0-9_-]{30,}"  # Telegram bot token (in a URL it follows "bot" with no gap)
    r"|\bsk-ant-[A-Za-z0-9_-]{16,}"  # Anthropic
    r"|\bgsk_[A-Za-z0-9]{16,}"  # Groq
    r"|\bsk-[A-Za-z0-9_-]{20,}"  # OpenAI (sk-proj-..., sk-svcacct-..., and the older plain sk-...)
    r"|\b(?:sk|late)_[A-Za-z0-9]{24,}"  # other services' API keys (Zernio's start with late_)
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/-]{16,}=*"  # Authorization headers
)
MASK = "[secret removed]"


def redact(text: str) -> str:
    return _SECRET_SHAPES.sub(MASK, text)


class RedactSecrets(logging.Filter):
    """Masks secrets in every record, whichever library wrote it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True  # a malformed record is the formatter's problem, not ours
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        for key, value in list(record.__dict__.items()):
            if key not in _STANDARD and isinstance(value, str):
                record.__dict__[key] = redact(value)
        return True


class RedactingFormatter(logging.Formatter):
    """Masks the finished line as well. A traceback is added by the formatter, after the filter has run,
    and an error's text can carry the address that was being called."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(self._json(record))  # the mask holds nothing that needs escaping, so the line stays valid JSON

    def _json(self, record: logging.LogRecord) -> str:
        entry = {
            "t": round(record.created, 3),
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
            "level": record.levelname,
            "where": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging(logs_root: Path | None, *, verbose: bool = False) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:  # chat is full of emoji; never let the console encoding crash a log call
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(RedactingFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))
    console.addFilter(RedactSecrets())
    root.addHandler(console)

    if logs_root is not None:
        logs_root.mkdir(parents=True, exist_ok=True)
        file = logging.handlers.TimedRotatingFileHandler(
            logs_root / "argus.jsonl", when="midnight", backupCount=14, encoding="utf-8"
        )
        file.setLevel(logging.DEBUG)
        file.setFormatter(JsonFormatter())
        file.addFilter(RedactSecrets())
        root.addHandler(file)

    # Libraries that chatter at INFO, or whose debug lines carry request URLs and headers.
    # Their debug output is never needed here, and a Telegram request URL contains the bot token.
    for noisy in ("httpx", "httpcore", "httpx2", "httpcore2", "asyncio", "telegram", "anthropic", "groq", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Application").setLevel(logging.INFO)  # its start and stop lines are useful
