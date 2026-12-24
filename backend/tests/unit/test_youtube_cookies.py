"""Stored YouTube accounts: used only when YouTube refuses the visitor, renewed as they are used."""

import logging
from types import SimpleNamespace

import pytest
from yt_dlp.utils import DownloadError

from src import render_offload, youtube_cookies as yc
from src.youtube_proxy import base_proxy_params

BOT = "ERROR: [youtube] x: Sign in to confirm you’re not a bot."


def _row(name, value, domain=".youtube.com"):
    return "\t".join([domain, "TRUE", "/", "TRUE", "2000000000", name, value])


def _jar(value="one"):
    return yc.clean_cookies("\n".join([_row("SID", value), _row("PREF", "p")]))


class Database:
    """The one table, for the statements the module runs."""

    def __init__(self, **profiles):
        self.rows = {name: {"cookies": jar, "revision": 1} for name, jar in profiles.items()}
        self.statements = []

    def fetch(self, _sql):
        return [
            {"name": n, "cookies_encrypted": r["cookies"], "revision": r["revision"]} for n, r in self.rows.items()
        ]

    def execute(self, sql, *args):
        self.statements.append((" ".join(sql.split()), args))
        if "SET cookies_encrypted" in sql and self.rows[args[0]]["revision"] == args[1]:
            self.rows[args[0]] = {"cookies": args[2], "revision": args[1] + 1}

    def ran(self, fragment):
        return [args for sql, args in self.statements if fragment in sql]


@pytest.fixture
def setup(monkeypatch):
    def install(answers, **profiles):
        """``answers`` maps a session value (None: anonymous) to an error, or to the session it is renewed to."""
        database, used = Database(**profiles), []

        class Client:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                path = self.options.get("cookiefile")
                self.session = open(path).read().split("SID\t")[1].split("\n")[0] if path else None
                used.append(self.session)
                return self

            def __exit__(self, *_):
                renewed = answers[self.session]
                if self.session and isinstance(renewed, str):
                    with open(self.options["cookiefile"], "w") as file:
                        file.write(_jar(renewed))

            def download(self, _urls):
                if isinstance(answers[self.session], Exception):
                    raise answers[self.session]
                return "done"

        monkeypatch.setattr(yc, "sync_db", database)
        monkeypatch.setattr(yc, "encrypt_setting_value", lambda value: value)
        monkeypatch.setattr(yc, "decrypt_setting_value", lambda value: value)
        monkeypatch.setattr(yc.yt_dlp, "YoutubeDL", Client)
        return SimpleNamespace(database=database, used=used, run=lambda: yc.run_direct({}, lambda y: y.download([])))

    return install


def test_an_account_is_not_used_when_the_anonymous_download_works(setup):
    case = setup({None: ""}, main=_jar())
    assert case.run() == "done"
    assert case.used == [None] and case.database.statements == []


def test_the_second_account_is_the_fallback_of_the_first(setup):
    case = setup({None: DownloadError(BOT), "one": DownloadError(BOT), "two": "two-renewed"},
                 main=_jar("one"), backup=_jar("two"))
    assert case.run() == "done"
    assert case.used == [None, "one", "two"]
    assert [args[0] for args in case.database.ran("retry_after = NOW()")] == ["main"]
    assert "two-renewed" in case.database.rows["backup"]["cookies"]
    assert case.database.rows["main"]["revision"] == 1


def test_the_refusal_is_raised_when_nobody_gets_through(setup):
    case = setup({None: DownloadError(BOT), "one": DownloadError(BOT)}, main=_jar())
    with pytest.raises(DownloadError, match="not a bot"):
        case.run()


def test_a_host_that_offloads_to_modal_leaves_the_accounts_alone(setup, monkeypatch):
    monkeypatch.setenv("RENDER_BACKEND", "modal")
    monkeypatch.delenv("SUPOCLIP_RENDER_REMOTE", raising=False)
    case = setup({None: DownloadError(BOT)}, main=_jar())
    with pytest.raises(DownloadError):
        case.run()
    assert case.used == [None]


