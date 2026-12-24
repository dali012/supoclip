"""YouTube accounts yt-dlp signs in with when YouTube refuses an anonymous download.

A server's address often gets "Sign in to confirm you're not a bot", and a PO
token (``YOUTUBE_POT_PROVIDER_URL``) alone rarely changes that. The download is
then tried again with the cookies of a stored account, then with the next one.
Accounts are the last resort, not the default: YouTube can suspend an account
that downloads a lot.

Cookies live encrypted in ``youtube_cookie_profiles``, because a download may run
on any machine and YouTube renews the cookies as they are used. Every use saves
what YouTube sent back, and ``refresh_youtube_cookies`` visits YouTube with each
account every few hours so an unused one stays signed in too. A session Google
ended can't be renewed: the profile is marked signed out and skipped until new
cookies are imported.

    python -m src.youtube_cookies import main < cookies.txt
    python -m src.youtube_cookies import backup --position 1 < cookies2.txt
    python -m src.youtube_cookies status
    python -m src.youtube_cookies refresh
    python -m src.youtube_cookies remove backup
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TypeVar

import yt_dlp

from . import render_offload, sync_db
from .config import get_config
from .runtime_settings import decrypt_setting_value, encrypt_setting_value
from .youtube_proxy import is_bot_check_error, is_forbidden_media_error, public_download_error

logger = logging.getLogger(__name__)

T = TypeVar("T")

_HEADER = "# Netscape HTTP Cookie File\n"
_DOMAINS = ("youtube.com", "google.com")
# What makes a session: without these the file is a signed-out visitor's.
_SESSION_COOKIES = {"SID", "__Secure-1PSID", "__Secure-3PSID"}
# An account YouTube just refused is left alone for a while; the next one is used meanwhile.
_REST_HOURS = 6


@dataclass(frozen=True)
class CookieProfile:
    name: str
    cookies: str
    revision: int


def clean_cookies(text: str) -> str:
    """Only the YouTube and Google rows of a Netscape cookie file, which is all yt-dlp needs."""
    rows = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain = fields[0].removeprefix("#HttpOnly_").lstrip(".").lower()
        if any(domain == allowed or domain.endswith(f".{allowed}") for allowed in _DOMAINS):
            rows.append(line)
    return _HEADER + "\n".join(rows) + "\n"


def _names(cookies: str) -> set[str]:
    return {line.split("\t")[5] for line in cookies.split("\n") if line.count("\t") == 6}


def _sessions(cookies: str) -> set[str]:
    fields = (line.split("\t") for line in cookies.split("\n") if line.count("\t") == 6)
    return {field[6] for field in fields if field[5] in _SESSION_COOKIES}


def import_profile(name: str, text: str, position: int = 0) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        raise ValueError("A profile name is letters, digits, - and _")
    cookies = clean_cookies(text)
    if not _names(cookies) & _SESSION_COOKIES:
        raise ValueError("These cookies hold no signed-in YouTube session (Netscape format expected)")
    # The same session twice is no fallback, and each copy's renewals would sign the other one out.
    for row in sync_db.fetch("SELECT name, cookies_encrypted, revision FROM youtube_cookie_profiles"):
        if row["name"] != name and _sessions(decrypt_setting_value(row["cookies_encrypted"])) & _sessions(cookies):
            raise ValueError(f"Profile {row['name']} already holds this session; export another account's cookies")
    sync_db.execute(
        """
        INSERT INTO youtube_cookie_profiles (name, position, cookies_encrypted) VALUES ($1, $2, $3)
        ON CONFLICT (name) DO UPDATE SET position = EXCLUDED.position,
            cookies_encrypted = EXCLUDED.cookies_encrypted, signed_out = false, retry_after = NULL,
            last_error = NULL, refreshed_at = NULL, updated_at = NOW(),
            revision = youtube_cookie_profiles.revision + 1
        """,
        name, position, encrypt_setting_value(cookies),
    )


def cookie_profiles() -> list[CookieProfile]:
    """The accounts to try, in order. Empty, never an error, when they can't be read."""
    try:
        rows = sync_db.fetch(
            """
            SELECT name, cookies_encrypted, revision FROM youtube_cookie_profiles
            WHERE NOT signed_out AND (retry_after IS NULL OR retry_after <= NOW())
            ORDER BY position, name
            """
        )
        return [CookieProfile(r["name"], decrypt_setting_value(r["cookies_encrypted"]), r["revision"]) for r in rows]
    except Exception as error:  # noqa: BLE001 - downloads go on without an account
        logger.warning("Could not read the YouTube cookie profiles: %s", type(error).__name__)
        return []


