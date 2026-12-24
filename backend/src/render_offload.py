"""Run heavy media jobs on Modal instead of this machine (docs/modal-render.md).

With ``RENDER_BACKEND=modal`` the video worker on the application host stays the
only consumer of ``supoclip_tasks``: it still admits jobs, holds per-account
render slots and records which jobs run, but the work itself (download,
transcription, rendering, studio preparation and exports) runs in a Modal
container (``deploy/modal/supoclip_modal.py``). The API's own clip edits (trim,
split, merge, captions) go the same way.

The two sides talk over HTTPS to the Modal app's dispatcher, authenticated with
``MODAL_DISPATCH_TOKEN``. Arguments and results are JSON. The Modal side runs
the very same job functions with a context rebuilt from what is sent here
(``src/remote_jobs.py``), against the same PostgreSQL, Redis and bucket.

A Modal call outlives the worker that started it: its id is kept in Redis
under the ARQ job id, so a retry after a restart (a deploy) picks up the call
that is still running instead of rendering the video twice.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import time
from dataclasses import dataclass
from functools import wraps
from typing import Any, Awaitable, Callable, Mapping, Sequence

import requests

logger = logging.getLogger(__name__)

# Set in the Modal image. A job running there never offloads again.
REMOTE_ENV = "SUPOCLIP_RENDER_REMOTE"

HEAVY_POOL = "heavy"
LIGHT_POOL = "light"

# Which Modal container class runs a job. Rendering and studio preparation get the
# class with many cores; short re-encodes and edits get the small one.
JOB_POOLS: dict[str, str] = {
    "render_video_task": HEAVY_POOL,
    "prepare_editor": HEAVY_POOL,
    "export_editor": HEAVY_POOL,
    "combine_editor": HEAVY_POOL,
    "editor_fx_analysis": HEAVY_POOL,
    "fx_clip_job": HEAVY_POOL,
    "export_clip_preset": LIGHT_POOL,
    "apply_editor_export": LIGHT_POOL,
    "task_service_edit": LIGHT_POOL,
    "refresh_youtube_cookies": LIGHT_POOL,
}

# TaskService methods the API may run on Modal (``run_clip_edit``). Each one
# takes the task id first and commits its own edit transaction.
CLIP_EDIT_METHODS = frozenset(
    {"trim_clip", "split_clip", "merge_clips", "update_clip_captions", "update_task_settings"}
)

ATTACH_KEY_PREFIX = "supoclip:modal-call:"
# Longer than the worker's job timeout (3 h), so a retry always finds its call.
ATTACH_TTL_SECONDS = 6 * 3600

_SUBMIT_TIMEOUT_SECONDS = 60
# How long the dispatcher may hold one status request open waiting for a result.
_DEFAULT_POLL_WAIT_SECONDS = 20
# Transport failures (Modal or the network briefly unreachable) tolerated in a
# row while waiting, before the job is failed and left to the queue's retry.
_MAX_TRANSPORT_FAILURE_SECONDS = 10 * 60


class RemoteJobError(RuntimeError):
    """A remote job failed, or Modal could not be reached."""


class RemoteCallFailed(RemoteJobError):
    """The Modal call itself ended without a result (crash, timeout, lost output)."""


def _truthy(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def running_remotely() -> bool:
    return _truthy(os.getenv(REMOTE_ENV), False)


def offloading_enabled() -> bool:
    """True when this machine's media jobs run on Modal (never raises, unlike ``from_env``)."""
    return not running_remotely() and os.getenv("RENDER_BACKEND", "local").strip().lower() == "modal"


@dataclass(frozen=True)
class OffloadSettings:
    url: str
    token: str
    poll_wait_seconds: float
    clip_edits: bool

    @classmethod
    def from_env(cls) -> "OffloadSettings | None":
        """The settings when jobs go to Modal, ``None`` when they run here."""
        if running_remotely():
            return None
        if os.getenv("RENDER_BACKEND", "local").strip().lower() != "modal":
            return None
        url = os.getenv("MODAL_DISPATCH_URL", "").strip().rstrip("/")
        token = os.getenv("MODAL_DISPATCH_TOKEN", "").strip()
        if not url or not token:
            # Rendering here instead would quietly overload a host sized for
            # dispatching only. Fail the job so the misconfiguration shows.
            raise RemoteJobError("RENDER_BACKEND=modal needs MODAL_DISPATCH_URL and MODAL_DISPATCH_TOKEN")
        try:
            wait = float(os.getenv("MODAL_POLL_WAIT_SECONDS", str(_DEFAULT_POLL_WAIT_SECONDS)))
        except ValueError:
            wait = _DEFAULT_POLL_WAIT_SECONDS
        return cls(
            url=url,
            token=token,
            poll_wait_seconds=max(1.0, min(wait, 50.0)),
            clip_edits=_truthy(os.getenv("MODAL_OFFLOAD_CLIP_EDITS"), True),
        )


