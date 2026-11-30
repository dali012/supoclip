"""Local, opt-in yt-dlp settings for authorized source media."""
from contextlib import contextmanager
import math
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time


def direct_options():
    options = {}
    if os.getenv("YOUTUBE_PREFERRED_CODEC", "").lower() == "h264":
        options["format_sort"] = ["vcodec:h264", "res", "fps"]
    return options


@contextmanager
def private_cookie_options(options):
    """Use a disposable cookie jar; never modify the mounted credentials."""
    source = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
    if not source:
        yield dict(options)
        return
    path = Path(source)
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("Invalid configured YouTube cookie file")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("YouTube cookie file must not be group/world accessible")
    with tempfile.TemporaryDirectory(prefix="supoclip-cookie-") as directory:
        target = Path(directory) / "cookies.txt"
        with path.open("rb") as src:
            if b"Netscape HTTP Cookie File" not in src.readline(256):
                raise ValueError("Expected Netscape cookie file")
            src.seek(0)
            with target.open("xb") as dst:
                os.chmod(target, 0o600)
                shutil.copyfileobj(src, dst)
        yield {**options, "cookiefile": str(target)}


def throughput_hook(logger):
    """Sample numeric transfer metrics, without URLs, headers or filenames."""
    last = -math.inf

    def hook(status):
        nonlocal last
        now = time.monotonic()
        if status.get("status") not in {"downloading", "finished"}:
            return
        if status["status"] == "downloading" and now - last < 15:
            return
        last = now
        def number(key):
            value = status.get(key)
            return int(value) if type(value) in (float, int) and math.isfinite(value) and value >= 0 else None
        logger.info("youtube_transfer status=%s bytes=%s bytes_per_second=%s",
                    status["status"], number("downloaded_bytes"), number("speed"))
    return hook
