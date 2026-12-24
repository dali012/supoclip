"""Offloading media jobs to Modal (render_offload.py, remote_jobs.py, docs/modal-render.md)."""

import asyncio
from datetime import datetime, timezone

import pytest
from arq import Retry

from src import remote_jobs
from src import render_offload as ro
from src.repositories.edit_transaction import TaskEditInProgress

TOKEN = "t" * 40


@pytest.fixture
def modal_env(monkeypatch):
    monkeypatch.setenv("RENDER_BACKEND", "modal")
    monkeypatch.setenv("MODAL_DISPATCH_URL", "https://dispatch.example.com/")
    monkeypatch.setenv("MODAL_DISPATCH_TOKEN", TOKEN)
    monkeypatch.delenv(ro.REMOTE_ENV, raising=False)


class FakeRedis:
    def __init__(self, store=None):
        self.store = dict(store or {})

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def delete(self, key):
        self.store.pop(key, None)


class FakeDispatcher:
    """Answers ``_request`` from a script of (method, path prefix, reply) steps."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def __call__(self, settings, method, path, payload=None, *, timeout):
        self.calls.append((method, path, payload))
        expected_method, prefix, reply = self.steps.pop(0)
        assert method == expected_method and path.startswith(prefix), (method, path)
        assert settings.url == "https://dispatch.example.com" and settings.token == TOKEN
        return reply


def _ok(result):
    return {"state": "done", "envelope": {"status": "ok", "result": result}}


# --- settings -------------------------------------------------------------------------


def test_jobs_run_here_by_default(monkeypatch):
    monkeypatch.delenv("RENDER_BACKEND", raising=False)
    assert ro.OffloadSettings.from_env() is None


def test_a_modal_container_never_offloads_again(modal_env, monkeypatch):
    monkeypatch.setenv(ro.REMOTE_ENV, "1")
    assert ro.OffloadSettings.from_env() is None


def test_modal_without_a_dispatcher_fails_loudly(modal_env, monkeypatch):
    monkeypatch.setenv("MODAL_DISPATCH_TOKEN", "")
    with pytest.raises(ro.RemoteJobError):
        ro.OffloadSettings.from_env()


def test_settings_strip_the_trailing_slash_and_bound_the_wait(modal_env, monkeypatch):
    monkeypatch.setenv("MODAL_POLL_WAIT_SECONDS", "500")
    settings = ro.OffloadSettings.from_env()
    assert settings.url == "https://dispatch.example.com"
    assert settings.poll_wait_seconds == 50
    assert settings.clip_edits is True


# --- ARQ jobs -------------------------------------------------------------------------


async def test_offloadable_runs_the_job_here_when_offloading_is_off(monkeypatch):
    monkeypatch.delenv("RENDER_BACKEND", raising=False)

    async def prepare_editor(ctx, task_id):
        return {"ran": task_id}

    wrapped = ro.offloadable("prepare_editor")(prepare_editor)
    assert wrapped.__qualname__ == prepare_editor.__qualname__
    assert await wrapped({}, "task-1") == {"ran": "task-1"}


def test_offloadable_refuses_a_job_without_a_pool():
    with pytest.raises(ValueError):
        ro.offloadable("publish_social_post")


async def test_a_job_runs_on_modal_and_returns_its_result(modal_env, monkeypatch):
    dispatcher = FakeDispatcher(
        ("POST", "/jobs", {"call_id": "fc-1"}),
        ("GET", "/jobs/fc-1", {"state": "running"}),
        ("GET", "/jobs/fc-1", _ok({"clips": 3})),
    )
    monkeypatch.setattr(ro, "_request", dispatcher)
    redis = FakeRedis()
    ctx = {"redis": redis, "job_id": "job-1", "job_try": 2,
           "enqueue_time": datetime(2026, 1, 1, tzinfo=timezone.utc)}

    async def never_here(ctx, *args, **kwargs):
        raise AssertionError("ran locally")

    result = await ro.run_job("render_video_task", never_here, ctx, task_id="task-1", url="u")

    assert result == {"clips": 3}
    _, _, payload = dispatcher.calls[0]
    assert payload["name"] == "render_video_task" and payload["pool"] == ro.HEAVY_POOL
    assert payload["kwargs"] == {"task_id": "task-1", "url": "u"}
    assert payload["job"]["job_id"] == "job-1" and payload["job"]["job_try"] == 2
    assert payload["job"]["enqueue_time"] == ctx["enqueue_time"].timestamp()
    # The call id is only kept while the job waits on it.
    assert redis.store == {}


async def test_a_retry_after_a_restart_picks_up_the_running_call(modal_env, monkeypatch):
    key = ro.attach_key({"job_id": "job-1"}, "prepare_editor")
    redis = FakeRedis({key: b"fc-old"})
    dispatcher = FakeDispatcher(
        ("GET", "/jobs/fc-old?wait=0", {"state": "running"}),
        ("GET", "/jobs/fc-old", _ok(None)),
    )
    monkeypatch.setattr(ro, "_request", dispatcher)

    await ro.run_job("prepare_editor", None, {"redis": redis, "job_id": "job-1"}, "task", "clip", "file")

    assert [method for method, _, _ in dispatcher.calls] == ["GET", "GET"]
    assert redis.store == {}


async def test_a_lost_call_is_replaced_by_a_new_one(modal_env, monkeypatch):
    key = ro.attach_key({"job_id": "job-1"}, "export_editor")
    redis = FakeRedis({key: "fc-old"})
    dispatcher = FakeDispatcher(
        ("GET", "/jobs/fc-old?wait=0", {"state": "lost"}),
        ("POST", "/jobs", {"call_id": "fc-new"}),
        ("GET", "/jobs/fc-new", _ok("done")),
    )
    monkeypatch.setattr(ro, "_request", dispatcher)

    assert await ro.run_job("export_editor", None, {"redis": redis, "job_id": "job-1"}) == "done"


async def test_a_failed_call_is_forgotten_so_the_retry_starts_fresh(modal_env, monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(ro, "_request", FakeDispatcher(
        ("POST", "/jobs", {"call_id": "fc-1"}),
        ("GET", "/jobs/fc-1", {"state": "failed", "error": "container crashed"}),
    ))

    with pytest.raises(ro.RemoteCallFailed, match="container crashed"):
        await ro.run_job("combine_editor", None, {"redis": redis, "job_id": "job-1"})
    assert redis.store == {}


async def test_a_worker_shutting_down_keeps_the_call_for_its_retry(modal_env, monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(ro, "_request", FakeDispatcher(("POST", "/jobs", {"call_id": "fc-1"})))

    async def cancelled(settings, call_id):
        raise asyncio.CancelledError

    monkeypatch.setattr(ro, "_wait", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await ro.run_job("fx_clip_job", None, {"redis": redis, "job_id": "job-1"}, {"job_id": "x"})
    assert redis.store == {ro.attach_key({"job_id": "job-1"}, "fx_clip_job"): "fc-1"}


# --- results and errors ------------------------------------------------------------------


def test_a_remote_retry_is_raised_as_an_arq_retry():
    with pytest.raises(Retry) as caught:
        ro.unwrap({"status": "retry", "defer": 2})
    assert caught.value.defer_score == 2000


def test_value_errors_stay_value_errors():
    error = ro.rebuild_error({"module": "src.somewhere", "name": "BadInput", "message": "nope", "value_error": True})
    assert isinstance(error, ValueError) and str(error) == "nope"


def test_this_code_base_s_own_exceptions_are_rebuilt():
    error = ro.rebuild_error(remote_jobs.describe_error(TaskEditInProgress()))
    assert isinstance(error, TaskEditInProgress)


def test_foreign_exceptions_become_remote_job_errors():
    error = ro.rebuild_error({"module": "botocore.exceptions", "name": "ClientError", "message": "denied"})
    assert isinstance(error, ro.RemoteJobError) and "denied" in str(error)


# --- clip edits in the API -----------------------------------------------------------------


class FakeDb:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


class FakeTaskService:
    def __init__(self):
        self.db = FakeDb()
        self.calls = []

    async def trim_clip(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"id": "clip-1"}


async def test_clip_edits_run_here_when_offloading_is_off(monkeypatch):
    monkeypatch.delenv("RENDER_BACKEND", raising=False)
    service = FakeTaskService()
    assert await ro.run_clip_edit(service, "trim_clip", "task-1", "clip-1", 1.0, 2.0) == {"id": "clip-1"}
    assert service.calls == [(("task-1", "clip-1", 1.0, 2.0), {})]


async def test_clip_edits_run_on_modal_after_closing_the_request_transaction(modal_env, monkeypatch):
    dispatcher = FakeDispatcher(
        ("POST", "/jobs", {"call_id": "fc-1"}),
        ("GET", "/jobs/fc-1", _ok({"id": "clip-1"})),
    )
    monkeypatch.setattr(ro, "_request", dispatcher)
    service = FakeTaskService()

    assert await ro.run_clip_edit(service, "trim_clip", "task-1", "clip-1", 1.0, 2.0) == {"id": "clip-1"}
    assert service.calls == [] and service.db.commits == 1
    _, _, payload = dispatcher.calls[0]
    assert payload["name"] == "task_service_edit" and payload["pool"] == ro.LIGHT_POOL
    assert payload["args"] == ["trim_clip", "task-1", "clip-1", 1.0, 2.0]


async def test_clip_edits_can_stay_here_while_jobs_go_to_modal(modal_env, monkeypatch):
    monkeypatch.setenv("MODAL_OFFLOAD_CLIP_EDITS", "false")
    service = FakeTaskService()
    await ro.run_clip_edit(service, "trim_clip", "task-1", "clip-1", 0.0, 0.0)
    assert len(service.calls) == 1


async def test_only_known_clip_edits_are_accepted():
    with pytest.raises(ValueError):
        await ro.run_clip_edit(FakeTaskService(), "delete_task", "task-1")


# --- the Modal side --------------------------------------------------------------------------


async def test_execute_rebuilds_the_job_context_and_returns_json():
    seen = {}

    async def job(ctx, task_id, *, when):
        seen.update(ctx)
        return {"task_id": task_id, "at": when}

    redis = object()
    envelope = await remote_jobs.execute(
        redis, "job", ["task-1"], {"when": datetime(2026, 1, 2, tzinfo=timezone.utc)},
        {"job_id": "job-1", "job_try": "3", "enqueue_time": 1767225600.0},
        jobs={"job": job},
    )
    assert envelope["status"] == "ok"
    assert envelope["result"]["task_id"] == "task-1" and isinstance(envelope["result"]["at"], str)
    assert seen["redis"] is redis and seen["job_id"] == "job-1" and seen["job_try"] == 3
    assert seen["enqueue_time"] == datetime.fromtimestamp(1767225600.0, tz=timezone.utc)


async def test_execute_reports_retries_and_errors_as_data():
    async def busy(ctx):
        raise Retry(defer=2)

    async def bad(ctx):
        raise ValueError("Clip not found")

    retry = await remote_jobs.execute(None, "busy", [], {}, {}, jobs={"busy": busy})
    assert retry == {"status": "retry", "defer": 2.0}
    error = await remote_jobs.execute(None, "bad", [], {}, {}, jobs={"bad": bad})
    assert error["status"] == "error" and error["error"]["value_error"] is True
    with pytest.raises(ValueError, match="Clip not found"):
        ro.unwrap(error)


async def test_execute_refuses_unknown_jobs_and_edits():
    unknown = await remote_jobs.execute(None, "rm_rf", [], {}, {}, jobs={})
    assert unknown["status"] == "error"
    with pytest.raises(ValueError):
        await remote_jobs.task_service_edit({}, "delete_task", "task-1")


def test_every_offloaded_job_has_a_remote_implementation():
    assert set(remote_jobs.registry()) == set(ro.JOB_POOLS)