def _request(settings: OffloadSettings, method: str, path: str, payload: Any = None, *, timeout: float) -> dict:
    response = requests.request(
        method,
        f"{settings.url}{path}",
        json=payload,
        headers={"Authorization": f"Bearer {settings.token}"},
        timeout=timeout,
    )
    if response.status_code >= 400:
        raise RemoteJobError(
            f"Modal dispatcher answered {response.status_code} for {method} {path}: {response.text[:300]}"
        )
    body = response.json()
    if not isinstance(body, dict):
        raise RemoteJobError(f"Modal dispatcher sent an unexpected reply for {method} {path}")
    return body


async def _call(settings: OffloadSettings, method: str, path: str, payload: Any = None, *, timeout: float) -> dict:
    return await asyncio.to_thread(_request, settings, method, path, payload, timeout=timeout)


def rebuild_error(info: Mapping[str, Any]) -> Exception:
    """The remote exception as close to its own type as this process can make it.

    Callers branch on exception types (a ``ValueError`` from an edit is a 400),
    so a class from this code base or the standard library is rebuilt; anything
    else becomes a ``RemoteJobError`` carrying the message.
    """
    message = str(info.get("message") or "Remote job failed")
    module = str(info.get("module") or "")
    name = str(info.get("name") or "")
    if name and "." not in name and (module == "builtins" or module == "src" or module.startswith("src.")):
        try:
            candidate = getattr(importlib.import_module(module), name, None)
        except Exception:  # noqa: BLE001 - an unknown module just means no rebuild
            candidate = None
        if isinstance(candidate, type) and issubclass(candidate, Exception):
            for build in (lambda: candidate(message), lambda: candidate()):
                try:
                    return build()
                except Exception:  # noqa: BLE001 - constructor with other arguments
                    continue
    if info.get("value_error"):
        return ValueError(message)
    return RemoteJobError(f"{name}: {message}" if name else message)


def unwrap(envelope: Mapping[str, Any]) -> Any:
    """The job's return value, or its exception raised here."""
    status = envelope.get("status")
    if status == "ok":
        return envelope.get("result")
    if status == "retry":
        from arq import Retry

        defer = envelope.get("defer")
        raise Retry(defer=float(defer) if isinstance(defer, (int, float)) else None)
    if status == "error":
        raise rebuild_error(envelope.get("error") or {})
    raise RemoteJobError(f"Unexpected remote job reply: {status!r}")


def job_meta(ctx: Mapping[str, Any] | None) -> dict[str, Any]:
    ctx = ctx or {}
    enqueue_time = ctx.get("enqueue_time")
    return {
        "job_id": ctx.get("job_id"),
        "job_try": ctx.get("job_try") or 1,
        "enqueue_time": enqueue_time.timestamp() if hasattr(enqueue_time, "timestamp") else None,
    }


def attach_key(ctx: Mapping[str, Any] | None, name: str) -> str | None:
    job_id = (ctx or {}).get("job_id")
    return f"{ATTACH_KEY_PREFIX}{name}:{job_id}" if job_id else None


async def _forget(redis, key: str | None) -> None:
    if redis is None or not key:
        return
    try:
        await redis.delete(key)
    except Exception:  # noqa: BLE001 - the key expires on its own
        logger.warning("Could not clear %s", key, exc_info=True)


async def _status(settings: OffloadSettings, call_id: str, wait: float) -> dict:
    return await _call(
        settings, "GET", f"/jobs/{call_id}?wait={wait:g}", timeout=wait + _SUBMIT_TIMEOUT_SECONDS
    )


async def _existing_call(settings: OffloadSettings, redis, key: str | None) -> str | None:
    """The Modal call an earlier try of this job started, if it can still deliver."""
    if redis is None or not key:
        return None
    try:
        call_id = await redis.get(key)
    except Exception:  # noqa: BLE001 - start a new call instead
        logger.warning("Could not read %s", key, exc_info=True)
        return None
    if isinstance(call_id, bytes):
        call_id = call_id.decode()
    if not call_id:
        return None
    try:
        state = (await _status(settings, call_id, 0)).get("state")
    except Exception:  # noqa: BLE001 - let the wait loop deal with the transport
        return call_id
    if state in {"running", "done"}:
        return call_id
    await _forget(redis, key)
    return None