def _save(profile: CookieProfile, cookies: str) -> None:
    """Keep the cookies YouTube renewed, unless another job saved newer ones meanwhile."""
    cookies = clean_cookies(cookies)
    if cookies == profile.cookies or not _names(cookies) & _SESSION_COOKIES:
        return
    sync_db.execute(
        """
        UPDATE youtube_cookie_profiles SET cookies_encrypted = $3, revision = revision + 1,
            refreshed_at = NOW(), updated_at = NOW()
        WHERE name = $1 AND revision = $2
        """,
        profile.name, profile.revision, encrypt_setting_value(cookies),
    )


def _record(sql: str, *args: Any) -> None:
    try:
        sync_db.execute(sql, *args)
    except Exception as error:  # noqa: BLE001 - bookkeeping never fails a download
        logger.warning("Could not update a YouTube cookie profile: %s", type(error).__name__)


@contextmanager
def _cookie_file(profile: CookieProfile) -> Iterator[str]:
    """The profile as a private file for yt-dlp, which writes renewed cookies back to it on close."""
    directory = tempfile.mkdtemp(prefix="yt-cookies-")  # mode 0700
    path = Path(directory) / "cookies.txt"
    try:
        path.touch(mode=0o600)
        path.write_text(profile.cookies)
        yield str(path)
    finally:
        # Also after a refusal: YouTube may have renewed the cookies before it.
        try:
            _save(profile, path.read_text())
        except Exception as error:  # noqa: BLE001
            logger.warning("Could not save renewed YouTube cookies: %s", type(error).__name__)
        shutil.rmtree(directory, ignore_errors=True)


def direct_params(config=None) -> dict[str, Any]:
    """yt-dlp's recommended setup for a request that leaves from this machine's own address.

    ``mweb`` with a PO token, next to the default clients: the yt-dlp wiki's
    advice. Without a token provider the client would only add requests that fail.
    """
    params: dict[str, Any] = {}
    pot_url = (getattr(config or get_config(), "youtube_pot_provider_url", "") or "").strip()
    if pot_url:
        params["extractor_args"] = {
            "youtube": {"player_client": ["default", "mweb"]},
            "youtubepot-bgutilhttp": {"base_url": [pot_url]},
        }
    if shutil.which("deno"):
        params["js_runtimes"] = {"deno": {}}
    return params


def is_account_worth_trying(error: BaseException) -> bool:
    """YouTube refused this visitor, rather than the video being unavailable to everyone."""
    message = str(error).lower()
    return (
        is_bot_check_error(error)
        or is_forbidden_media_error(error)
        or "this content isn't available, try again later" in message.replace("’", "'")
    )


def run_direct(options: dict[str, Any], work: Callable[[Any], T],
               elsewhere: Optional[Callable[[], Optional[T]]] = None) -> T:
    """``work(ydl)`` anonymously, then with each stored account while YouTube refuses the visitor.

    ``elsewhere`` does the work anonymously from other addresses, and is asked before an account is
    used; None from it means it was refused too. Raises the last refusal when nobody gets through; any other error is raised at once.
    """
    options = {**options, **direct_params()}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            return work(ydl)
    except yt_dlp.utils.DownloadError as error:
        if not is_account_worth_trying(error):
            raise
        refusal = error
    if elsewhere is not None:
        result = elsewhere()
        if result is not None:
            return result
    # A host whose downloads run on Modal leaves the accounts to those containers.
    for profile in [] if render_offload.offloading_enabled() else cookie_profiles():
        logger.info("YouTube refused the anonymous request; trying cookie profile %s", profile.name)
        try:
            with _cookie_file(profile) as path:
                # The wiki asks for pauses between requests made with an account.
                with yt_dlp.YoutubeDL({**options, "cookiefile": path, "sleep_interval_requests": 0.75}) as ydl:
                    result = work(ydl)
        except yt_dlp.utils.DownloadError as error:
            if not is_account_worth_trying(error):
                raise
            refusal = error
            logger.warning("Cookie profile %s was refused too: %s", profile.name, public_download_error(str(error)))
            _record(
                "UPDATE youtube_cookie_profiles SET last_error = $2, last_used_at = NOW(),"
                " retry_after = NOW() + make_interval(hours => $3) WHERE name = $1",
                profile.name, public_download_error(str(error))[:500], _REST_HOURS,
            )
            continue
        _record(
            "UPDATE youtube_cookie_profiles SET last_error = NULL, retry_after = NULL, last_used_at = NOW()"
            " WHERE name = $1", profile.name,
        )
        return result
    raise refusal


