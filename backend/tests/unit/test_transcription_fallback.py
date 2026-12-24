"""Whisper stands in when the configured transcription provider fails (TRANSCRIPTION_FALLBACK)."""

import json
import sys
from types import SimpleNamespace

import pytest

from src.config import Config
from src.media import transcription
from src.transcription_profile import transcription_profile

WHISPER_RESULT = {
    "text": " Hello there.",
    "language": "en",
    "segments": [{
        "start": 0.0, "end": 1.0, "text": " Hello there.",
        "words": [
            {"word": " Hello", "start": 0.0, "end": 0.4, "probability": 0.9},
            {"word": " there.", "start": 0.4, "end": 1.0, "probability": 0.9},
        ],
    }],
}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    config = SimpleNamespace(
        transcription_provider="assemblyai", transcription_fallback="whisper", transcription_language="",
        whisper_model="turbo", assembly_ai_speech_model="", fast_mode_transcript_model="universal-2",
    )
    calls = []

    def whisper(path, model, language):
        calls.append(model)
        return WHISPER_RESULT

    monkeypatch.setattr(transcription, "get_config", lambda: config)
    monkeypatch.setattr(transcription, "_WHISPER_AVAILABLE", True)
    monkeypatch.setattr(transcription, "transcribe_with_whisper", whisper)
    return SimpleNamespace(config=config, calls=calls, video=tmp_path / "video.mp4", patch=monkeypatch)


def _fail(setup, name, message="Transcription failed: insufficient funds"):
    def provider(*_args):
        raise RuntimeError(message)

    setup.patch.setattr(transcription, name, provider)


def test_a_failed_assemblyai_run_is_transcribed_by_whisper(setup):
    _fail(setup, "_get_transcript_with_assemblyai")
    assert "Hello there." in transcription.get_video_transcript(setup.video, "universal-2")
    assert setup.calls == ["turbo"]
    stored = json.loads(setup.video.with_suffix(".transcript_cache.json").read_text())
    # The pipeline only trusts timings stored under the profile it asked for.
    assert stored["transcription_profile"] == transcription_profile(setup.config, "fast")
    assert [(word["text"], word["start"], word["end"]) for word in stored["words"]] == [
        ("Hello", 0, 400), ("there.", 400, 1000),
    ]


def test_soniox_falls_back_too(setup):
    setup.config.transcription_provider = "soniox"
    _fail(setup, "_get_transcript_with_soniox")
    assert "Hello there." in transcription.get_video_transcript(setup.video)


def test_whisper_is_not_used_when_the_provider_works(setup):
    setup.patch.setattr(transcription, "_get_transcript_with_assemblyai", lambda *_: "fine")
    assert transcription.get_video_transcript(setup.video) == "fine"
    assert setup.calls == []


@pytest.mark.parametrize("fallback,message", [
    ("", "Transcription failed: insufficient funds"),
    ("whisper", "language_detection cannot be performed on files with no spoken audio."),
])
def test_the_provider_s_error_stands(setup, fallback, message):
    setup.config.transcription_fallback = fallback
    _fail(setup, "_get_transcript_with_assemblyai", message)
    with pytest.raises(RuntimeError, match=message[:20]):
        transcription.get_video_transcript(setup.video)
    assert setup.calls == []


def test_the_provider_s_error_is_the_one_reported_when_whisper_fails_or_hears_nothing(setup):
    _fail(setup, "_get_transcript_with_assemblyai")
    setup.patch.setattr(transcription, "transcribe_with_whisper", lambda *_: {"text": "", "segments": []})
    with pytest.raises(RuntimeError, match="insufficient funds"):
        transcription.get_video_transcript(setup.video)

    def broken(*_args):
        raise MemoryError

    setup.patch.setattr(transcription, "transcribe_with_whisper", broken)
    with pytest.raises(RuntimeError, match="insufficient funds"):
        transcription.get_video_transcript(setup.video)


@pytest.mark.parametrize("value,expected", [(None, ""), ("", ""), ("Whisper", "whisper"), ("other", "")])
def test_the_fallback_is_off_unless_asked_for(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("TRANSCRIPTION_FALLBACK", raising=False)
    else:
        monkeypatch.setenv("TRANSCRIPTION_FALLBACK", value)
    assert Config().transcription_fallback == expected


def test_whisper_runs_in_the_modal_app_s_gpu_container_when_one_is_named(monkeypatch, tmp_path):
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"sound")
    seen = []

    class Remote:
        def remote(self, *args):
            seen.append(args)
            return json.dumps(WHISPER_RESULT)

    modal = SimpleNamespace(Cls=SimpleNamespace(
        from_name=lambda app, name: seen.append((app, name)) or (lambda: SimpleNamespace(transcribe=Remote()))
    ))
    monkeypatch.setitem(sys.modules, "modal", modal)
    monkeypatch.setenv("SUPOCLIP_WHISPER_APP", "supoclip-render")
    monkeypatch.setattr(transcription, "_prepare_audio_for_transcription", lambda _path: audio)
    assert transcription.transcribe_with_whisper(tmp_path / "video.mp4", "turbo", "en_us") == WHISPER_RESULT
    assert seen == [("supoclip-render", "Whisper"), (b"sound", ".m4a", "turbo", "en")]
