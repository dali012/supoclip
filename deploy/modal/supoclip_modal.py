"""SupoClip's heavy processing on Modal. Read docs/modal-render.md first.

Deploy from the repository root, with the Modal CLI logged in:

    modal deploy deploy/modal/supoclip_modal.py

Five pieces:

- ``HeavyRenderer``: video generation, studio preparation, exports. CPU only:
  Modal's GPU containers do not expose NVIDIA's video encoder, so ffmpeg would
  leave a GPU idle. Bursts to many cores and is billed for what it uses.
- ``LightRenderer``: short re-encodes and the API's clip edits (trim, split,
  merge, captions, settings re-render).
- ``Whisper``: transcription on a GPU, started only when AssemblyAI fails.
- ``youtube_fetch``: one YouTube download from another region, when YouTube
  refuses the renderer's address (``backend/src/youtube_relay.py``).
- ``dispatch``: the HTTPS endpoint the application host calls
  (``backend/src/render_offload.py``). It starts a call, reports on it and
  cancels it; it never touches the database or the bucket itself.

The renderers run the same job functions as the video worker
(``backend/src/remote_jobs.py``) against the application host's PostgreSQL and
Redis, reached through the TLS gateway (``deploy/modal/gateway``), and the
media bucket (Cloudflare R2 or any S3 API).

Deploy-time settings (environment of the machine running ``modal deploy``):

    SUPOCLIP_MODAL_APP              app name (default supoclip-render)
    SUPOCLIP_MODAL_SECRET           secret with the worker environment (default supoclip-render)
    SUPOCLIP_MODAL_DISPATCH_SECRET  secret with SUPOCLIP_DISPATCH_TOKEN (default supoclip-dispatch)
    SUPOCLIP_MODAL_HEAVY_CPU        cores requested, and the most used, by a heavy container (default 4,16)
    SUPOCLIP_MODAL_HEAVY_MEMORY_MB  memory requested by a heavy container (default 8192; more is billed while used)
    SUPOCLIP_MODAL_HEAVY_MAX        most heavy containers at once (default 4)
    SUPOCLIP_MODAL_HEAVY_MIN        heavy containers kept warm (default 0)
    SUPOCLIP_MODAL_LIGHT_CPU        the same for a light container (default 2,8)
    SUPOCLIP_MODAL_LIGHT_MEMORY_MB  (default 4096)
    SUPOCLIP_MODAL_LIGHT_MAX        (default 4)
    SUPOCLIP_MODAL_LIGHT_MIN        (default 0; 1 makes trims snappy)
    SUPOCLIP_MODAL_WHISPER_GPU      GPU type of the Whisper fallback (default L4)
    SUPOCLIP_MODAL_IDLE_SECONDS     how long an idle light container stays up (default 120: edits come in bursts)
    SUPOCLIP_MODAL_HEAVY_IDLE_SECONDS  the same for a heavy container (default 30)
    SUPOCLIP_MODAL_REGION           optional region, e.g. eu or us-east (close to the VPS)
    SUPOCLIP_MODAL_RENDER_REGION    region of the renderers only (default: the one above)
    SUPOCLIP_MODAL_YOUTUBE_REGIONS  regions of youtube_fetch, tried together (default "us-south us-east us-central us-west";
                                    YouTube refuses some clouds, and regions differ in which they use: docs/modal-render.md)
    SUPOCLIP_MODAL_WHISPER_MODELS   Whisper models baked into the image (default "small turbo":
                                    small checks word times at each cut, turbo is the transcription fallback)
"""

# No ``from __future__ import annotations``: FastAPI must see the real
# ``Request``/``Header`` types, which the dispatcher imports inside its function.
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import modal

_HERE = Path(__file__).resolve()
# deploy/modal/supoclip_modal.py -> repository root. Inside a container the file
# sits at /root and nothing below is read from disk.
REPO = _HERE.parents[2] if len(_HERE.parents) > 2 else Path("/")
BACKEND = REPO / "backend"


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or "").strip() or default


