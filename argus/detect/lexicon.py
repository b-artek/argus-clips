"""How much one chat message counts towards a spike.

A normal message counts 1. A hype reaction (laughing, shock, emotes, shouting)
counts 1.5. Someone asking for a clip counts 3. Commands count nothing.
"""

from __future__ import annotations

import re

MAX_WEIGHT = 3.0

# Accounts that post automatically. Their messages never count and are not logged.
BOTS = frozenset({
    "nightbot", "streamelements", "moobot", "fossabot", "streamlabs", "soundalerts", "wizebot",
    "botrixoficial", "kofistreambot", "sery_bot", "pokemoncommunitygame", "own3d", "commanderroot",
    "tangiabot", "frostytoolsdotcom", "blerp", "dixperbro", "songlistbot", "creatisbot", "lumiastream",
})

_HYPE_WORDS = frozenset({
    "KEKW", "KEKL", "OMEGALUL", "LULW", "PEPELAUGH", "ICANT", "XDD", "XD", "LOLW", "WAJAJA",
    "POG", "POGGERS", "POGCHAMP", "POGU", "POGGIES", "PAUSECHAMP", "LETSGO", "SHEESH", "GIGACHAD",
    "MONKAS", "MONKAW", "D:", "HUH", "HUHH", "AINTNOWAY", "NOWAY", "NOWAYING", "CAUGHT", "AWARE",
    "SADGE", "DESPAIR", "COPIUM", "RIP", "F", "GG", "GGS", "EZ", "CLAP", "CINEMA", "PEAK", "BASED",
    "WTF", "OMG", "HOLY", "INSANE", "CRAZY",
})

_HYPE_SHAPES = tuple(re.compile(p) for p in (
    r"W+", r"L+",  # W / WWWW / L / LLL
    r"A?(?:HA){2,}H?", r"LO+L+", r"LMF?A+O+", r"LU+L+", r"(?:JA){2,}J?", r"K{4,}",  # laughing
    r"NO{3,}", r"NA+H{2,}", r"BRU+H+", r"BRO{2,}", r"YO{2,}", r"O{3,}", r"A{3,}",  # shock, drawn out
    r"WHA{2,}T+", r"WHAT{2,}",
    r"WTF+", r"OMG+", r"HOLY+", r"DAMN+", r"SHEE+SH+", r"LETSGO+", r"POG+", r"GO{3,}",
))
# Ordinary words that are a reaction only when they are nearly the whole message ("bro what").
_SHORT_REACTIONS = frozenset({"WHAT", "BRO", "NAH", "YO", "DUDE", "HOW", "WOW", "OH", "BRUH"})
_SHORT_TOKENS = 3
_HYPE_PHRASES = re.compile(r"\bno way\b|\blet'?s go+\b|\bwhat the\b|\boh my\b", re.IGNORECASE)
# Japanese chat laughs with a run of w's or the "grass" character, usually stuck to the end of the message.
_HYPE_SUFFIX = re.compile(r"(?:[wｗWＷ]{2,}|草+)$")
_HYPE_PUNCT = re.compile(r"[?!]+")
_HYPE_EMOJI = re.compile("[\U0001F480\U0001F62D\U0001F602\U0001F923\U0001F525\U0001F631\U0001F92F\U0001F633]")
_CLIP = re.compile(r"\bclip(?:ped|s)?\b", re.IGNORECASE)
_STRIP = ".,;:\"'()[]{}*~"


def is_hype(text: str, emotes: int = 0) -> bool:
    if emotes > 0 or _HYPE_EMOJI.search(text) or _HYPE_PHRASES.search(text):
        return True
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 5 and sum(c.isupper() for c in letters) >= 0.8 * len(letters):
        return True  # shouting
    tokens = text.split()
    short = len(tokens) <= _SHORT_TOKENS
    for raw in tokens:
        if _HYPE_PUNCT.fullmatch(raw) or _HYPE_SUFFIX.search(raw):
            return True  # a bare "?" or "!!!", or trailing laughter
        token = raw.strip(_STRIP).upper()
        if not token:
            continue
        if token in _HYPE_WORDS:
            return True
        bare = token.rstrip("?!")
        if not bare:
            continue
        if bare in _HYPE_WORDS or (short and bare in _SHORT_REACTIONS):
            return True
        if any(shape.fullmatch(bare) for shape in _HYPE_SHAPES):
            return True
    return False


def wants_clip(text: str) -> bool:
    return bool(_CLIP.search(text))


def message_weight(text: str, emotes: int = 0) -> float:
    text = text.strip()
    if not text or text.startswith("!"):
        return 0.0  # empty, or a bot command
    weight = 1.0
    if is_hype(text, emotes):
        weight += 0.5
    if wants_clip(text):
        weight += 2.0
    return min(MAX_WEIGHT, weight)


def normalise(text: str) -> str:
    """For spotting one person repeating themselves."""
    return " ".join(text.lower().split())