def _visit(profile: CookieProfile) -> bool:
    """Open YouTube's home page with the account, saving renewed cookies. False when it is signed out."""
    with _cookie_file(profile) as path:
        with yt_dlp.YoutubeDL({"cookiefile": path, "quiet": True, "no_warnings": True, "socket_timeout": 30}) as ydl:
            page = ydl.urlopen("https://www.youtube.com/").read().decode("utf-8", "replace")
    state = re.search(r'"LOGGED_IN":\s*(true|false)', page)
    if state is None:
        raise RuntimeError("YouTube's page did not say whether the account is signed in")
    return state.group(1) == "true"


def refresh_profiles() -> dict[str, str]:
    """Keep every account signed in. Returns ``signed_in``, ``signed_out`` or ``unknown`` per profile."""
    outcome = {}
    for profile in cookie_profiles():
        try:
            signed_in = _visit(profile)
        except Exception as error:  # noqa: BLE001 - try again next time
            logger.warning("Could not refresh cookie profile %s: %s", profile.name, type(error).__name__)
            outcome[profile.name] = "unknown"
            continue
        outcome[profile.name] = "signed_in" if signed_in else "signed_out"
        if signed_in:
            _record("UPDATE youtube_cookie_profiles SET refreshed_at = NOW() WHERE name = $1", profile.name)
        else:
            logger.error("YouTube cookie profile %s is signed out; import new cookies", profile.name)
            _record(
                "UPDATE youtube_cookie_profiles SET signed_out = true, last_error = 'Signed out by YouTube',"
                " updated_at = NOW() WHERE name = $1", profile.name,
            )
    return outcome


async def refresh_youtube_cookies(_ctx: dict[str, Any]) -> dict[str, str]:
    """The job: runs where downloads run, so an account is only ever seen from there."""
    from .utils.async_helpers import run_in_thread

    return await run_in_thread(refresh_profiles)


async def scheduled_cookie_refresh(ctx: dict[str, Any]) -> dict[str, str]:
    """Cron entry point. Starts nothing (no Modal container either) while no account is stored."""
    from .utils.async_helpers import run_in_thread

    if not await run_in_thread(cookie_profiles):
        return {}
    return await render_offload.run_job("refresh_youtube_cookies", refresh_youtube_cookies, ctx)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.youtube_cookies", description="YouTube cookie profiles")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("import", help="Store a Netscape cookie file read from standard input")
    add.add_argument("name")
    add.add_argument("--position", type=int, default=0, help="Lowest is tried first")
    commands.add_parser("status")
    commands.add_parser("refresh", help="Visit YouTube with every profile now, from this machine")
    commands.add_parser("remove").add_argument("name")
    args = parser.parse_args(argv)
    if args.command == "import":
        try:
            import_profile(args.name, sys.stdin.read(), args.position)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 1
        print(f"Stored {args.name}")
    elif args.command == "remove":
        print(sync_db.execute("DELETE FROM youtube_cookie_profiles WHERE name = $1", args.name))
    elif args.command == "refresh":
        print(refresh_profiles())
    else:
        for row in sync_db.fetch(
            "SELECT name, position, signed_out, retry_after, last_used_at, refreshed_at, last_error"
            " FROM youtube_cookie_profiles ORDER BY position, name"
        ):
            print(dict(row))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
