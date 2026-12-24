"""The video and cron workers in one process: ``python -m src.workers.combined``.

For a host whose media jobs run on Modal (``run_workers.single_process``). Each
worker keeps its own queue, slots and health key. When either one stops, both
do, and the container restarts.
"""

import asyncio
import os
import signal

from arq.worker import Worker, create_worker

from ..observability import configure_logging


def settings_classes() -> list[type]:
    service = os.environ.get("SUPOCLIP_SERVICE")
    from .tasks import WorkerSettings
    from .cron_worker import CronWorkerSettings  # Names the process "cron-worker" while it loads.

    if service is None:
        os.environ.pop("SUPOCLIP_SERVICE", None)
    else:
        os.environ["SUPOCLIP_SERVICE"] = service
    configure_logging()
    return [WorkerSettings, CronWorkerSettings]


async def run(workers: list[Worker]) -> int:
    """Run every worker until a signal (0) or until one of them ends by itself (1)."""
    signals: list[int] = []

    def stop(signum: int) -> None:
        signals.append(signum)
        for worker in workers:
            worker.handle_sig(signal.Signals(signum))

    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        # Each worker installed its own handler, and only the last one would be called.
        loop.add_signal_handler(signum, stop, signum)
    runs = [asyncio.create_task(worker.async_run()) for worker in workers]
    try:
        await asyncio.wait(runs, return_when=asyncio.FIRST_COMPLETED)
        if not signals:
            for worker in workers:
                worker.handle_sig(signal.SIGTERM)
        results = await asyncio.gather(*runs, return_exceptions=True)
    finally:
        for worker in workers:
            await worker.close()
    for error in results:
        if isinstance(error, Exception):  # Not CancelledError, which is how a stopped worker ends.
            raise error
    return 0 if signals else 1


async def main() -> int:
    return await run([create_worker(settings) for settings in settings_classes()])


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
