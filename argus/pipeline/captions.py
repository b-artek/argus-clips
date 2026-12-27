"""Everything written on a finished clip, as one ASS subtitle file that ffmpeg burns in.

- Word-by-word captions: a few words on screen at a time, the spoken word highlighted.
- The hook title, the streamer's handle, and an ad-disclosure line where a campaign needs one.

Positions follow the lessons from earlier Reels: keep text between y 260 and
y 1440 and left of x 920 (apps cover the rest), and never smaller than 40 px.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

WIDTH, HEIGHT = 1080, 1920
FONT = "Montserrat ExtraBold"
HIGHLIGHT = "&H0000E5FF&"  # ASS colours are blue-green-red: this is a warm yellow

CHUNK_WORDS = 3
CHUNK_CHARS = 18
CHUNK_GAP = 0.5  # a pause this long starts a new group
LAST_WORD_MAX = 0.9  # speech-to-text stretches the last word of a sentence to the next pause
TITLE_LINE_CHARS = 22
TITLE_MAX_LINES = 3


@dataclass(frozen=True, slots=True)
class Word:
    start: float  # seconds from the start of the raw clip
    end: float
    text: str


@dataclass(frozen=True, slots=True)
class Geometry:
    """Where text goes for one layout."""

    title_y: int
    caption_y: int
    handle_gap: int = 46  # below the title box


# stack: facecam panel on top (0-640), gameplay below. The title sits on the seam.
# blur: gameplay band in the middle (555-1365) over a blurred fill. The title sits above the band.
# wide: the camera is the whole picture, shown whole (656-1264 for a 16:9 stream) over a blurred
#       fill. The title sits above it and the captions below it, so no text covers the picture.
LAYOUTS = {
    "stack": Geometry(title_y=640, caption_y=1290),
    "blur": Geometry(title_y=430, caption_y=1250),
    "wide": Geometry(title_y=470, caption_y=1350),
}


# Strong swearing is starred out in the captions ("F***ING"): spelled-out swearing in on-screen
# text costs reach on short-form platforms. The audio is untouched.
# The first three also match inside longer words ("bullshit", "motherfucker"); the rest only at the
# start of a word, so that place names and ordinary words are left alone.
_SWEARS = re.compile(r"(f)uck|(s)hit(?!ake)|(b)itch|\b(c)unt|\b(c)ock(?=s?\b|suck)|\b(p)ussy|\b(d)ickhead|\b(a)sshole",
                     re.IGNORECASE)
# Slurs are removed whole. The review also flags them, which stops the clip posting by itself.
_SLURS = re.compile(r"\b(?:n[i1]gg(?:a|er)s?|f[a4]gg?(?:ot)?s?|retard(?:ed|s)?|tr[a4]nn(?:y|ies))\b", re.IGNORECASE)


def soften(text: str) -> str:
    """Caption text with strong swearing starred out and slurs removed."""
    text = _SLURS.sub("***", text)
    return _SWEARS.sub(lambda m: next(g for g in m.groups() if g) + "***", text)


def ass_time(seconds: float) -> str:
    cs = max(0, round(seconds * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def clean(text: str) -> str:
    """Text safe to put in an ASS line: no override braces, backslashes or line breaks."""
    return " ".join(text.replace("{", "(").replace("}", ")").replace("\\", "/").split())


def wrap(text: str, line_chars: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        if current and len(current) + 1 + len(word) > line_chars:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,;: ") + "..."
    return lines


def group_words(words: list[Word]) -> list[list[Word]]:
    """Split the transcript into the small groups shown together."""
    groups: list[list[Word]] = []
    current: list[Word] = []
    for word in words:
        if current:
            chars = sum(len(w.text) for w in current) + len(current) + len(word.text)
            pause = word.start - current[-1].end
            ended = current[-1].text.rstrip().endswith((".", "!", "?"))
            if len(current) >= CHUNK_WORDS or chars > CHUNK_CHARS or pause >= CHUNK_GAP or ended:
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)
    return groups


def caption_events(words: list[Word], clip_in: float, clip_out: float, y: int) -> list[str]:
    """One subtitle line per spoken word, showing its group with that word highlighted."""
    kept = [
        Word(w.start - clip_in, w.end - clip_in, soften(clean(w.text)).upper())
        for w in words
        if w.start >= clip_in - 0.05 and w.start < clip_out - 0.1 and clean(w.text)
    ]
    duration = clip_out - clip_in
    groups = group_words(kept)
    events: list[str] = []
    for gi, group in enumerate(groups):
        group_end = min(group[-1].end, group[-1].start + LAST_WORD_MAX) + 0.12
        if gi + 1 < len(groups):
            group_end = min(group_end, groups[gi + 1][0].start)
        group_end = min(group_end, duration)
        for wi, word in enumerate(group):
            start = max(0.0, word.start)
            end = group[wi + 1].start if wi + 1 < len(group) else group_end
            if end - start < 0.04:
                continue
            parts = [
                f"{{\\c{HIGHLIGHT}\\fscx108\\fscy108}}{w.text}{{\\r}}" if i == wi else w.text
                for i, w in enumerate(group)
            ]
            events.append(
                f"Dialogue: 2,{ass_time(start)},{ass_time(end)},Cap,,0,0,0,,{{\\pos({WIDTH // 2},{y})}}{' '.join(parts)}"
            )
    return events


def credit_y(layout: str, title: str = "") -> int:
    """How far down the frame the credit line sits: just under the title box, however many lines that has.
    A campaign's banner graphic goes at the same place when it has one."""
    geo = LAYOUTS[layout]
    lines = wrap(clean(title), TITLE_LINE_CHARS, TITLE_MAX_LINES) if title else []
    return geo.title_y + (len(lines) * 36 + 14 if lines else 0) + geo.handle_gap


def build_ass(*, words: list[Word], clip_in: float, clip_out: float, layout: str,
              title: str = "", handle: str = "", disclosure: str = "") -> str:
    geo = LAYOUTS[layout]
    duration = clip_out - clip_in
    end = ass_time(duration)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{FONT},86,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,0,0,0,0,100,100,0,0,1,7,3,5,40,40,40,1
Style: Title,{FONT},60,&H00FFFFFF,&H00FFFFFF,&H00101010,&H00101010,0,0,0,0,100,100,0,0,3,14,0,5,40,40,40,1
Style: Handle,{FONT},40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,0,0,0,0,100,100,0,0,1,4,2,5,40,40,40,1
Style: Disc,{FONT},40,&H00FFFFFF,&H00FFFFFF,&H50000000,&H50000000,0,0,0,0,100,100,0,0,3,8,0,7,40,40,40,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    title_lines = wrap(clean(title), TITLE_LINE_CHARS, TITLE_MAX_LINES) if title else []
    if title_lines:
        events.append(
            f"Dialogue: 1,0:00:00.00,{end},Title,,0,0,0,,{{\\pos({WIDTH // 2},{geo.title_y})}}" + "\\N".join(title_lines)
        )
    if handle:
        below = credit_y(layout, title)
        events.append(f"Dialogue: 1,0:00:00.00,{end},Handle,,0,0,0,,{{\\pos({WIDTH // 2},{below})}}{clean(handle)}")
    if disclosure:
        events.append(f"Dialogue: 3,0:00:00.00,{end},Disc,,0,0,0,,{{\\pos(48,276)}}{clean(disclosure)}")
    events.extend(caption_events(words, clip_in, clip_out, geo.caption_y))
    return header + "\n".join(events) + "\n"


def write_ass(path: Path, **kwargs) -> Path:
    path.write_text(build_ass(**kwargs), encoding="utf-8")
    return path
