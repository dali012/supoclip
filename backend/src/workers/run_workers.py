"""Start the video worker and, by default, the cron worker.

Production deploy runs ``docker compose up --no-build`` for backend, worker,
and frontend. Cron jobs have to survive that command, and they have to stay
off the video queue. This module is the worker container's command: one
process renders, a second drains ``supoclip_cron``.

With ``RENDER_BACKEND=modal`` the video worker only waits on Modal, so both
workers share one process (``combined.py``) instead of each loading the media
code. ``WORKER_SINGLE_PROCESS=true|false`` overrides that.

Set ``EMBED_CRON_WORKER=0`` when the optional Compose ``cron-worker`` service
(profile ``cron``) is running instead. A stable cron job id makes running
both safe, but one scheduler is enough.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

from ..render_offload import offloading_enabled

COMBINED_WORKER = "src.workers.combined"
VIDEO_WORKER = "src.workers.tasks.WorkerSettings"
CRON_WORKER = "src.workers.cron_worker.CronWorkerSettings"


def embed_cron_worker(value: str | None = None) -> bool:
    raw = os.getenv("EMBED_CRON_WORKER", "1") if value is None else value
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def worker_settings(embed_cron: bool | None = None) -> list[str]:
    settings = [VIDEO_WORKER]
    if embed_cron_worker() if embed_cron is None else embed_cron:
        settings.append(CRON_WORKER)
    return settings


def single_process() -> bool:
    """Whether the video and cron workers run in one process."""
    raw = os.getenv("WORKER_SINGLE_PROCESS", "").strip().lower()
    if raw:
        return raw not in {"0", "false", "no", "off"}
    # A render on this machine must not hold up the schedules, nor take them down with it.
    return offloading_enabled()


def worker_commands() -> list[list[str]]:
    settings = worker_settings()
    if len(settings) > 1 and single_process():
        return [[sys.executable, "-m", COMBINED_WORKER]]
    return [[sys.executable, "-m", "arq", name] for name in settings]


def main() -> int:
    commands = worker_commands()
    children = [subprocess.Popen(command) for command in commands]
    stopping = False

    def stop(signum, _frame) -> None:
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                child.send_signal(signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    exit_code = 0
    while any(child.poll() is None for child in children):
        finished = [child for child in children if child.returncode not in (None, 0)]
        if finished and not stopping:
            exit_code = finished[0].returncode or 1
            stop(signal.SIGTERM, None)
        alive = [child for child in children if child.poll() is None]
        if not alive:
            break
        try:
            alive[0].wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
    for child in children:
        if child.returncode not in (None, 0):
            return child.returncode or exit_code or 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
