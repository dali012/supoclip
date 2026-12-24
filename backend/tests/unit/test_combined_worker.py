"""The video and cron workers as one process, for a host whose renders run on Modal."""

import asyncio
import os
import signal
import subprocess
import sys

import pytest

from src.workers import combined, run_workers


class FakeWorker:
    def __init__(self, ends=None):
        self.ends, self.stopped, self.closed = ends, asyncio.Event(), False

    async def async_run(self):
        if isinstance(self.ends, Exception):
            raise self.ends
        if self.ends is None:
            await self.stopped.wait()
            raise asyncio.CancelledError  # How arq's worker ends after a signal.

    def handle_sig(self, _signum):
        self.stopped.set()

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_a_signal_stops_both_workers():
    workers = [FakeWorker(), FakeWorker()]
    asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
    assert await asyncio.wait_for(combined.run(workers), 5) == 0
    assert all(w.stopped.is_set() and w.closed for w in workers)


@pytest.mark.asyncio
async def test_a_worker_that_ends_by_itself_takes_the_other_down_for_a_restart():
    workers = [FakeWorker(), FakeWorker(ends=True)]
    assert await asyncio.wait_for(combined.run(workers), 5) == 1
    assert workers[0].stopped.is_set() and workers[0].closed


@pytest.mark.asyncio
async def test_a_crash_is_reported():
    workers = [FakeWorker(), FakeWorker(ends=ConnectionError("redis"))]
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(combined.run(workers), 5)
    assert all(w.closed for w in workers)


@pytest.mark.parametrize("backend, override, cron, processes", [
    ("local", "", "1", 2), ("modal", "", "1", 1), ("modal", "false", "1", 2),
    ("local", "true", "1", 1), ("modal", "", "0", 1),
])
def test_how_many_processes(monkeypatch, backend, override, cron, processes):
    monkeypatch.setenv("RENDER_BACKEND", backend)
    monkeypatch.delenv("SUPOCLIP_RENDER_REMOTE", raising=False)
    monkeypatch.setenv("WORKER_SINGLE_PROCESS", override)
    monkeypatch.setenv("EMBED_CRON_WORKER", cron)
    commands = run_workers.worker_commands()
    assert len(commands) == processes
    together = [command for command in commands if run_workers.COMBINED_WORKER in command]
    assert bool(together) is (processes == 1 and cron == "1")


def test_both_queues_and_the_video_workers_name():
    code = (
        "import os; from src.workers.combined import settings_classes;"
        "print([c.queue_name for c in settings_classes()], os.environ.get('SUPOCLIP_SERVICE'))"
    )
    env = {**os.environ, "SUPOCLIP_SERVICE": "worker"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert done.stdout.strip().endswith("['supoclip_tasks', 'supoclip_cron'] worker"), done.stderr[-2000:]


def test_the_media_code_loads_without_torch():
    code = "import sys, src.video_utils, src.workers.tasks; print('torch' in sys.modules, 'whisper' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.stdout.strip().endswith("False False"), done.stderr[-2000:]