APP_NAME = _env("SUPOCLIP_MODAL_APP", "supoclip-render")
RENDER_SECRET = _env("SUPOCLIP_MODAL_SECRET", "supoclip-render")
DISPATCH_SECRET = _env("SUPOCLIP_MODAL_DISPATCH_SECRET", "supoclip-dispatch")


def _cores(name: str, default: str) -> tuple[float, float]:
    request, _, limit = _env(name, default).partition(",")
    return float(request), max(float(request), float(limit or request))


HEAVY_CPU = _cores("SUPOCLIP_MODAL_HEAVY_CPU", "4,16")
HEAVY_MEMORY_MB = int(_env("SUPOCLIP_MODAL_HEAVY_MEMORY_MB", "8192"))
HEAVY_MAX = int(_env("SUPOCLIP_MODAL_HEAVY_MAX", "4"))
HEAVY_MIN = int(_env("SUPOCLIP_MODAL_HEAVY_MIN", "0"))
LIGHT_CPU = _cores("SUPOCLIP_MODAL_LIGHT_CPU", "2,8")
LIGHT_MEMORY_MB = int(_env("SUPOCLIP_MODAL_LIGHT_MEMORY_MB", "4096"))
LIGHT_MAX = int(_env("SUPOCLIP_MODAL_LIGHT_MAX", "4"))
LIGHT_MIN = int(_env("SUPOCLIP_MODAL_LIGHT_MIN", "0"))
WHISPER_GPU = _env("SUPOCLIP_MODAL_WHISPER_GPU", "L4")
LIGHT_IDLE_SECONDS = int(_env("SUPOCLIP_MODAL_IDLE_SECONDS", "120"))
HEAVY_IDLE_SECONDS = int(_env("SUPOCLIP_MODAL_HEAVY_IDLE_SECONDS", "30"))
REGION = (os.environ.get("SUPOCLIP_MODAL_REGION") or "").strip()
RENDER_REGION = (os.environ.get("SUPOCLIP_MODAL_RENDER_REGION") or "").strip() or REGION
YOUTUBE_REGIONS = _env("SUPOCLIP_MODAL_YOUTUBE_REGIONS", "us-south us-east us-central us-west").replace(",", " ").split()
WHISPER_MODELS = [m for m in _env("SUPOCLIP_MODAL_WHISPER_MODELS", "small turbo").replace(",", " ").split() if m]

# Longer than the video worker's 3 h job timeout: the worker gives up first.
JOB_TIMEOUT_SECONDS = 4 * 3600
DENO_VERSION = "2.9.8"  # Same pin as backend/Dockerfile.
# The PO token server for yt-dlp. Same version as the bgutil-ytdlp-pot-provider plugin in backend/pyproject.toml.
BGUTIL_VERSION = "2.0.2"
BGUTIL_SERVER = "/opt/bgutil/server"
BGUTIL_PORT = 4416
SCRATCH = "/tmp/supoclip"

# What backend/Dockerfile installs, plus stunnel for the database gateway.
APT_PACKAGES = [
    "ffmpeg",
    "tesseract-ocr",
    "tesseract-ocr-eng",
    "curl",
    "git",
    "unzip",
    "fonts-noto-core",
    "fonts-noto-cjk",
    "fonts-noto-color-emoji",
    "fontconfig",
    "stunnel4",
]

_whisper_downloads = [
    "python -c \"import os, whisper; whisper._download(whisper._MODELS['%s'], "
    "os.path.join(os.path.expanduser('~'), '.cache', 'whisper'), False)\"" % model
    for model in WHISPER_MODELS
]

