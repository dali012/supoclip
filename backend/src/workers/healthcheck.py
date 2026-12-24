"""Container health check of an ARQ worker: is its heartbeat in Redis?

``python src/workers/healthcheck.py supoclip_tasks`` exits 0 when the worker of
that queue reported within its ``health_check_interval``.

It answers what ``arq --check`` does without importing the worker. That import
loads the whole media stack (torch, OpenCV), which on a small host takes longer
than the check's timeout and keeps a core busy every 30 seconds. Run by path, and
importing nothing from ``src``, so it stays that way.
"""

import os
import sys

from redis import Redis


def alive(queue: str) -> bool:
    client = Redis(
        host=os.getenv("REDIS_HOST") or "localhost",
        port=int(os.getenv("REDIS_PORT") or 6379),
        password=os.getenv("REDIS_PASSWORD") or None,
        socket_timeout=5,
        socket_connect_timeout=5,
    )
    try:
        return bool(client.get(f"{queue}:health-check"))
    finally:
        client.close()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: healthcheck.py QUEUE", file=sys.stderr)
        return 2
    try:
        if alive(argv[1]):
            return 0
        print(f"No heartbeat from the {argv[1]} worker", file=sys.stderr)
    except Exception as error:  # noqa: BLE001 - any failure means unhealthy
        print(f"Redis unavailable: {type(error).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