def test_the_same_session_is_not_its_own_fallback(setup):
    case = setup({}, main=_jar("same"))
    with pytest.raises(ValueError, match="main already holds"):
        yc.import_profile("backup", _jar("same"), 1)
    yc.import_profile("main", _jar("same"))
    yc.import_profile("backup", _jar("other"), 1)
    assert len(case.database.ran("INSERT INTO")) == 2


@pytest.mark.parametrize("message", ["Private video", "The uploader has not made this video available in your country"])
def test_a_video_nobody_can_have_does_not_cost_an_account_a_request(setup, message):
    case = setup({None: DownloadError(message)}, main=_jar())
    with pytest.raises(DownloadError):
        case.run()
    assert case.used == [None]


def test_renewed_cookies_never_replace_newer_ones(setup):
    case = setup({}, main=_jar("newest"))
    case.database.rows["main"]["revision"] = 5
    yc._save(yc.CookieProfile("main", _jar("old"), 4), _jar("mine"))
    assert "newest" in case.database.rows["main"]["cookies"]


def test_a_jar_without_a_session_is_never_saved(setup):
    case = setup({}, main=_jar())
    yc._save(yc.CookieProfile("main", _jar(), 1), yc.clean_cookies(_row("PREF", "p")))
    assert case.database.statements == []


def test_downloads_go_on_when_profiles_cannot_be_read(monkeypatch, caplog):
    def broken(_sql):
        raise OSError("postgres://user:secret@host")

    monkeypatch.setattr(yc, "sync_db", SimpleNamespace(fetch=broken))
    with caplog.at_level(logging.WARNING):
        assert yc.cookie_profiles() == []
    assert "secret" not in caplog.text


def test_import_keeps_only_youtube_and_google_and_needs_a_session(setup):
    case = setup({})
    text = "# Netscape\n" + "\n".join([
        "#HttpOnly_" + _row("SID", "s"), _row("a", "b", ".example.com"), _row("c", "d", ".notyoutube.com"),
        _row("NID", "n", ".google.com"),
    ])
    yc.import_profile("main", text)
    stored = case.database.ran("INSERT INTO")[0][2]
    assert yc._names(stored) == {"SID", "NID"} and "example.com" not in stored and "notyoutube" not in stored
    with pytest.raises(ValueError, match="no signed-in"):
        yc.import_profile("main", _row("PREF", "p"))
    with pytest.raises(ValueError, match="name"):
        yc.import_profile("../x", text)


@pytest.mark.parametrize("signed_in,outcome", [(True, "signed_in"), (False, "signed_out")])
def test_refresh_marks_an_account_google_signed_out(setup, monkeypatch, signed_in, outcome):
    case = setup({}, main=_jar())
    monkeypatch.setattr(yc, "_visit", lambda _profile: signed_in)
    assert yc.refresh_profiles() == {"main": outcome}
    assert bool(case.database.ran("signed_out = true")) is not signed_in


async def test_the_schedule_starts_nothing_without_an_account(setup, monkeypatch):
    setup({})

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("no job expected")

    monkeypatch.setattr(render_offload, "run_job", forbidden)
    assert await yc.scheduled_cookie_refresh({}) == {}


def test_mweb_is_asked_only_with_a_token_provider_and_without_a_proxy():
    config = SimpleNamespace(youtube_pot_provider_url="http://127.0.0.1:4416", youtube_proxy_url="",
                             youtube_proxy_country="")
    assert yc.direct_params(config)["extractor_args"]["youtube"] == {"player_client": ["default", "mweb"]}
    assert "youtube" in base_proxy_params(config=config, allow_direct=True)["extractor_args"]
    config.youtube_proxy_url = "http://user:pass@proxy.example.com:80"
    assert "youtube" not in base_proxy_params(config=config)["extractor_args"]
    config.youtube_pot_provider_url = ""
    assert "extractor_args" not in yc.direct_params(config)
