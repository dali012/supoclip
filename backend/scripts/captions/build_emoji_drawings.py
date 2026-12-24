"""Turn the flat Twemoji SVGs of the caption emoji into ASS drawings (``src/caption_assets/emoji_drawings.json``).

libass draws no colour glyphs, so a caption emoji is a stack of one-colour vector shapes instead of a letter.

    uv run --no-project --with svgelements python scripts/captions/build_emoji_drawings.py

Needs the network. Graphics: Twemoji (https://github.com/jdecked/twemoji), CC-BY 4.0.
"""

import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path

from svgelements import SVG, Close, CubicBezier, Line, Move, Path as SvgPath, QuadraticBezier, Shape

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))
from src.emoji_captions import EMOJI_KEYWORD_MAP  # noqa: E402

VERSION = "15.1.0"
UNITS = 100          # drawing units per SVG unit; the 36-unit square becomes 3600


def file_name(emoji: str) -> str:
    points = [ord(char) for char in emoji]
    if 0x200D not in points:
        points = [point for point in points if point != 0xFE0F]
    return "-".join(f"{point:x}" for point in points)


def drawing(shape: SvgPath) -> str:
    out = []

    def at(point) -> str:
        return f"{round(point.x * UNITS)} {round(point.y * UNITS)}"

    shape = SvgPath(shape)
    shape.approximate_arcs_with_cubics()
    for part in shape:
        if isinstance(part, Move):
            out.append(f"m {at(part.end)}")
        elif isinstance(part, CubicBezier):
            out.append(f"b {at(part.control1)} {at(part.control2)} {at(part.end)}")
        elif isinstance(part, QuadraticBezier):
            first = part.start + (part.control - part.start) * (2 / 3)
            second = part.end + (part.control - part.end) * (2 / 3)
            out.append(f"b {at(first)} {at(second)} {at(part.end)}")
        elif isinstance(part, (Line, Close)) and part.end is not None:
            out.append(f"l {at(part.end)}")
    return " ".join(out)


def layers(emoji: str):
    url = f"https://cdn.jsdelivr.net/gh/jdecked/twemoji@{VERSION}/assets/svg/{file_name(emoji)}.svg"
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            source = response.read().decode()
    except OSError:
        return emoji, None
    found = []
    for element in SVG.parse(StringIO(source), ppi=96):
        if not isinstance(element, Shape) or element.fill is None or element.fill.value is None:
            continue
        element.reify()
        alpha = element.fill.alpha if element.fill.alpha is not None else 255
        found.append([f"{element.fill.red:02X}{element.fill.green:02X}{element.fill.blue:02X}", round(alpha / 255, 2),
                      drawing(SvgPath(element))])
    return emoji, found or None


def main() -> None:
    with ThreadPoolExecutor(12) as pool:
        made = dict(pool.map(layers, sorted(set(EMOJI_KEYWORD_MAP.values()))))
    missing = [emoji for emoji, shapes in made.items() if not shapes]
    target = BACKEND / "src/caption_assets/emoji_drawings.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(
        {"source": f"Twemoji {VERSION}, CC-BY 4.0, https://github.com/jdecked/twemoji", "size": 36 * UNITS,
         "emoji": {emoji: shapes for emoji, shapes in made.items() if shapes}},
        ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"{len(made) - len(missing)} emoji, {target.stat().st_size} bytes, without a picture: {missing}")


if __name__ == "__main__":
    main()
