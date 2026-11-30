import logging
from pathlib import Path

import pytest

from src.youtube_ingestion_options import (
    classify_download_error,
    direct_options,
    private_cookie_options,
    throughput_hook,
)


def test_private_copy(monkeypatch, tmp_path):
    source = tmp_path / "cookies.txt"
    source.write_text("# Netscape HTTP Cookie File\n")
    source.chmod(0o600)
    monkeypatch.setenv("YOUTUBE_COOKIES_FILE", str(source))
    with private_cookie_options({"quiet": True}) as options:
        copy = Path(options["cookiefile"])
        assert copy != source
        assert copy.stat().st_mode & 0o777 == 0o600
        copy.write_text("changed")
    assert not copy.exists()
    assert source.read_text() == "# Netscape HTTP Cookie File\n"


def test_invalid_permissions(monkeypatch, tmp_path):
    source = tmp_path / "cookies.txt"
    source.write_text("# Netscape HTTP Cookie File\n")
    source.chmod(0o644)
    monkeypatch.setenv("YOUTUBE_COOKIES_FILE", str(source))
    with pytest.raises(ValueError), private_cookie_options({}):
        pass


def test_default(monkeypatch):
    monkeypatch.delenv("YOUTUBE_COOKIES_FILE", raising=False)
    monkeypatch.delenv("YOUTUBE_PREFERRED_CODEC", raising=False)
    monkeypatch.delenv("YOUTUBE_POT_PROVIDER_URL", raising=False)
    monkeypatch.delenv("YOUTUBE_DOWNLOAD_CONCURRENCY", raising=False)
    assert direct_options() == {}
    with private_cookie_options({"quiet": True}) as options:
        assert options == {"quiet": True}


def test_transfer_metrics(caplog):
    with caplog.at_level(logging.INFO):
        hook = throughput_hook(logging.getLogger(__name__))
        hook({"status": "downloading", "downloaded_bytes": 100, "speed": 50, "filename": "private"})
    assert "bytes_per_second=50" in caplog.text
    assert "private" not in caplog.text


def test_opt_in_settings(monkeypatch):
    monkeypatch.setenv("YOUTUBE_POT_PROVIDER_URL", "http://bgutil:4416")
    monkeypatch.setenv("YOUTUBE_PREFERRED_CODEC", "h264")
    monkeypatch.setenv("YOUTUBE_DOWNLOAD_CONCURRENCY", "99")
    options = direct_options()
    assert options["extractor_args"] == {"youtubepot-bgutilhttp": {"base_url": ["http://bgutil:4416"]}}
    assert options["format_sort"] == ["vcodec:h264", "res", "fps"]
    assert options["concurrent_fragment_downloads"] == 4


@pytest.mark.parametrize(("message", "expected"), [
    ("Sign in to confirm your identity", "authentication"),
    ("Requested format is not available", "format_unavailable"),
    ("HTTP Error 403", "forbidden"),
    ("connection reset", "network"),
    ("other", "unknown"),
])
def test_error_classification(message, expected):
    assert classify_download_error(RuntimeError(message)) == expected
