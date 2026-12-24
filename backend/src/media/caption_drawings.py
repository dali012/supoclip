"""Shapes drawn into the caption file itself: colour emoji and the title card.

libass has no colour glyphs, so an emoji in a caption line is an empty box or a grey outline. Here an emoji is a
stack of flat vector layers (``caption_assets/emoji_drawings.json``, built from Twemoji by
``scripts/captions/build_emoji_drawings.py``), one drawing event per colour, which every libass draws the same.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence

EMOJI_DRAWINGS_PATH = Path(__file__).resolve().parent.parent / "caption_assets" / "emoji_drawings.json"
# ``\p5``: drawing coordinates are divided by 2^4.
_EMOJI_SCALE_TAG, _EMOJI_DIVISOR = 5, 16

# Said in every other sentence, or with many meanings: a picture for them is noise ("you" 👉, "top" ⬆️).
WEAK_EMOJI_WORDS = frozenset({
    "you", "top", "key", "run", "running", "now", "first", "light", "read", "hard", "level", "cool", "today", "day",
    "days", "time", "work", "working", "build", "building", "people", "think", "thinking", "thought", "best",
    "minute", "minutes", "hour", "hours", "year", "years", "result", "results", "everyone", "everybody",
    "create", "creating", "answer", "question", "world", "scale", "save", "free", "remember", "stop", "win", "won",
})


@lru_cache(maxsize=1)
def _emoji_drawings() -> Dict[str, Any]:
    try:
        return json.loads(EMOJI_DRAWINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"size": 1, "emoji": {}}


def emoji_drawable(emoji: str) -> bool:
    return emoji in _emoji_drawings()["emoji"]


def emoji_events(emoji: str, x: int, y: int, size_px: int, start: str, end: str, layer: int = 2) -> List[str]:
    """Dialogue lines drawing ``emoji`` ``size_px`` wide, centred on (x, y), with a short pop as it appears."""
    data = _emoji_drawings()
    canvas = data["size"]
    full = size_px * _EMOJI_DIVISOR / canvas * 100
    small = full * 0.6
    events = []
    for index, (color, opacity, path) in enumerate(data["emoji"].get(emoji, ())):
        color = color.lstrip("#")
        tags = (
            f"\\an5\\pos({x},{y})\\bord0\\shad0\\blur0\\1c&H{color[4:6]}{color[2:4]}{color[0:2]}&\\1a&H{round((1 - opacity) * 255):02X}&"
            f"\\fscx{small:.2f}\\fscy{small:.2f}\\t(0,110,\\fscx{full:.2f}\\fscy{full:.2f})\\p{_EMOJI_SCALE_TAG}"
        )
        # The two corner points give every layer the whole canvas as its box, so the layers stay registered.
        events.append(
            f"Dialogue: {layer + index},{start},{end},Default,,0,0,0,,{{{tags}}}m 0 0 m {canvas} {canvas} {path}")
    return events


def rounded_rect(width: int, height: int, radius: int) -> str:
    """ASS drawing (``\\p1``) of a rounded rectangle with its top left corner at 0,0."""
    r = max(0, min(radius, width // 2, height // 2))
    k = round(r * 0.4477)       # distance of a quarter circle's control points from the corner
    w, h = width, height
    return (
        f"m {r} 0 l {w - r} 0 b {w - k} 0 {w} {k} {w} {r} l {w} {h - r} b {w} {h - k} {w - k} {h} {w - r} {h} "
        f"l {r} {h} b {k} {h} 0 {h - k} 0 {h - r} l 0 {r} b 0 {k} {k} 0 {r} 0"
    )


# The title card, in fractions of the frame's width.
CARD_FONT_FRAC = 0.092          # libass font size: the capitals come out at 0.57 of it
CARD_MAX_WIDTH_FRAC = 0.86
CARD_PAD_X_FRAC = 0.03
CARD_PAD_Y_FRAC = 0.02
CARD_RADIUS_FRAC = 0.022
CARD_MAX_LINES = 3
CARD_SMALLEST_TWO_LINES = 0.72  # two lines may shrink this far before a third one is used
CARD_LINE_HEIGHT = 0.78         # of the font size


class TitleCard(NamedTuple):
    lines: List[str]
    font_px: int
    width: int
    height: int
    radius: int


def _balanced(words: Sequence[str], count: int, measure: Callable[[str], float]) -> List[str]:
    """``words`` on ``count`` lines, the widest as narrow as it gets."""
    if count <= 1 or len(words) < count:
        return [" ".join(words)]
    options = [
        [" ".join(words[:cut]), *_balanced(words[cut:], count - 1, measure)]
        for cut in range(1, len(words) - count + 2)
    ]
    return min(options, key=lambda lines: max(measure(line) for line in lines))


def layout_title_card(
    text: str, video_width: int, measurer: Callable[[int], Callable[[str], float]], scale: float = 1.0
) -> TitleCard:
    """The card for a title: as few lines as fit at the full size, three at most, then a smaller font."""
    font_px = max(24, round(video_width * CARD_FONT_FRAC))
    pad_x, pad_y = round(video_width * CARD_PAD_X_FRAC), round(video_width * CARD_PAD_Y_FRAC)
    room = video_width * CARD_MAX_WIDTH_FRAC - 2 * pad_x
    measure = measurer(font_px)
    words = text.split()
    lines: List[str] = [text]
    for count in range(1, CARD_MAX_LINES + 1):
        lines = _balanced(words, min(count, max(1, len(words))), measure)
        widest = max(measure(line) for line in lines)
        if widest <= room or (count == 2 and widest * CARD_SMALLEST_TWO_LINES <= room):
            break
    widest = max(1.0, max(measure(line) for line in lines))
    if widest > room:
        font_px = max(16, int(font_px * room / widest))
        widest = min(room, widest * room / widest)
    return TitleCard(
        lines,
        max(1, round(font_px * scale)),
        round((widest + 2 * pad_x) * scale),
        round((len(lines) * font_px * CARD_LINE_HEIGHT + 2 * pad_y) * scale),
        round(video_width * CARD_RADIUS_FRAC * scale),
    )


def title_card_events(
    card: TitleCard, rendered_lines: Sequence[str], x: int, center_y: float, start: str, end: str,
    fade: str, size: float = 1.0, color: Optional[str] = None,
) -> List[str]:
    """The card and its text, centred on (x, center_y). ``rendered_lines`` are escaped, with any direction marks.

    Every line is an event of its own, so the lines sit exactly as far apart as the card was measured for.
    """
    width, height = round(card.width * size), round(card.height * size)
    font_px = max(1, round(card.font_px * size))
    events = [
        f"Dialogue: 1,{start},{end},Hook,,0,0,0,,{{{fade}\\an5\\pos({x},{round(center_y)})\\bord0\\shad0"
        f"\\1c{color or '&HFFFFFF&'}\\p1}}{rounded_rect(width, height, round(card.radius * size))}"
    ]
    pitch = font_px * CARD_LINE_HEIGHT
    first = center_y - pitch * (len(rendered_lines) - 1) / 2
    for index, line in enumerate(rendered_lines):
        events.append(
            f"Dialogue: 2,{start},{end},Hook,,0,0,0,,{{{fade}\\an5\\pos({x},{round(first + index * pitch)})"
            f"\\fs{font_px}}}{line}")
    return events
