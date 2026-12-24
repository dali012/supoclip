# Images built by GitHub Actions

Building the images takes several gigabytes and most of a small server's cores for ten minutes or
more. `.github/workflows/images.yml` builds them on GitHub instead, pushes them to `ghcr.io`, and
the server only pulls. Without this setup `docker compose up -d --build` works as before.

The workflow is made for a server whose jobs run [on Modal](./modal-render.md): its backend image has
no torch, Whisper or speech model (`BACKEND_WHISPER=false`).

## Setting it up

1. In the repository's **Actions** tab, enable workflows (GitHub turns them off in a fork).
2. Under **Settings → Secrets and variables → Actions → Variables**, add:

   | Variable | Value |
   | --- | --- |
   | `PUBLISH_IMAGES` | `true` |
   | `APP_HOST_LENGTH` | number of characters in the host of `NEXT_PUBLIC_APP_URL` (`clips.example.com` is 17) |
   | `API_HOST_LENGTH` | the same for `NEXT_PUBLIC_API_URL` |
   | `SELF_HOST` | only if it is `false` on the server |

3. Run the **Images** workflow once by hand, or push to `main`. It publishes
   `ghcr.io/<owner>/<repo>-frontend`, `-backend`, `-mcp`, `-postgres` and `-modal-gateway`, tagged `main` and
   with the commit.
4. On the server, set the images and pull them:

   ```sh
   FRONTEND_IMAGE=ghcr.io/<owner>/<repo>-frontend:main
   BACKEND_IMAGE=ghcr.io/<owner>/<repo>-backend:main
   MCP_IMAGE=ghcr.io/<owner>/<repo>-mcp:main
   POSTGRES_IMAGE=ghcr.io/<owner>/<repo>-postgres:main
   MODAL_GATEWAY_IMAGE=ghcr.io/<owner>/<repo>-modal-gateway:main
   ```

   ```sh
   docker compose pull && docker compose up -d
   ```

   In Coolify, add them to the resource's environment and set its **Custom Build Command** to
   `docker compose pull`. Wait for the workflow to finish before deploying a new commit.

If the packages are private, log the server in to `ghcr.io` with a token that may read packages.

To go back to an earlier version, put a commit's tag in place of `main`. To build on the server again,
remove the variables and the build command.

## What the images contain

Nothing private: no environment file is copied in. Next.js writes `NEXT_PUBLIC_APP_URL` and
`NEXT_PUBLIC_API_URL` into the frontend's files, so the published image is built with made-up hosts, and
`frontend/public-hosts.cjs` puts the real ones in when the container starts. That is why the workflow
needs their lengths, and why both must be `https` and at least 17 characters long. The container refuses to
start when a length does not match.

The other `NEXT_PUBLIC_*` build settings (prices, analytics keys) have the Dockerfile's defaults. If yours
differ, add them to the workflow's frontend build arguments, or build the frontend on the server.
