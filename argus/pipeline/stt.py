"""Speech to text with word timings.

Groq's hosted Whisper is used on both the PC and the server: it is about 200
times faster than real time and costs roughly $0.0005 a clip, and it keeps the
server free of a graphics card. Everything else only sees the Transcriber
interface, so a local model can be swapped in later.

Groq's free plan gives 8 hours of audio a day. When it says no, OpenAI's hosted
Whisper takes over if there is a key for it (`FallbackTranscriber`): the same
model family, paid by the minute.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .captions import Word

log = logging.getLogger(__name__)

GROQ_MODEL = "whisper-large-v3-turbo"
GROQ_USD_PER_HOUR = 0.04
GROQ_MIN_BILLED_S = 10.0

OPENAI_URL = "https://api.openai.com/v1/audio/transcriptions"
OPENAI_MODEL = "whisper-1"  # the OpenAI model that returns word timings (verbose_json with timestamp_granularities)
# OpenAI's price for whisper-1 as long known, per minute of audio. Its pricing page would not load on
# when this was written, so the figure Argus reports is an estimate: OpenAI's own usage
# page is the authority.
OPENAI_USD_PER_MINUTE = 0.006
# After Groq says its allowance is used up it is left alone this long, so each clip does not first
# wait on a request that is going to be refused.
PRIMARY_REST_S = 15 * 60.0


class TranscriptionError(Exception):
    """A speech-to-text service answered, but not with a transcript."""


@dataclass(frozen=True, slots=True)
class Transcript:
    words: tuple[Word, ...]
    text: str
    language: str
    cost_usd: float = 0.0

    def lines(self, *, gap: float = 0.8) -> list[str]:
        """The transcript as timed lines, for the reviewer: "[12.4-15.0] he drove off the bridge"."""
        lines: list[str] = []
        current: list[Word] = []
        for word in self.words:
            if current and (word.start - current[-1].end >= gap or len(current) >= 14):
                lines.append(_line(current))
                current = []
            current.append(word)
        if current:
            lines.append(_line(current))
        return lines


def _line(words: list[Word]) -> str:
    return f"[{words[0].start:.1f}-{words[-1].end:.1f}] " + " ".join(w.text for w in words)


class Transcriber(Protocol):
    def transcribe(self, audio: Path, *, language: str = "en", duration: float = 0.0) -> Transcript: ...


def words_from_response(data: dict) -> tuple[Word, ...]:
    """Pull word timings out of a verbose_json response, dropping anything malformed."""
    words = []
    for item in data.get("words") or []:
        try:
            text = str(item["word"]).strip()
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if text and end >= start >= 0:
            words.append(Word(start, max(end, start + 0.05), text))
    words.sort(key=lambda w: w.start)
    return fix_stretched(words)


def longest_plausible(text: str) -> float:
    """About how long a word can take to say: "Oh," half a second, a long word a second and a half."""
    return min(1.5, 0.3 + 0.07 * len(text))


def fix_stretched(words: list[Word]) -> tuple[Word, ...]:
    """Pull in words that speech-to-text has stretched across silence.

    Whisper pads the first word after a silence backwards over the silence, and the
    last word before a silence forwards over it. Seen on a real clip: "Oh," given 22
    seconds because nothing was said before it. A word that ends a sentence, or is
    followed by a pause, keeps its start; any other keeps its end, next to the word after it.
    """
    fixed: list[Word] = []
    for i, word in enumerate(words):
        limit = longest_plausible(word.text)
        if word.end - word.start > limit:
            ends_sentence = word.text.rstrip().endswith((".", "!", "?"))
            runs_into_next = not ends_sentence and i + 1 < len(words) and words[i + 1].start - word.end < 0.3
            if runs_into_next:
                word = Word(word.end - limit, word.end, word.text)
            else:
                word = Word(word.start, word.start + limit, word.text)
        fixed.append(word)
    return tuple(fixed)


class GroqTranscriber:
    def __init__(self, api_key: str | None = None, *, timeout: float = 45.0):
        from groq import Groq  # imported here so the rest of Argus runs without the key

        self.client = Groq(api_key=api_key, timeout=timeout, max_retries=2)

    def transcribe(self, audio: Path, *, language: str = "en", duration: float = 0.0) -> Transcript:
        options = dict(
            model=GROQ_MODEL,
            response_format="verbose_json",
            timestamp_granularities=["word"],
            temperature=0.0,
        )
        if language and language != "auto":
            options["language"] = language
        with open(audio, "rb") as f:
            response = self.client.audio.transcriptions.create(file=(audio.name, f.read()), **options)
        data = response.to_dict() if hasattr(response, "to_dict") else dict(response)
        words = words_from_response(data)
        cost = max(duration, GROQ_MIN_BILLED_S) / 3600 * GROQ_USD_PER_HOUR
        return Transcript(words=words, text=str(data.get("text", "")).strip(),
                          language=str(data.get("language", language)), cost_usd=round(cost, 6))


class OpenAITranscriber:
    """OpenAI's hosted Whisper. Groq's API is a copy of this one, so the answer has the same shape.

    `on_use` is told how many seconds of audio each request was billed for, so the cost can be shown.
    """

    def __init__(self, api_key: str, *, timeout: float = 90.0, client=None, on_use: Callable[[float], None] | None = None):
        import httpx  # imported here so the rest of Argus runs without it being used

        if not api_key:
            raise TranscriptionError("OPENAI_API_KEY is empty")
        self._auth = {"Authorization": f"Bearer {api_key}"}
        self._client = client or httpx.Client(timeout=timeout)
        self._on_use = on_use

    def transcribe(self, audio: Path, *, language: str = "en", duration: float = 0.0) -> Transcript:
        fields = {"model": OPENAI_MODEL, "response_format": "verbose_json", "timestamp_granularities[]": "word",
                  "temperature": "0"}
        if language and language != "auto":
            fields["language"] = language
        response = self._client.post(OPENAI_URL, headers=self._auth, data=fields,
                                     files={"file": (audio.name, audio.read_bytes(), "audio/flac")})
        if response.status_code != 200:
            # Only OpenAI's short code is kept (insufficient_quota, invalid_api_key...). Its longer
            # message can quote part of the key back.
            try:
                code = str((response.json().get("error") or {}).get("code") or "")
            except ValueError:
                code = ""
            raise TranscriptionError(f"OpenAI answered with HTTP {response.status_code}" + (f" ({code})" if code else ""))
        data = response.json()
        billed = float(data.get("duration") or duration or 0.0)
        if self._on_use is not None:
            self._on_use(billed)
        return Transcript(words=words_from_response(data), text=str(data.get("text", "")).strip(),
                          language=str(data.get("language", language)),
                          cost_usd=round(billed / 60 * OPENAI_USD_PER_MINUTE, 6))


def out_of_allowance(error: BaseException) -> bool:
    """True when a service refused because its rate or daily allowance is used up (HTTP 429)."""
    return getattr(error, "status_code", None) == 429


class FallbackTranscriber:
    """The usual service first; the paid one when the usual one refuses or cannot be reached.

    `backup` is called when a backup is first needed and returns a transcriber, or None if there is
    no key for one. It is asked again each time until it gives one, so a key added to .env while
    Argus is running is picked up without a restart.
    """

    def __init__(self, primary: Transcriber, backup: Callable[[], Transcriber | None], *,
                 clock: Callable[[], float] = time.time):
        self.primary = primary
        self._make_backup = backup
        self._backup: Transcriber | None = None
        self._clock = clock
        self._primary_rests_until = 0.0

    def transcribe(self, audio: Path, *, language: str = "en", duration: float = 0.0) -> Transcript:
        failure: Exception | None = None
        if self._clock() >= self._primary_rests_until:
            try:
                return self.primary.transcribe(audio, language=language, duration=duration)
            except Exception as e:
                failure = e
                if out_of_allowance(e):
                    self._primary_rests_until = self._clock() + PRIMARY_REST_S
                    log.warning("transcription: the usual service says its allowance is used up; "
                                "leaving it alone for %d minutes", PRIMARY_REST_S // 60)
        if self._backup is None:
            self._backup = self._make_backup()
        if self._backup is None:
            if failure is not None:
                raise failure
            raise TranscriptionError("the usual transcription service is out of allowance and there is no "
                                     "OPENAI_API_KEY in .env for the paid fallback")
        return self._backup.transcribe(audio, language=language, duration=duration)