async def _wait(settings: OffloadSettings, call_id: str) -> dict:
    failing_since: float | None = None
    while True:
        try:
            reply = await _status(settings, call_id, settings.poll_wait_seconds)
        except (requests.RequestException, RemoteJobError, ValueError) as exc:
            now = time.monotonic()
            failing_since = failing_since or now
            if now - failing_since > _MAX_TRANSPORT_FAILURE_SECONDS:
                raise RemoteJobError(f"Lost contact with Modal call {call_id}: {exc}") from exc
            logger.warning("Checking Modal call %s failed (%s); trying again", call_id, exc)
            await asyncio.sleep(5)
            continue
        failing_since = None
        state = reply.get("state")
        if state == "running":
            continue
        if state == "done":
            envelope = reply.get("envelope")
            if not isinstance(envelope, dict):
                raise RemoteCallFailed(f"Modal call {call_id} returned no result")
            return envelope
        raise RemoteCallFailed(f"Modal call {call_id} {state or 'failed'}: {reply.get('error') or 'no details'}")


async def run_remote(
    name: str,
    args: Sequence[Any] = (),
    kwargs: Mapping[str, Any] | None = None,
    *,
    job: Mapping[str, Any] | None = None,
    redis=None,
    key: str | None = None,
    settings: OffloadSettings | None = None,
) -> Any:
    """Run job ``name`` on Modal and return its result (or raise its error) here."""
    settings = settings or OffloadSettings.from_env()
    if settings is None:
        raise RemoteJobError("Jobs are not offloaded on this machine")
    pool = JOB_POOLS.get(name)
    if pool is None:
        raise RemoteJobError(f"{name} is not a job that runs on Modal")
    call_id = await _existing_call(settings, redis, key)
    if call_id:
        logger.info("%s picked up Modal call %s from an earlier try", name, call_id)
    else:
        reply = await _call(
            settings,
            "POST",
            "/jobs",
            {"name": name, "pool": pool, "args": list(args), "kwargs": dict(kwargs or {}), "job": dict(job or {})},
            timeout=_SUBMIT_TIMEOUT_SECONDS,
        )
        call_id = str(reply.get("call_id") or "")
        if not call_id:
            raise RemoteJobError("Modal dispatcher did not return a call id")
        if redis is not None and key:
            try:
                await redis.set(key, call_id, ex=ATTACH_TTL_SECONDS)
            except Exception:  # noqa: BLE001 - only reattaching after a restart needs it
                logger.warning("Could not remember Modal call %s", call_id, exc_info=True)
        logger.info("%s running on Modal (%s) as call %s", name, pool, call_id)
    try:
        envelope = await _wait(settings, call_id)
    except RemoteCallFailed:
        await _forget(redis, key)
        raise
    # Cancellation (a worker shutting down) keeps the key: the retry reattaches.
    await _forget(redis, key)
    return unwrap(envelope)


async def run_job(name: str, fn: Callable[..., Awaitable[Any]], ctx: dict, *args: Any, **kwargs: Any) -> Any:
    """Run an ARQ job body here, or on Modal when offloading is on."""
    settings = OffloadSettings.from_env()
    if settings is None:
        return await fn(ctx, *args, **kwargs)
    return await run_remote(
        name,
        args,
        kwargs,
        job=job_meta(ctx),
        redis=ctx.get("redis"),
        key=attach_key(ctx, name),
        settings=settings,
    )


def offloadable(name: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Wrap an ARQ job so it runs on Modal when offloading is on.

    ``functools.wraps`` keeps the job's ``__qualname__``, which is the name ARQ
    registers and enqueues it under.
    """
    if name not in JOB_POOLS:
        raise ValueError(f"No Modal pool for job {name}")

    def decorate(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(fn)
        async def job(ctx, *args: Any, **kwargs: Any) -> Any:
            return await run_job(name, fn, ctx, *args, **kwargs)

        return job

    return decorate


async def run_clip_edit(task_service, method: str, *args: Any, **kwargs: Any) -> Any:
    """Run one of the API's clip edits here, or on Modal when offloading is on."""
    if method not in CLIP_EDIT_METHODS:
        raise ValueError(f"{method} is not a clip edit")
    settings = OffloadSettings.from_env()
    if settings is None or not settings.clip_edits:
        return await getattr(task_service, method)(*args, **kwargs)
    # The edit commits in its own session over there. This request's read-only
    # transaction must not sit idle meanwhile (idle_in_transaction timeout).
    await task_service.db.commit()
    return await run_remote("task_service_edit", (method, *args), kwargs, settings=settings)
