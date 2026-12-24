"""The download that moves to another region when YouTube refuses the renderer's address."""

import threading
from types import SimpleNamespace

import pytest
from yt_dlp.utils import DownloadError

from src import youtube_cookies as yc, youtube_relay as relay

BOT = "ERROR: [youtube] x: Sign in to confirm you’re not a bot."


class Client:
    def __init__(self):
        self.stored, self.deleted = [], []

    def generate_presigned_url(self, method, Params, ExpiresIn):  # noqa: N803 - boto's names
        assert method == "put_object"
        return f"https://bucket.example.com/{Params['Key']}"

    def download_file(self, _bucket, key, path):
        with open(path, "w") as file:
            file.write(key)

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.deleted.append(Key)


class Call:
    """One spawned container. An answer of None never comes, until the call is cancelled."""

    def __init__(self, answer):
        self.answer, self.cancelled = answer, threading.Event()

    def get(self):
        if self.answer is None:
            self.cancelled.wait(10)
            raise RuntimeError("cancelled")
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def cancel(self, terminate_containers=False):
        assert terminate_containers
        self.cancelled.set()


@pytest.fixture
def setup(monkeypatch, tmp_path):
    def install(*answers):
        client, calls = Client(), []
        storage = SimpleNamespace(enabled=True, bucket="b", client=client, key=lambda *p: "/".join(("media", *p)))

        regions = []

        def spawner(_app, function):
            def spawn(*_args):
                regions.append(function)
                calls.append(Call(answers[len(calls)]))
                return calls[-1]

            return spawn

        monkeypatch.setenv(relay.APP_ENV, "app")
        monkeypatch.setattr(relay, "MediaStorage", lambda: storage)
        monkeypatch.setenv(relay.FUNCTIONS_ENV, "south east")
        monkeypatch.setattr(relay, "_spawn", spawner)
        return SimpleNamespace(client=client, calls=calls, regions=regions, storage=storage,
                               run=lambda: relay.download("https://youtu.be/x", "x", 720, tmp_path))

    return install


def test_the_first_file_wins_and_the_other_container_stops(setup, tmp_path):
    case = setup(None, {"suffix": ".mp4"})
    assert case.run() == tmp_path / "x.mp4"
    assert case.calls[0].cancelled.is_set()
    assert len(case.client.deleted) == 2


def test_one_refusal_leaves_the_other_container_to_finish(setup, tmp_path):
    case = setup({"error": BOT}, {"suffix": ".webm"})
    assert case.run() == tmp_path / "x.webm"


def test_a_refused_region_is_followed_by_the_next(setup):
    case = setup({"error": BOT}, RuntimeError("container died"), {"error": BOT}, {"suffix": ".mp4"})
    assert case.run() is not None
    assert case.regions == ["south", "south", "east", "east"]
    assert len(set(case.client.deleted)) == 4


def test_nobody_got_through(setup):
    case = setup(*[{"error": BOT}] * 4)
    assert case.run() is None


def test_an_unavailable_video_is_not_asked_for_again(setup):
    case = setup(*[{"error": "ERROR: [youtube] x: Private video"}] * 2)
    with pytest.raises(DownloadError, match="Private video"):
        case.run()
    assert len(case.calls) == 2


def test_a_bucket_problem_falls_through_to_the_accounts(setup):
    case = setup({"suffix": ".mp4"}, {"suffix": ".mp4"}, {"suffix": ".mp4"}, {"suffix": ".mp4"})
    case.client.download_file = lambda *_: (_ for _ in ()).throw(OSError("bucket"))
    assert case.run() is None


def test_off_without_the_app_or_the_bucket(setup, monkeypatch):
    case = setup()
    case.storage.enabled = False
    assert case.run() is None
    monkeypatch.delenv(relay.APP_ENV)
    assert case.run() is None


@pytest.mark.parametrize("found, accounts_asked", [("file", False), (None, True)])
def test_the_relay_comes_before_the_accounts(monkeypatch, found, accounts_asked):
    asked = []

    class Refused:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def download(self, _urls):
            raise DownloadError(BOT)

    monkeypatch.delenv("RENDER_BACKEND", raising=False)
    monkeypatch.setattr(yc.yt_dlp, "YoutubeDL", Refused)
    monkeypatch.setattr(yc, "cookie_profiles", lambda: asked.append(True) or [])
    try:
        assert yc.run_direct({}, lambda y: y.download([]), elsewhere=lambda: found) == "file"
    except DownloadError:
        assert found is None
    assert bool(asked) is accounts_asked