render_image = (
    modal.Image.from_registry("python:3.11.17-slim-trixie")
    .apt_install(*APT_PACKAGES)
    .run_commands("fc-cache -f", f"curl -fsSL https://deno.land/install.sh | sh -s v{DENO_VERSION}")
    .env({
        "DENO_DIR": "/root/.deno",
        "PATH": "/root/.deno/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    })
    .run_commands(
        f"git clone --quiet --depth 1 --branch {BGUTIL_VERSION}"
        " https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil",
        f"cd {BGUTIL_SERVER} && deno install --allow-scripts=npm:canvas --frozen",
    )
    .pip_install("uv")
    # The backend's locked dependencies with CUDA torch, installed into the
    # image's Python (the one Modal runs), not a virtualenv.
    .add_local_file(BACKEND / "pyproject.toml", "/build/pyproject.toml", copy=True)
    .add_local_file(BACKEND / "uv.lock", "/build/uv.lock", copy=True)
    .add_local_file(BACKEND / "README.md", "/build/README.md", copy=True)
    .run_commands(
        "cd /build && uv export --frozen --no-dev --extra cuda --no-hashes --no-emit-project"
        " --output-file /build/requirements.txt",
        "uv pip install --system --requirement /build/requirements.txt",
    )
    .run_commands(*_whisper_downloads)
    # The dynamic-edits renderer's pinned npm cache, baked like the Dockerfile does.
    .add_local_file(BACKEND / "src/fx_runtime/deno.json", "/app/src/fx_runtime/deno.json", copy=True)
    .add_local_file(BACKEND / "src/fx_runtime/deno.lock", "/app/src/fx_runtime/deno.lock", copy=True)
    .run_commands("cd /app/src/fx_runtime && deno install --frozen")
    .env({
        "PYTHONPATH": "/app",
        "PYTHONUNBUFFERED": "1",
        "SUPOCLIP_RENDER_REMOTE": "1",
        "SUPOCLIP_SERVICE": "modal-render",
        "TEMP_DIR": SCRATCH,
        "MEDIA_STORAGE": "s3",
        "FX_LIBRARY_DIR": "/app/fx_library",
        "FFMPEG_VIDEO_ENCODER": "libx264",
        "EMBED_CRON_WORKER": "0",
        "YOUTUBE_POT_PROVIDER_URL": f"http://127.0.0.1:{BGUTIL_PORT}",
        # AssemblyAI (or Soniox) first; when it fails, the Whisper class below.
        "TRANSCRIPTION_FALLBACK": "whisper",
        "WHISPER_MODEL_SIZE": "turbo",
        "SUPOCLIP_WHISPER_APP": APP_NAME,
        "SUPOCLIP_YOUTUBE_FETCH_APP": APP_NAME,
        "SUPOCLIP_YOUTUBE_FETCH_FUNCTIONS": " ".join(f"youtube_fetch_{region}" for region in YOUTUBE_REGIONS),
    })
    .workdir("/app")
    .add_local_dir(REPO / "frontend/src/lib/fx/core", "/frontend/src/lib/fx/core", copy=True)
    .add_local_dir(BACKEND / "fonts", "/app/fonts", copy=True)
    .add_local_dir(BACKEND / "transitions", "/app/transitions", copy=True)
    .add_local_dir(BACKEND / "fx_library", "/app/fx_library", copy=True)
    .add_local_file(BACKEND / "LICENSE", "/app/LICENSE", copy=True)
    .add_local_dir(
        BACKEND / "src",
        "/app/src",
        copy=True,
        ignore=["**/__pycache__", "**/*.pyc", "**/node_modules"],
    )
)

dispatch_image = modal.Image.debian_slim(python_version="3.11").pip_install("fastapi[standard]>=0.115,<1")

app = modal.App(APP_NAME)

_region = {"region": REGION} if REGION else {}
_render_region = {"region": RENDER_REGION} if RENDER_REGION else {}


# --- Database gateway ---------------------------------------------------------

def _wait_for_port(port: int, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            if time.monotonic() > deadline:
                raise RuntimeError(f"Nothing opened 127.0.0.1:{port}")
            time.sleep(0.2)


def start_gateway() -> None:
    """Put the application host's Redis and PostgreSQL on this container's loopback.

    stunnel with a pre-shared key (TLS 1.2 PSK) to ``deploy/modal/gateway`` on
    the VPS. Neither database is exposed without it. Off when
    ``SUPOCLIP_GATEWAY_HOST`` is empty (Redis and PostgreSQL reachable some other way).
    """
    host = (os.environ.get("SUPOCLIP_GATEWAY_HOST") or "").strip()
    if not host:
        return
    psk = (os.environ.get("SUPOCLIP_GATEWAY_PSK") or "").strip()
    if len(psk) < 32:
        raise RuntimeError("SUPOCLIP_GATEWAY_PSK must be at least 32 characters")
    binary = shutil.which("stunnel") or shutil.which("stunnel4")
    if not binary:
        raise RuntimeError("stunnel is not installed in the image")
    # The server names route a gateway that shares port 443 with the web proxy; a gateway on its own ports ignores them.
    routes = [
        ("redis", int(_env("SUPOCLIP_GATEWAY_LOCAL_REDIS_PORT", "6379")),
         int(_env("SUPOCLIP_GATEWAY_REDIS_PORT", "443")), "redis.supoclip-gateway.internal"),
        ("postgres", int(_env("SUPOCLIP_GATEWAY_LOCAL_POSTGRES_PORT", "5432")),
         int(_env("SUPOCLIP_GATEWAY_POSTGRES_PORT", "443")), "postgres.supoclip-gateway.internal"),
    ]
    directory = Path("/tmp/stunnel")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    secrets_file = directory / "psk.txt"
    secrets_file.write_text(f"supoclip:{psk}\n")
    secrets_file.chmod(0o600)
    lines = [
        "foreground = yes",
        "pid =",
        "debug = warning",
        "sslVersion = TLSv1.2",
        "ciphers = PSK",
        f"PSKsecrets = {secrets_file}",
        "PSKidentity = supoclip",
        "socket = l:TCP_NODELAY=1",
        "socket = r:TCP_NODELAY=1",
    ]
    for name, local_port, remote_port, server_name in routes:
        lines += [
            "", f"[{name}]", "client = yes", f"accept = 127.0.0.1:{local_port}",
            f"connect = {host}:{remote_port}", f"sni = {server_name}",
        ]
    config = directory / "stunnel.conf"
    config.write_text("\n".join(lines) + "\n")
    subprocess.Popen([binary, str(config)])
    for _, local_port, _, _ in routes:
        _wait_for_port(local_port, 15)


def start_pot_provider() -> None:
    """The PO token server yt-dlp asks, on this container's loopback only (it has no authentication)."""
    subprocess.Popen(
        ["deno", "run", "--allow-env", "--allow-net", "--allow-ffi=.", "--allow-read=.", "../src/main.ts",
         "--port", str(BGUTIL_PORT)],
        cwd=f"{BGUTIL_SERVER}/node_modules",
        # It needs nothing from the job's environment, which holds every credential.
        env={name: os.environ[name] for name in ("PATH", "HOME", "DENO_DIR") if name in os.environ},
        stdout=subprocess.DEVNULL,
    )


# --- Renderers ------------------------------------------------------------------

class _Runner:
    """Shared by both renderer classes: one Redis pool and one scratch sweeper per container."""

    def _setup(self) -> None:
        # The job environment is fixed whatever the secret says.
        os.environ["SUPOCLIP_RENDER_REMOTE"] = "1"
        os.environ["MEDIA_STORAGE"] = "s3"
        os.environ.setdefault("TEMP_DIR", SCRATCH)
        Path(os.environ["TEMP_DIR"]).mkdir(parents=True, exist_ok=True)
        start_pot_provider()
        start_gateway()
        try:
            _wait_for_port(BGUTIL_PORT, 20)
        except RuntimeError:  # Downloads still have their other ways; without the wait the first one had no token.
            print("The PO token server did not start")
        self._redis = None
        self._lock = None
        self._sweeper = None

    async def _execute(self, name: str, args: list, kwargs: dict, job: dict) -> dict:
        import asyncio

        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._redis is None:
                from arq import create_pool

                from src.workers.redis_settings import arq_redis_settings, use_socket_options
                from src.workers.tasks import _maintain_scratch_forever

                redis = await create_pool(arq_redis_settings())
                await use_socket_options(redis)
                self._redis = redis
                # A warm container runs many jobs; its disk is cleaned like a worker's.
                self._sweeper = asyncio.create_task(_maintain_scratch_forever())
        from src.remote_jobs import execute

        return await execute(self._redis, name, args, kwargs, job)

    async def _close(self) -> None:
        """Before Modal closes the event loop, which would complain about the sweeper still being there."""
        import asyncio

        if self._sweeper is not None:
            self._sweeper.cancel()
            await asyncio.gather(self._sweeper, return_exceptions=True)
        if self._redis is not None:
            await self._redis.aclose()


@app.cls(
    image=render_image,
    cpu=HEAVY_CPU,
    memory=HEAVY_MEMORY_MB,
    timeout=JOB_TIMEOUT_SECONDS,
    secrets=[modal.Secret.from_name(RENDER_SECRET)],
    scaledown_window=HEAVY_IDLE_SECONDS,
    min_containers=HEAVY_MIN,
    max_containers=HEAVY_MAX,
    retries=0,  # The video queue retries, with its own try count.
    **_render_region,
)
class HeavyRenderer(_Runner):
    @modal.enter()
    def start(self) -> None:
        self._setup()

    @modal.exit()
    async def stop(self) -> None:
        await self._close()

    @modal.method()
    async def run(self, name: str, args: list, kwargs: dict, job: dict) -> dict:
        return await self._execute(name, args, kwargs, job)


@app.cls(
    image=render_image,
    cpu=LIGHT_CPU,
    memory=LIGHT_MEMORY_MB,
    timeout=JOB_TIMEOUT_SECONDS,
    secrets=[modal.Secret.from_name(RENDER_SECRET)],
    scaledown_window=LIGHT_IDLE_SECONDS,
    min_containers=LIGHT_MIN,
    max_containers=LIGHT_MAX,
    retries=0,
    **_render_region,
)
@modal.concurrent(max_inputs=4)
class LightRenderer(_Runner):
    @modal.enter()
    def start(self) -> None:
        self._setup()

    @modal.exit()
    async def stop(self) -> None:
        await self._close()

    @modal.method()
    async def run(self, name: str, args: list, kwargs: dict, job: dict) -> dict:
        return await self._execute(name, args, kwargs, job)


# --- Whisper ----------------------------------------------------------------------

@app.cls(
    image=render_image,
    gpu=WHISPER_GPU,
    cpu=2,
    memory=8192,
    timeout=3600,
    scaledown_window=60,
    max_containers=2,
    **_region,
)
class Whisper:
    """The transcription fallback (``_whisper_on_modal_gpu`` in backend/src/media/transcription.py).

    Gets the audio and returns Whisper's result as JSON. No secrets, database or bucket.
    """

    @modal.method()
    def transcribe(self, audio: bytes, suffix: str, model: str, language: str | None) -> str:
        import json
        import tempfile

        from src.media.transcription import run_whisper

        with tempfile.NamedTemporaryFile(suffix=suffix) as file:
            file.write(audio)
            file.flush()
            # Timings are numpy floats.
            return json.dumps(run_whisper(Path(file.name), model, language), default=float)


# --- YouTube ----------------------------------------------------------------------

def youtube_fetch(url: str, video_id: str, max_height: int | None, upload_url: str) -> dict:
    """``fetch`` in backend/src/youtube_relay.py. No secrets: it writes to the one URL it is given."""
    os.environ["MEDIA_STORAGE"] = "local"  # The image says s3, which the settings refuse without a bucket.
    start_pot_provider()
    try:
        _wait_for_port(BGUTIL_PORT, 20)
    except RuntimeError:
        print("The PO token server did not start")
    from src.youtube_relay import fetch

    where = f"{os.environ.get('MODAL_CLOUD_PROVIDER', '')} {os.environ.get('MODAL_REGION', '')}"
    return {**fetch(url, video_id, max_height, upload_url), "where": where}


for _youtube_region in YOUTUBE_REGIONS:
    app.function(
        name=f"youtube_fetch_{_youtube_region}",
        image=render_image,
        cpu=1,
        memory=1024,
        timeout=1800,
        single_use_containers=True,  # Another try should get another address.
        max_containers=8,
        region=_youtube_region,
    )(youtube_fetch)


# --- Dispatcher -------------------------------------------------------------------

def _call_state(exc: Exception) -> tuple[str, str]:
    """How a finished-without-result call is reported to the application host."""
    from modal import exception as modal_exception

    function_timeout = getattr(modal_exception, "FunctionTimeoutError", None)
    output_expired = getattr(modal_exception, "OutputExpiredError", None)
    not_found = getattr(modal_exception, "NotFoundError", None)
    still_running = (TimeoutError, getattr(modal_exception, "TimeoutError", TimeoutError))
    detail = f"{type(exc).__name__}: {exc}"[:2000]
    if function_timeout and isinstance(exc, function_timeout):
        return "failed", detail
    if (output_expired and isinstance(exc, output_expired)) or (not_found and isinstance(exc, not_found)):
        return "lost", detail
    if isinstance(exc, still_running):
        return "running", ""
    return "failed", detail


@app.function(
    image=dispatch_image,
    secrets=[modal.Secret.from_name(DISPATCH_SECRET)],
    scaledown_window=600,
    timeout=150,
    **_region,
)
@modal.concurrent(max_inputs=200)
@modal.asgi_app()
def dispatch():
    import hmac

    from fastapi import FastAPI, Header, HTTPException, Request

    token = (os.environ.get("SUPOCLIP_DISPATCH_TOKEN") or "").strip()
    if len(token) < 32:
        raise RuntimeError("SUPOCLIP_DISPATCH_TOKEN must be at least 32 characters")
    expected = f"Bearer {token}".encode()
    pools = {"heavy": HeavyRenderer, "light": LightRenderer}
    web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def authorize(authorization: str | None) -> None:
        if not authorization or not hmac.compare_digest(authorization.encode(), expected):
            raise HTTPException(status_code=401, detail="Unauthorized")

    @web.get("/health")
    async def health():
        return {"ok": True}

    @web.post("/jobs")
    async def submit(request: Request, authorization: str | None = Header(default=None)):
        authorize(authorization)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected a JSON object")
        name, pool = body.get("name"), body.get("pool")
        args, kwargs, job = body.get("args") or [], body.get("kwargs") or {}, body.get("job") or {}
        if not isinstance(name, str) or pool not in pools:
            raise HTTPException(status_code=400, detail="Unknown job or pool")
        if not isinstance(args, list) or not isinstance(kwargs, dict) or not isinstance(job, dict):
            raise HTTPException(status_code=400, detail="args must be a list, kwargs and job objects")
        call = await pools[pool]().run.spawn.aio(name, args, kwargs, job)
        return {"call_id": call.object_id}

    @web.get("/jobs/{call_id}")
    async def status(call_id: str, wait: float = 0, authorization: str | None = Header(default=None)):
        authorize(authorization)
        wait = max(0.0, min(float(wait), 50.0))
        try:
            call = modal.FunctionCall.from_id(call_id)
        except Exception as exc:  # noqa: BLE001
            return {"state": "lost", "error": f"Unknown call: {exc}"[:500]}
        try:
            envelope = await call.get.aio(timeout=wait)
        except Exception as exc:  # noqa: BLE001 - reported, never raised to the caller
            state, detail = _call_state(exc)
            return {"state": state, "error": detail} if detail else {"state": state}
        return {"state": "done", "envelope": envelope}

    @web.post("/jobs/{call_id}/cancel")
    async def cancel(call_id: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            await modal.FunctionCall.from_id(call_id).cancel.aio()
        except Exception as exc:  # noqa: BLE001
            return {"cancelled": False, "error": str(exc)[:500]}
        return {"cancelled": True}

    return web
