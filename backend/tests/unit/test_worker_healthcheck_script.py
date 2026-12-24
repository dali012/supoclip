"""The container health check answers from Redis without importing the worker."""

import subprocess
import sys
from pathlib import Path

from src.workers import healthcheck

SCRIPT = Path(healthcheck.__file__)


class _Redis:
    stored = {}

    def __init__(self, **_options):
        pass

    def get(self, key):
        return self.stored.get(key)

    def close(self):
        pass


def test_healthy_only_while_the_queue_s_worker_reports(monkeypatch):
    monkeypatch.setattr(healthcheck, "Redis", _Redis)
    monkeypatch.setattr(_Redis, "stored", {"supoclip_tasks:health-check": b"j_complete=1"})
    assert healthcheck.main(["healthcheck.py", "supoclip_tasks"]) == 0
    assert healthcheck.main(["healthcheck.py", "supoclip_ai"]) == 1
    assert healthcheck.main(["healthcheck.py"]) == 2


def test_an_unreachable_redis_is_unhealthy(monkeypatch):
    def refuse(**_options):
        raise ConnectionError

    monkeypatch.setattr(healthcheck, "Redis", refuse)
    assert healthcheck.main(["healthcheck.py", "supoclip_tasks"]) == 1


def test_the_media_stack_is_never_imported():
    code = (
        f"import runpy, sys; runpy.run_path({str(SCRIPT)!r});"
        "print([m for m in ('src', 'torch', 'cv2', 'arq') if m in sys.modules])"
    )
    result = subprocess.run([sys.executable, "-P", "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"
