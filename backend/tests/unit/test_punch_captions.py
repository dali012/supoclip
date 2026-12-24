"""The Punch caption style: two rows, a larger active word, drawn emoji and the title card."""

import re

import pytest

from src.ai import restore_spoken_capitals, sanitize_hook_title
from src.caption_templates import CAPTION_TEMPLATES, get_template
from src.media.caption_drawings import (
    CARD_MAX_WIDTH_FRAC,
    emoji_drawable,
    emoji_events,
    layout_title_card,
    rounded_rect,
)
from src.media.captions import (
    build_assemblyai_ass_subtitles,
    build_hook_title_ass,
    caption_text_measurer,
    split_two_row_chunk,
)


def words(text, step=0.3):
    return [{"text": w, "start": i * step, "end": i * step + step - 0.02} for i, w in enumerate(text.split())]


def write(tmp_path, text, **kwargs):
    path = tmp_path / "c.ass"
    assert build_assemblyai_ass_subtitles(
        tmp_path / "v.mp4", 0, 30, 1080, 1920, path, caption_template=kwargs.pop("template", "punch"),
        caption_words=words(text), follow_speech=True, **kwargs)
    return path.read_text(encoding="utf-8")


def rows_at(ass, time):
    found = []
    for line in ass.splitlines():
        if line.startswith("Dialogue: 0,"):
            _, start, end, *_rest = line.split(",", 9)
            if start <= time < end:
                found.append(re.sub(r"\{[^}]*\}", "", line.split(",", 9)[9]))
    return found


def test_a_wide_line_is_shown_on_two_rows_and_a_short_one_on_one(tmp_path):
    ass = write(tmp_path, "preoccupied with their little. yes it is.")
    assert rows_at(ass, "0:00:00.05") == ["PREOCCUPIED", "WITH THEIR LITTLE."]
    assert rows_at(ass, "0:00:01.25") == ["YES IT IS."]


def test_only_the_spoken_word_is_larger_and_colours_follow_speech(tmp_path):
    ass = write(tmp_path, "love this secret car.", emphasis_indices=[2])
    lines = [line for line in ass.splitlines() if line.startswith("Dialogue: 0,")]
    template = CAPTION_TEMPLATES["punch"]
    yellow, green = (f"&H00{c[5:7]}{c[3:5]}{c[1:3]}&" for c in (template["emphasis_color"], template["highlight_color"]))
    first = [line for line in lines if "0:00:00.00," in line]
    assert any(green in line for line in first) and not any(yellow in line for line in first)
    assert any(yellow in line for line in lines if ",0:00:00.60," in line)
    assert {int(size) for line in lines for size in re.findall(r"\\fs(\d+)", line)} == {96, 108}


def test_the_emoji_is_drawn_and_weak_words_get_none(tmp_path):
    assert "\\p5" in write(tmp_path, "he drives a car.")
    assert "\\p5" not in write(tmp_path, "you think it is top time.")
    assert "\\p5" not in write(tmp_path, "he drives a car.", template="tiktok")


def test_split_two_row_chunk_fits_every_row():
    assert split_two_row_chunk([100, 100], [20, 20], 900, 600) == [(0, None, 2, 1.0)]
    assert split_two_row_chunk([300, 300, 300], [20] * 3, 900, 600) in ([(0, 1, 3, 1.0)], [(0, 2, 3, 1.0)])
    # Too wide for two rows: two lines. A lone word too wide for the frame is scaled down.
    assert [(a, b) for a, _row, b, _scale in split_two_row_chunk([700] * 4, [20] * 4, 900, 600)] == [(0, 2), (2, 4)]
    assert split_two_row_chunk([1200], [0], 900, 600) == [(0, None, 1, 0.75)]


def test_emoji_layers_share_one_box():
    assert emoji_drawable("🚗") and not emoji_drawable("no")
    events = emoji_events("🚗", 540, 1600, 120, "0:00:00.00", "0:00:01.00")
    assert len(events) > 1 and all("m 0 0 m 3600 3600" in event for event in events)


@pytest.mark.parametrize("title", ["GTA 6", "NPCS IN GTA 6 HAVE THEIR OWN LIVES", "W" * 40,
                                   "THIS EXTRAORDINARILY LONG HEADLINE NEVER SEEMS TO REACH ITS POINT TODAY"])
def test_the_title_card_stays_in_the_frame(title):
    card = layout_title_card(title, 1080, lambda px: caption_text_measurer("Montserrat-Black", px))
    assert card.width <= 1080 * CARD_MAX_WIDTH_FRAC + 1 and len(card.lines) <= 3
    assert " ".join(card.lines) == title


def test_the_card_is_drawn_for_punch_only_and_leaves_faces():
    def build(name, **kwargs):
        return build_hook_title_ass("A short title", get_template(name), 1080, 1920, 30.0, "Montserrat Black", 96,
                                    font_family="Montserrat-Black", **kwargs)[1]

    assert "\\p1" in build("punch")[0] and not any("\\p1" in event for event in build("tiktok"))
    face = [(t / 4, [(0.3, 0.1, 0.4, 0.25)]) for t in range(17)]
    top = int(re.search(r"\\pos\(540,(\d+)\)", build("punch", heads=face)[0]).group(1))
    assert top > 1920 * 0.35
    assert rounded_rect(100, 50, 10).startswith("m 10 0 l 90 0 b")


def test_lower_case_titles_get_their_capitals_back():
    speech = "So in GTA 6, the NPCs of Los Santos react. Each NPC is new. It is us in the US."
    assert restore_spoken_capitals("the truth about gta 6 npc routines", speech) == "The truth about GTA 6 NPC routines"
    assert restore_spoken_capitals("why npcs in los santos react", speech) == "Why NPCs in Los Santos react"
    assert restore_spoken_capitals("what is new for us", speech) == "What is new for us"
    assert restore_spoken_capitals("iPhone tricks", "my iPhone") == "iPhone tricks"
    assert sanitize_hook_title("the truth about gta 6", source_text=speech) == "The truth about GTA 6"
