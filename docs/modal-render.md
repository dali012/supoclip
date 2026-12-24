# Heavy processing on Modal

With `RENDER_BACKEND=modal`, the application host (for example a small VPS run
by Coolify) keeps the web app, the API, PostgreSQL, Redis and the queue, and
sends every heavy media job to [Modal](https://modal.com) containers, billed by
the second. Uploaded videos go from the browser straight to the media bucket
(Cloudflare R2 here), and Modal reads them from there.

Read [render-worker.md](./render-worker.md) first: a Modal container is a video
worker on another machine. It shares PostgreSQL, Redis and the bucket with the
application host and nothing else.

## What runs where

| Work | Where |
|---|---|
| Web app, API, auth, billing, SSE progress, ZIP downloads | Application host |
| Queue admission, per-account render slots, cancellation flags | Application host (Redis) |
| Scheduler (`supoclip_cron`), AI edit worker, social publishing | Application host |
| Download, transcription, analysis, clip rendering (`render_video_task`) | Modal, heavy class |
| Whisper, when AssemblyAI fails | Modal, GPU, started on demand |
| Studio prepare / export / combine, dynamic-edits analysis and re-renders | Modal, heavy class |
| Preset exports, applying a studio export | Modal, light class |
| Trim, split, merge, caption edits, "apply settings to all clips" | Modal, light class |
| Uploads | Browser → bucket (presigned multipart), never through the host |

The video worker on the application host stays the only consumer of
`supoclip_tasks`. For each media job it does what it always did up to the
render (admission, render slot, upload check), then calls the Modal app's
dispatcher and waits. The job function itself runs in Modal with a context
rebuilt from the ARQ job's id and try number (`backend/src/remote_jobs.py`),
so progress, cancellation, retries and dead letters behave as before.

A Modal call outlives the worker that started it. Its id is kept in Redis under
the ARQ job id, so when a deploy restarts the worker, the job's retry picks up
the call that is still rendering instead of starting the video again.

The API's own clip edits are sent the same way and wait for their result
(`render_offload.run_clip_edit`). Set `MODAL_OFFLOAD_CLIP_EDITS=false` to keep
them on the application host.

Code: `backend/src/render_offload.py` (application side),
`backend/src/remote_jobs.py` (Modal side), `deploy/modal/supoclip_modal.py`
(the Modal app), `deploy/modal/gateway/` (database gateway).

## How Modal reaches PostgreSQL and Redis

Modal's addresses change, so the databases can't be limited to them by
firewall. The `modal-gateway` service in `docker-compose.yml` is stunnel with a
pre-shared key (TLS 1.2 PSK): it only completes a handshake with a client that
holds `MODAL_GATEWAY_PSK`. Behind Traefik, as on Coolify, it needs no port of its
own: Traefik passes connections on 443 for `redis.supoclip-gateway.internal` and
`postgres.supoclip-gateway.internal` (TLS server names, not DNS records) through
to it without decrypting them. Every Modal container runs the matching stunnel client and
sees Redis and PostgreSQL on its own loopback (`127.0.0.1:6379` and
`127.0.0.1:5432`). The databases' own passwords still apply behind it.

Without `MODAL_GATEWAY_PSK` the gateway stays idle, so a normal install is not
affected.

## Setting it up

### 1. Cloudflare R2

1. Create a bucket (for example `supoclip-media`).
2. Create an R2 API token with **Object Read & Write** on that bucket only.
   Note the access key id, the secret and the S3 endpoint
   `https://<account-id>.r2.cloudflarestorage.com`.
3. Add a CORS policy so browsers can upload parts and play media directly
   (replace the origin with the app's URL):

   ```json
   [
     {
       "AllowedOrigins": ["https://app.example.com"],
       "AllowedMethods": ["GET", "HEAD", "PUT"],
       "AllowedHeaders": ["*"],
       "ExposeHeaders": ["ETag", "Content-Length", "Content-Range"],
       "MaxAgeSeconds": 3600
     }
   ]
   ```

   `ETag` must be exposed: the browser sends each part's ETag back when it
   completes a multipart upload.

### 2. Modal

On any machine with Python (not the VPS, which only needs the URL and token):

```sh
pip install modal
modal setup                      # logs the CLI in to your Modal workspace

# Worker environment: copy deploy/modal/modal.env.example to a private file
# outside the repository and fill it in. The simplest start is the VPS's own
# environment with the addresses changed as the example shows.
modal secret create supoclip-render --from-dotenv /path/to/modal.env

# Dispatcher token, at least 32 characters. Keep the value for the VPS.
modal secret create supoclip-dispatch SUPOCLIP_DISPATCH_TOKEN="$(openssl rand -hex 32)"

# From the repository root:
modal deploy deploy/modal/supoclip_modal.py
```

`modal deploy` prints the dispatcher's URL, for example
`https://<workspace>--supoclip-render-dispatch.modal.run`. Check it with
`curl <url>/health`.

The first deploy builds the image (CUDA wheels, fonts, deno cache, Whisper
model), which takes several minutes. Later deploys only rebuild the layers
whose files changed; the source code is the last one.

Sizing is set at deploy time with environment variables (cores, memory,
containers kept warm, region); they are listed at the top of
`deploy/modal/supoclip_modal.py`. A heavy container asks for 4 cores and may use
16; Modal bills the larger of what was asked and what was used, so waiting for
AssemblyAI costs little and rendering gets the cores. At most 4 run at once, none
is kept warm; an idle one stops after 30 seconds (`SUPOCLIP_MODAL_HEAVY_IDLE_SECONDS`), a light one after two
minutes, because edits come in bursts. Renders have no GPU: Modal does not expose NVIDIA's video encoder
(`libnvidia-encode`), so ffmpeg encodes on the CPU either way. Put the containers in the VPS's region
(`SUPOCLIP_MODAL_REGION`, for example `eu`): every job talks to PostgreSQL and
Redis many times.

### 3. The application host (Coolify)

Set these on the Compose resource, then redeploy:

```sh
# Media bucket (also read by the API to presign uploads and downloads)
MEDIA_STORAGE=s3
MEDIA_S3_BUCKET=supoclip-media
MEDIA_S3_REGION=auto
MEDIA_S3_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
MEDIA_S3_ACCESS_KEY_ID=...
MEDIA_S3_SECRET_ACCESS_KEY=...

# Offloading
RENDER_BACKEND=modal
MODAL_DISPATCH_URL=https://<workspace>--supoclip-render-dispatch.modal.run
MODAL_DISPATCH_TOKEN=<the SUPOCLIP_DISPATCH_TOKEN value>
VIDEO_WORKER_MAX_JOBS=16

# Gateway: the same value as SUPOCLIP_GATEWAY_PSK in the Modal secret
MODAL_GATEWAY_PSK=<openssl rand -hex 32>

# Lighter images: no torch, no Whisper, no speech model
BACKEND_CPU_ONLY=true
BACKEND_WHISPER=false
EDGE_LISTEN_MODEL=
```

The worker container then runs its video and cron workers in one process
(`WORKER_SINGLE_PROCESS`). To build the images on GitHub instead of the VPS, see
[prebuilt images](./prebuilt-images.md).

`SUPOCLIP_GATEWAY_HOST` in the Modal secret must be a name that points straight
at the VPS; a CDN proxy in between does not pass this traffic on.

Without Traefik, set `MODAL_GATEWAY_BIND=0.0.0.0`, open TCP 16379 and 15432 in the
firewall, and use those ports in the Modal secret. Do not publish 6379 or 5432
themselves.

Deploy Modal before switching `RENDER_BACKEND`: a job that finds no dispatcher
fails, and the queue retries it.

## Checking it works

1. `curl <dispatch-url>/health` answers `{"ok": true}`.
2. `docker logs supoclip-modal-gateway` says the gateway is open.
3. Generate from a YouTube link and from an uploaded file. The worker log on
   the VPS shows `render_video_task running on Modal (heavy) as call ...`, and
   the Modal dashboard shows the call and its logs.
4. Open a clip in the studio, export it; trim and split a clip on the task page.
5. Cancel a generation while it is processing: the Modal call stops at its next
   cancellation check.

## Limits and notes

- **Projects from before the switch to the bucket.** Their clips are files on
  the VPS disk. They still play, but a Modal container cannot open them, so
  editing or re-rendering them fails. New projects are entirely in the bucket.
- **YouTube downloads** now come from Modal's addresses, which YouTube treats
  like any datacenter, and it judges them by cloud. In a test on 2026-12-24 every
  Google Cloud container could download without an account, and no AWS or Azure
  one could, whatever the client or PO token. Modal picks the cloud, and what a region
  gets changes within hours: `us-central` was Google Cloud 11 times in 19, and later
  the same day Azure 5 times in 5, while `us-south` was Google Cloud 5 times in 5.
  So the renderers stay near the VPS, and a refused download moves: two
  small `youtube_fetch` containers try it in each of
  `SUPOCLIP_MODAL_YOUTUBE_REGIONS` in turn (default `us-south us-east us-central`). The
  first file comes back through the bucket (`backend/src/youtube_relay.py`). They hold no
  credentials. If all are refused, the stored
  [cookie profiles](./youtube-download.md#cookie-profiles) are next. `MODAL_CLOUD_PROVIDER`
  tells which cloud a container got. Every render container also runs its own PO token
  server on its loopback (the image sets `YOUTUBE_POT_PROVIDER_URL`).
  Copy `YOUTUBE_DATA_API_KEY` to the Modal secret too: a `GOOGLE_API_KEY` made for
  Gemini is usually refused there, and titles then depend on the bot check.
  If downloads still ask to sign in, set `YOUTUBE_PROXY_URL` (a residential
  proxy) or the Apify provider in the Modal secret.
- **Cold starts.** A container that has to start adds roughly 10 to 60 seconds
  before a job begins. Keep one light container warm
  (`SUPOCLIP_MODAL_LIGHT_MIN=1`) if trims and caption edits should answer
  quickly; that one is billed while idle.
- **Transcription.** AssemblyAI (or Soniox) transcribes. When it fails (no
  credit, an outage, a rejected key), the job goes on with Whisper `turbo` on the
  separate GPU container (`TRANSCRIPTION_FALLBACK=whisper`, set in the image). Whisper
  does not label speakers. A recording the provider says has no speech is not
  sent to Whisper, which would invent words. The stored transcript counts as the
  provider's, so a retry reuses it. `TRANSCRIPTION_PROVIDER=whisper` in the Modal
  secret uses Whisper for everything. The size `WHISPER_MODEL_SIZE` names must be
  baked in (`SUPOCLIP_MODAL_WHISPER_MODELS`, default `small turbo`), or each new
  container downloads it first.
- **Database connections.** Each Modal container keeps its own small pool
  (`DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW` in the secret). Keep
  `SUPOCLIP_MODAL_HEAVY_MAX + SUPOCLIP_MODAL_LIGHT_MAX` times that well under
  PostgreSQL's `max_connections`.
- **Same release on both sides.** Redeploy Modal (`modal deploy ...`) whenever
  the backend changes, before or with the VPS. A job sent to an older image
  runs older code.

## Turning it off

Set `RENDER_BACKEND=local` and redeploy the VPS. Jobs run on the VPS worker
again (it needs the full image: unset `BACKEND_CPU_ONLY`, `BACKEND_WHISPER` and
`EDGE_LISTEN_MODEL`). Calls already running on Modal finish there; their
results are still written to the database and the bucket.
