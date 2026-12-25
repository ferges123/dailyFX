# Self-Hosting Guide

This guide is for people who want to run DailyFX on their own network with Immich.

## What You Need
- Docker and Docker Compose
- A running Immich instance
- A strong `APP_SECRET_KEY`

## Repository Layout
- `backend/` runs the API and scheduler
- `frontend/` serves the web UI
- `data/` stores the SQLite database, generated images, and cached examples

## Architecture

```mermaid
flowchart LR
  U[User Browser] -->|HTTP :8439| W[frontend / nginx]
  W -->|/api/* proxy| A["backend API (runs API & Scheduler) :8438"]
  A --> I[Immich]
  A --> D[(data/app.db)]
  A --> R[(data/results/)]
```

- The browser talks to the frontend on port `8439`.
- The frontend proxies API requests to the backend on port `8438`.
- The backend reads and writes persistent state under `data/`.
- The scheduler runs in the background of the backend container so automated runs keep working even if the UI is not open.

## Initial Setup
1. Clone the repository.
2. Copy `.env.example` to `.env`.
3. Generate a strong, unique system-level secret key:

```env
APP_SECRET_KEY=your-generated-secure-key
```

> [!IMPORTANT]
> You must change the default `APP_SECRET_KEY` placeholder (`change-me-generate-a-long-random-secret`) from `.env.example`. If the application runs in production mode (`APP_ENV=production`), the preflight checks will block the startup if the placeholder key is detected.

Optional env values:
- `TZ` sets the timezone used by the containers for timestamps and scheduled jobs.
- `APP_ACCESS_TOKEN` protects the UI and API with a login token.
- `APP_EXTERNAL_URL` helps notification links point to the correct public URL.
- `APP_CONTACT_EMAIL` sets the administrator contact email.
- `CORS_ORIGINS` should include any custom frontend origin you expose.
- `EXAMPLE_ASSET_ID` sets a default preview asset ID.
- `LOG_JSON` enables structured JSON logging when set to `true`.

The bundled `.env.example` is already tuned for Docker-based self-hosting: `APP_ENV=production`, `DATA_DIR=/data`, and `DATABASE_URL=sqlite:////data/app.db`.

## Run It Locally
```bash
docker compose up --build -d
```

On startup, the backend runs a preflight check that validates the loaded configuration (including checking that `APP_SECRET_KEY` is not using the default placeholder in production) and verifies that the data directory and SQLite path are writable before the API and scheduler begin.

The default ports are:
- `8439` for the web UI
- `8438` for the backend API

The frontend nginx container proxies `/api/*` to the backend, so the browser talks to a single origin when you use the published web port.

## First Login & Configuration
- Open `http://localhost:8439`
- If `APP_ACCESS_TOKEN` is set in `.env`, enter that token on the login screen to authenticate.
- Go to the **Settings** tab to configure your Immich URL, Immich API Key, and optional AI API keys (OpenAI, Gemini, OpenRouter, BytePlus for image generation, Xiaomi).
- Per-schedule AI provider/model selection lives in the **Schedules** tab, not in global settings.
- Go to **People**, **Effects**, and **Notifications** tabs to configure presets.
- Go to the **Schedules** tab to schedule automatic generations.
- For a concise explanation of how a run moves from schedule to review, see [How It Works](how-it-works.md).

## Updating
- Pull the latest changes from GitHub
- Redeploy through the guarded wrapper, which refuses to restart the stack while a generation is in flight:

```bash
./scripts/deploy.sh
```

or `make deploy`. The wrapper runs `./dailyfx-agent --preflight-deploy` first (read-only: `data/`
runtime records, `/proc`, and a `SELECT` against the backend tables inside the api container), then
builds, restarts, and waits for api health. A run can start while the images build, so the same check
is repeated directly before the restart. Exit `3` means a host CLI, daemon, or queued run is active;
exit `4` means the check could not be completed — including an api container that exists but is
stopped, whose backend tables the guard cannot read. A block before the build leaves nothing built,
a block after it leaves the images built, and in both cases no container is restarted.

Options: `--preflight-only` (check without deploying), `--no-build` (restart current images),
`--services "api web"`, `--force` (deploy anyway — an in-flight run will be marked failed).

A bare `docker compose up --build -d` still works but skips that guard. The api container marks every
`running` task as failed during startup recovery, so only use it when the preflight reports no work:

```bash
./dailyfx-agent --preflight-deploy   # must exit 0
docker compose up --build -d
```

## Backups
- Back up the entire `data/` directory regularly
- `data/app.db` contains settings, presets, schedules, and history
- `data/results/` contains generated images that are still pending review

## Security Notes
- Do not commit real secrets, API keys, or database files
- If you expose the app outside your LAN, always set `APP_ACCESS_TOKEN`
- Use HTTPS and a reverse proxy if you publish the service to the internet
- Restrict `CORS_ORIGINS` to trusted origins when using a custom domain

### Running as Non-Root / File Permissions
To ensure security, the backend container runs under the unprivileged `nobody` user by default (defined in the [Dockerfile](../backend/Dockerfile)).

However, during local development or self-hosting, when using a bind mount for the `data/` directory (`- ./data:/data`), files created inside the container might be written with different permissions or become owned by root. To prevent this:
1. In [docker-compose.yml](../docker-compose.yml), the `api` service is configured with `user: "${UID:-1000}:${GID:-1000}"`. This maps the container process to your local host user's UID and GID so that files written to `./data` remain owned by you.
2. If you are deploying in a production environment (such as Kubernetes or a hardened server) without bind mounts, the container will run securely as the `nobody` user (UID `65534`).


## Troubleshooting
- If the backend exits immediately, check the logs for the preflight error; it will name the invalid setting or unwritable path.
- If the UI cannot reach Immich, re-check the URL and API key in **Settings**, then rerun the connection test.
- If login loops, confirm the browser token matches `APP_ACCESS_TOKEN` in `.env`.
- If schedules do not run, check that the `api` container is healthy and the schedule is enabled.
- If timestamps look wrong, adjust `TZ` in `.env` and restart the stack.
- For a user-oriented overview of the workflow, see [How It Works](how-it-works.md).
- For API details, see [docs/api.md](api.md).
- For frontend behavior, see [docs/frontend.md](frontend.md).

## CLI Handoff
You can run one scheduled generation and hand the result to an AI agent from the repo root:

```bash
./dailyfx-agent --schedule-id 1 --target agy
```

If you prefer `make`, the same flow is available as:

```bash
make agent SCHEDULE_ID=1 TARGET=agy
```

This orchestrator prepares the run inside Docker, renders the image on the host, validates metadata, and finalizes the run.

For the full technical reference of all CLI flags, custom templates, daemon mode, Vision API details, and log locations, refer to the dedicated [dailyfx-agent documentation](dailyfx-agent.md).


## FAQ

### Can I run this only on my LAN?
Yes. Keep `APP_ACCESS_TOKEN` enabled and expose only the ports you need on your local network. No public DNS or cloud service is required.

### Do I need AI keys?
No. They are only required for AI-based image effects. The rest of the app works with Immich alone.

### Where are my generated images stored?
Generated images live in `data/results/` until they are accepted, rejected, or cleaned up by the retention job.

### Can I use my own domain?
Yes. Put DailyFX behind a reverse proxy and set `APP_EXTERNAL_URL` so notification links point to the correct address.

### What should I back up?
Back up `data/app.db` and `data/results/`. If you want to preserve all runtime state, back up the entire `data/` directory.

### Why do I see a login screen?
Your backend has `APP_ACCESS_TOKEN` enabled. Enter the same token in the browser to unlock the UI.
