"""WIDE_SHOT_FRAMING=mix: faceless wide shots alternate between a 4:3 view on blur and the 9:16 crop."""

from src.media.reframing import plan_fit_windows
from src.media.scene_context import SceneEvidence, build_context_layout_plan, wide_shots_mixed


def shots(count, length=4.0, **evidence):
    samples = [SceneEvidence(time=t / 3, motion=0.1, **evidence) for t in range(int(count * length * 3))]
    return samples, [length * i for i in range(1, count)], count * length


def plan(count, wide=True, length=4.0, **evidence):
    samples, cuts, duration = shots(count, length, **evidence)
    return build_context_layout_plan(samples, cuts, duration, 608 / 1920, None, wide_shots=wide)


def test_wide_shots_alternate_and_show_three_quarters_of_the_width():
    layout = plan(4)
    assert [shot["kind"] for shot in layout] == ["fit", "cover", "fit", "cover"]
    assert layout[0]["reason"] == "wide_view"
    samples, _cuts, _duration = shots(4)
    windows = plan_fit_windows(layout, samples, 1920, 1080)
    assert windows and all(abs(width / 1920 - 0.75) < 0.03 for _start, _end, width, _x in windows)


def test_everything_else_keeps_filling_the_frame():
    assert {shot["kind"] for shot in plan(4, wide=False)} == {"cover"}
    assert {shot["kind"] for shot in plan(4, action_x=0.4)} == {"cover"}       # one moving subject to follow
    assert {shot["kind"] for shot in plan(4, length=2.0)} == {"cover"}         # too short to look around in
    assert "fit" not in {shot["kind"] for shot in plan(3, face_area=0.05, face_count=1, face_span=0.1)}


def test_the_default_is_to_fill(monkeypatch):
    monkeypatch.delenv("WIDE_SHOT_FRAMING", raising=False)
    assert not wide_shots_mixed()
    monkeypatch.setenv("WIDE_SHOT_FRAMING", "mix")
    assert wide_shots_mixed()
