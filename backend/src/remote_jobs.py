"""What a Modal render container runs for the application host (docs/modal-render.md).

``deploy/modal/supoclip_modal.py`` calls ``execute`` with a job name, its JSON
arguments and the ARQ job's id and try number, sent by ``render_offload``.
The job function is the same one the video worker would run itself; its
``ctx`` is rebuilt here around this container's own Redis pool.

The reply is an envelope, never an exception, so the type of an error and an
ARQ ``Retry`` survive the trip back as data:

- ``{"status": "ok", "result": ...}``
- ``{"status": "retry", "defer": seconds | None}``
- ``{"status": "error", "error": {"module", "name", "message", "value_error"}}``
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from .render_offload import CLIP_EDIT_METHODS

logger = logging.getLogger(__name__)

Job = Callable[..., Awaitable[Any]]


async def task_service_edit(ctx: dict, method: str, *args: Any, **kwargs: Any) -> Any:
    """One of the API's clip edits, in its own session (it commits its own transaction)."""
    if method not in CLIP_EDIT_METHODS:
        raise ValueError(f"{method} is not a clip edit")
    from .database import AsyncSessionLocal
    from .services.task_service import TaskService

    async with AsyncSessionLocal() as db:
        return await getattr(TaskService(db), method)(*args, **kwargs)


def registry() -> dict[str, Job]:
    """Job name -> the function that does the work. Imported lazily: it pulls in the media pipeline."""
    from .services.clip_export_service import export_clip_preset
    from .services.editor_fx_analysis import editor_fx_analysis
    from .services.editor_service import apply_editor_export, combine_editor, export_editor, prepare_editor
    from .services.fx_clip_jobs import fx_clip_job
    from .workers.tasks import render_video_task
    from .youtube_cookies import refresh_youtube_cookies

    return {
        "render_video_task": render_video_task,
        "prepare_editor": prepare_editor,
        "export_editor": export_editor,
        "apply_editor_export": apply_editor_export,
        "combine_editor": combine_editor,
        "editor_fx_analysis": editor_fx_analysis,
        "fx_clip_job": fx_clip_job,
        "export_clip_preset": export_clip_preset,
        "task_service_edit": task_service_edit,
        "refresh_youtube_cookies": refresh_youtube_cookies,
    }


def describe_error(exc: BaseException) -> dict[str, Any]:
    cls = type(exc)
    return {
        "module": cls.__module__,
        "name": cls.__qualname__,
        "message": str(exc)[:4000],
        "value_error": isinstance(exc, ValueError),
    }


def job_context(redis, job: Mapping[str, Any] | None) -> dict[str, Any]:
    job = job or {}
    enqueue_time = job.get("enqueue_time")
    try:
        job_try = max(1, int(job.get("job_try") or 1))
    except (TypeError, ValueError):
        job_try = 1
    return {
        "redis": redis,
        "job_id": job.get("job_id"),
        "job_try": job_try,
        "enqueue_time": (
            datetime.fromtimestamp(float(enqueue_time), tz=timezone.utc)
            if isinstance(enqueue_time, (int, float))
            else None
        ),
        "remote": True,
    }


async def load_runtime_settings() -> None:
    """Settings admins change at runtime, as the API and the video worker load them.

    The video worker loads them before every render; a Modal container has no
    other moment to, and its jobs would otherwise run on the defaults.
    """
    from .database import AsyncSessionLocal
    from .runtime_settings import load_runtime_settings_cache

    async with AsyncSessionLocal() as db:
        await load_runtime_settings_cache(db)
        await db.commit()


def _json_safe(value: Any) -> Any:
    from fastapi.encoders import jsonable_encoder

    return jsonable_encoder(value)


async def execute(
    redis,
    name: str,
    args: list | tuple,
    kwargs: Mapping[str, Any],
    job: Mapping[str, Any] | None,
    *,
    jobs: Mapping[str, Job] | None = None,
) -> dict[str, Any]:
    from arq import Retry

    fn = (jobs if jobs is not None else registry()).get(name)
    if fn is None:
        return {
            "status": "error",
            "error": {"module": "builtins", "name": "LookupError", "message": f"Unknown job {name}"},
        }
    ctx = job_context(redis, job)
    try:
        if jobs is None:
            await load_runtime_settings()
        result = await fn(ctx, *list(args or ()), **dict(kwargs or {}))
    except Retry as retry:
        defer_ms = getattr(retry, "defer_score", None)
        return {"status": "retry", "defer": defer_ms / 1000 if isinstance(defer_ms, (int, float)) else None}
    except Exception as exc:  # noqa: BLE001 - sent back to the worker that queued the job
        logger.exception("Remote job %s failed", name)
        return {"status": "error", "error": describe_error(exc)}
    return {"status": "ok", "result": _json_safe(result)}
