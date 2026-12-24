"""Download a YouTube video from other addresses, when YouTube refuses this container's.

YouTube refuses some clouds' addresses outright and lets others through
(docs/modal-render.md has the counts). The renderers belong next to the
database, which is not where the welcome addresses are, so only the download
moves: ``youtube_fetch`` in deploy/modal/supoclip_modal.py runs in another
region, one download per container. Which cloud a region gets changes from day to
day, so one container starts in each of several and the first file wins. They hold no
credential: the caller hands each a presigned URL for one object, then takes the
file from the bucket.
"""

import logging
import os
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import yt_dlp

from .media_storage import VIDEO_SUFFIXES, MediaStorage

logger = logging.getLogger(__name__)

# Set in the Modal render image: the app, and its fetch function in each region.
APP_ENV = "SUPOCLIP_YOUTUBE_FETCH_APP"
FUNCTIONS_ENV = "SUPOCLIP_YOUTUBE_FETCH_FUNCTIONS"

# Containers started together in one region tend to get the same cloud: one per region, then again.
WAVES = 3
URL_SECONDS = 3600
POLL_SECONDS = 0.5


def relay_app() -> str:
    return os.getenv(APP_ENV, "").strip()


def fetch(url: str, video_id: str, max_height: Optional[int], upload_url: str) -> dict[str, Any]:
    """Runs in the other region: an anonymous download, put at ``upload_url``.

    Returns ``{"suffix": ".mp4"}`` or ``{"error": message}`` with YouTube's own words.
    """
    import tempfile

    import requests

    from .youtube_cookies import direct_params
    from .youtube_utils import YouTubeDownloader

    with tempfile.TemporaryDirectory() as directory:
        options = {
            **YouTubeDownloader().get_optimal_download_options(video_id, max_height),
            **direct_params(),
            "outtmpl": str(Path(directory) / f"{video_id}.%(ext)s"),
        }
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([url])
        except yt_dlp.utils.DownloadError as error:
            return {"error": str(error)}
        files = [f for f in Path(directory).iterdir() if f.suffix.lower() in VIDEO_SUFFIXES]
        if not files:
            return {"error": "The download left no video file"}
        file = max(files, key=lambda f: f.stat().st_size)
        with file.open("rb") as body:
            response = requests.put(upload_url, data=body, timeout=(10, 600))
        if not response.ok:
            # Not raise_for_status(): its message holds the presigned URL.
            return {"error": f"Storing the download failed with HTTP {response.status_code}"}
        return {"suffix": file.suffix.lower()}


def _spawn(app: str, function: str) -> Callable[..., Any]:
    import modal  # Only there inside a Modal container, the one place the app is set.

    return modal.Function.from_name(app, function).spawn


def download(url: str, video_id: str, max_height: Optional[int], directory: Path) -> Optional[Path]:
    """The video in ``directory``, or None when the relay is off or nobody got through.

    Raises ``DownloadError`` when YouTube says the video itself is unavailable.
    """
    from .youtube_cookies import is_account_worth_trying

    app = relay_app()
    if not app:
        return None
    storage = MediaStorage()
    if not storage.enabled:
        return None
    functions = os.getenv(FUNCTIONS_ENV, "").split()
    for _ in range(WAVES if functions else 0):
        result = _wave(storage, [_spawn(app, function) for function in functions], url, video_id, max_height, directory)
        if isinstance(result, Path):
            return result
        for message in result:
            error = yt_dlp.utils.DownloadError(message)
            if message.startswith("ERROR:") and not is_account_worth_trying(error):
                raise error
    logger.warning("YouTube refused every relayed download of %s", video_id)
    return None


def _wave(storage: MediaStorage, spawners, url, video_id, max_height, directory: Path) -> Path | list[str]:
    """One container per region: the first file, or what each of them was told."""
    # Below sources/, where the orphan sweep removes what a killed job leaves behind.
    keys = [storage.key("sources", "youtube-relay", uuid.uuid4().hex, "video.mp4") for _ in spawners]
    calls: dict[str, Any] = {}
    errors: list[str] = []
    try:
        for key, spawn in zip(keys, spawners):
            upload_url = storage.client.generate_presigned_url(
                "put_object", Params={"Bucket": storage.bucket, "Key": key}, ExpiresIn=URL_SECONDS,
            )
            calls[key] = spawn(url, video_id, max_height, upload_url)
        while calls:
            for key, call in list(calls.items()):
                try:
                    result = call.get(timeout=POLL_SECONDS)
                except Exception as error:  # noqa: BLE001 - the other container may still do it
                    if type(error).__name__ == "TimeoutError":  # Not FunctionTimeoutError: still running.
                        continue
                    result = {"error": type(error).__name__}
                calls.pop(key)
                if "suffix" in result:
                    path = directory / f"{video_id}{result['suffix']}"
                    storage.client.download_file(storage.bucket, key, str(path))
                    logger.info("YouTube video %s came through the relay on %s", video_id, result.get("where", "Modal"))
                    return path
                logger.info("Relayed download refused on %s", result.get("where", "Modal"))
                errors.append(result["error"])
        return errors
    except Exception as error:  # noqa: BLE001 - Modal or the bucket failed; the accounts are next
        logger.warning("The YouTube relay failed: %s", type(error).__name__)
        return errors
    finally:
        for call in calls.values():
            try:
                call.cancel(terminate_containers=True)
            except Exception as error:  # noqa: BLE001
                logger.warning("Could not cancel a relayed download: %s", type(error).__name__)
        for key in keys:
            try:
                storage.client.delete_object(Bucket=storage.bucket, Key=key)
            except Exception as error:  # noqa: BLE001 - the sweep removes it later
                logger.warning("Could not delete a relayed download: %s", type(error).__name__)
