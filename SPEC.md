# deploy-hook — Specification

## 1. Overview

`deploy-hook` is a small Python/Flask HTTP API that runs on a deployment host. GitHub Actions calls it after pushing a new container image to DigitalOcean Container Registry (DOCR). For the named app, the API:

1. Uses `doctl` to find the digest of the latest pushed image.
2. Compares it with the digest of the image the app's local container is running.
3. If they differ, pulls the new image and replaces the running container.

The GitHub workflow builds and pushes the image. `deploy-hook` only does deployment.

```mermaid
sequenceDiagram
    participant GH as GitHub Actions
    participant DOCR as DO Container Registry
    participant API as deploy-hook (Flask)
    participant D as Docker (local)

    GH->>DOCR: docker push <repo>:<tag>
    GH->>API: POST /deploy/<app> (Bearer token)
    API->>API: Authenticate, validate app
    API->>DOCR: doctl registry repository list-tags
    API->>D: docker inspect (current container)
    alt Digest differs
        API->>D: docker pull <repo>@<digest>
        API->>D: Stop/rename old, run new container
        API->>D: Health check (rollback on failure)
        API-->>GH: 200 {status: "deployed"}
    else Digest equal
        API-->>GH: 200 {status: "up_to_date"}
    end
```

## 2. Goals and Non-Goals

**Goals**
- One authenticated endpoint that deploys a configured ("managed") app.
- Idempotent: calling it again when nothing changed does nothing and succeeds.
- Safe: apps come only from an allow-list, no shell interpolation, and only one deploy runs per app at a time.
- Rolls back automatically if the new container fails to start or fails its health check.

**Non-Goals**
- Building images or pushing to the registry. The GitHub workflow does this.
- Orchestrating across multiple hosts (no Kubernetes or Swarm).
- A UI, or multiple users with different permissions.
- Managing databases or migrations. Migrations can run as a container entrypoint concern.

## 3. Terminology

| Term | Meaning |
|---|---|
| Managed app | An app defined in the `deploy-hook` config file. Only managed apps can be deployed. |
| Registry repo | DOCR repository name for the app, e.g. `my-api`. The full image ref is `registry.digitalocean.com/<registry>/<repo>`. |
| Tracked tag | The tag the workflow pushes and the API checks. Defaults to `latest`. |
| Remote digest | The `sha256:` manifest digest of the tracked tag in DOCR. |
| Deployed digest | The repo digest of the image used by the running container. |

## 4. API

### 4.1 `POST /deploy/<app_name>`

Triggers a check and, if needed, a deploy for `app_name`.

**Headers**
- `Authorization: Bearer <token>` (required)
- `Content-Type: application/json` (optional; the body is optional)

**Route parameter**
- `app_name` must match `^[a-z0-9][a-z0-9_-]{0,63}$` and be a key in the managed apps config.

**Optional JSON body**
```json
{
  "expected_digest": "sha256:abc...",
  "commit_sha": "0123abcd...",
  "force": false
}
```
- `expected_digest`: the digest the workflow just pushed. If given and it does not match the remote digest from `doctl`, the API returns `409`. This catches the registry being out of date, or a race with another push. It is never used in place of the `doctl` lookup.
- `commit_sha`: added to logs and the response for traceability only.
- `force`: redeploy even if the digests match. Default `false`.

**Responses**

| Status | `status` field | When |
|---|---|---|
| 200 | `deployed` | A new image was deployed and passed its health check. |
| 200 | `up_to_date` | The remote digest equals the deployed digest and `force` is false. |
| 400 | `invalid_request` | Bad `app_name` format or bad JSON body. |
| 401 | `unauthorized` | Missing or invalid Bearer token. Includes a `WWW-Authenticate: Bearer` header. |
| 404 | `unknown_app` | `app_name` is not in the config. |
| 409 | `deploy_in_progress` | A deploy for this app is already running. |
| 409 | `digest_mismatch` | `expected_digest` was given and does not match the registry. |
| 429 | `rate_limited` | Too many failed authentication attempts from this IP. Includes `Retry-After`. |
| 500 | `deploy_failed` | Pull, start, or health check failed. The rollback result is in the body. |
| 502 | `registry_error` | `doctl` failed or returned no tracked tag. |
| 504 | `timeout` | The operation took longer than `deploy_timeout_seconds`. |

**Response body (example)**
```json
{
  "app": "my-api",
  "status": "deployed",
  "previous_digest": "sha256:111...",
  "current_digest": "sha256:222...",
  "image": "registry.digitalocean.com/acme/my-api@sha256:222...",
  "commit_sha": "0123abcd...",
  "rolled_back": false,
  "duration_ms": 18342,
  "request_id": "b6f1c2..."
}
```
On errors the body also has `"error": "<human-readable message>"`. It never contains tokens, environment values, or raw stderr that might hold secrets.

### 4.2 `GET /healthz`

No authentication. Returns `200 {"status": "ok"}` when the process is up. It does not check Docker or `doctl`, so it reveals nothing about apps.

### 4.3 `GET /status/<app_name>` (optional, authenticated)

Returns the deployed digest, remote digest, container state, and the result of the last deploy without changing anything. Useful for debugging.

## 5. Authentication

- The token comes from the environment variable `DEPLOY_HOOK_TOKEN`. The app refuses to start if it is missing or shorter than 32 characters.
- Tokens are compared with `hmac.compare_digest`.
- Optional: per-app tokens (`apps.<name>.token_env`), so a compromised repo secret can only deploy its own app. If an app has a per-app token, only that token is accepted for it.
- Tokens are never logged.
- Rate limiting: after 10 failed attempts from one IP within 60 seconds, return `429 rate_limited` with `Retry-After`. The counter is in memory per gunicorn worker. The `app_name` format is checked before the token, but whether the app exists is only revealed after authentication.

## 6. Configuration

### 6.1 Environment variables

| Variable | Required | Description |
|---|---|---|
| `DEPLOY_HOOK_TOKEN` | yes | Global Bearer token. |
| `DEPLOY_HOOK_CONFIG` | no | Path to the apps config. Default `/etc/deploy-hook/apps.yaml`. |
| `DIGITALOCEAN_ACCESS_TOKEN` | yes | Used by `doctl`. Read-only registry scope is enough. |
| `DOCR_REGISTRY` | yes | DOCR registry name, e.g. `acme`. |
| `DEPLOY_HOOK_LOG_LEVEL` | no | Default `INFO`. |
| `DEPLOY_HOOK_STATE_DIR` | no | State, locks, and history. Default `/var/lib/deploy-hook`. |
| `DEPLOY_HOOK_TRUSTED_PROXIES` | no | Number of reverse proxies whose `X-Forwarded-For` is trusted for the client IP (rate limiting). Default `1`; set `0` if not behind a proxy. |

### 6.2 Apps config (`apps.yaml`)

```yaml
defaults:
  tag: latest
  deploy_timeout_seconds: 300
  health_check:
    type: http            # http | running | none
    path: /health
    timeout_seconds: 60
    interval_seconds: 2
  restart_policy: unless-stopped

apps:
  my-api:
    repository: my-api              # DOCR repo name
    tag: latest
    container_name: my-api
    ports: ["127.0.0.1:8001:8000"]
    env_file: /etc/deploy-hook/env/my-api.env
    volumes: ["/srv/my-api/data:/data"]
    network: web
    labels: {}
    extra_args: []                  # allow-listed docker run flags only
    health_check:
      type: http
      port: 8001                    # host port to probe
      path: /health
    token_env: DEPLOY_TOKEN_MY_API  # optional per-app token
```

- The config is loaded and validated at startup with a schema (e.g. pydantic). Invalid config means the app does not start.
- Changes to the config need a reload (SIGHUP) or a restart. The API never changes config.
- `extra_args` is checked against an allow-list. `--privileged`, `--pid=host`, `-v /:/...`, and similar flags are rejected. Allowed: `--init`, `--read-only`, and `--flag=value` for `--add-host`, `--cap-drop`, `--cpu-shares`, `--cpus`, `--dns`, `--env`, `--hostname`, `--log-driver`, `--log-opt`, `--memory`, `--memory-reservation`, `--memory-swap`, `--pids-limit`, `--shm-size`, `--stop-signal`, `--stop-timeout`, `--tmpfs`, `--ulimit`, `--user`, `--workdir`.
- `volumes` may not bind-mount `/`, `/etc`, `/var`, `/usr`, `/home`, anything under `/proc`, `/sys`, `/dev`, `/boot`, `/root`, `/run`, `/var/run`, `/var/lib/docker`, `/var/lib/deploy-hook`, `/etc/deploy-hook`, or any directory containing the Docker socket. `network: host` is rejected. Label keys starting with `deploy-hook.` are reserved.
- Other per-app settings (also allowed in `defaults`): `restart_policy`, `deploy_timeout_seconds`, `stop_timeout_seconds` (default 20), `keep_images` (default 2). `container_name` defaults to the app name and must be unique.
- `deploy-hook check-config` validates the environment and config and exits. The systemd unit runs it before every reload, so a bad config fails the reload instead of breaking the workers.

## 7. Deployment Logic

### 7.1 Get the remote digest

```bash
doctl registry repository list-tags <repository> --output json
```
- Parse the JSON, find the entry whose `tag` equals the tracked tag, and read `manifest_digest`.
- If it is missing, return `502 registry_error`.
- Run with `subprocess.run([...], shell=False, timeout=30, capture_output=True)`.

### 7.2 Get the deployed digest

1. `docker inspect <container_name> --format '{{.Image}}'` returns the local image ID. If the container does not exist, the deployed digest is `null` and the app is treated as never deployed. This triggers a deploy.
2. `docker image inspect <image_id> --format '{{json .RepoDigests}}'`. Pick the entry that starts with `registry.digitalocean.com/<registry>/<repository>@` and take the part after `@`.
3. Fallback: each deploy writes the digest to a state file (`/var/lib/deploy-hook/<app>.json`). This file is used only if `RepoDigests` has no match.

### 7.3 Compare

If `remote == deployed` and `force` is false, return `up_to_date`. Otherwise, deploy.

### 7.4 Deploy (replace the container)

1. **Login**: `doctl registry login --expiry-seconds 600`. This writes short-lived Docker credentials.
2. **Pull by digest**: `docker pull registry.digitalocean.com/<registry>/<repo>@<remote_digest>`. Pulling by digest instead of by tag prevents a race if a new push lands mid-deploy.
3. **Stage the old container**: if `<container_name>` exists, `docker stop --time 20 <name>` and then `docker rename <name> <name>-previous-<timestamp>`. First remove any leftover `*-previous-*` container.
4. **Run the new container**: `docker run -d --name <name> --restart <policy> [ports/env_file/volumes/network/labels/extra_args] <image@digest>`. Add the labels `deploy-hook.app=<app>`, `deploy-hook.digest=<digest>`, and `deploy-hook.commit=<sha>`.
5. **Health check**: depends on `health_check.type`.
   - `http`: GET `http://127.0.0.1:<port><path>` until it returns 2xx or `timeout_seconds` passes.
   - `running`: the container state is `running` and has not restarted for `timeout_seconds`.
   - `none`: skip.
6. **On success**: `docker rm <name>-previous-*`, write the state file, and optionally `docker image prune` for images of this repo older than the last N (configurable, default keep 2).
7. **On failure (rollback)**: capture the last 50 lines of `docker logs` for the server log only. Then `docker rm -f <name>`, rename the previous container back, and `docker start` it. Return `500 deploy_failed` with `rolled_back: true/false`.

Note: there is a short downtime between steps 3 and 5 because both containers bind the same host port. Zero-downtime (blue/green behind a reverse proxy) is out of scope for v1.

### 7.5 Concurrency and timeouts

- Each app has its own lock (a file lock in `/var/lib/deploy-hook/locks/<app>.lock` via `fcntl.flock`). This works across gunicorn workers. If the lock is already held, return `409 deploy_in_progress` immediately.
- The whole operation is capped at `deploy_timeout_seconds`. Every subprocess has its own timeout. If the cap is hit, attempt a rollback and return `504`.
- The request is synchronous, so the GitHub workflow sees the real result. The gunicorn worker timeout must be longer than the maximum `deploy_timeout_seconds`.

## 8. Security Requirements

- All external commands run with argument lists and `shell=False`. User input (`app_name`) is only ever used as a config lookup key. It is never passed to a command.
- Runs behind a TLS-terminating reverse proxy (Caddy or nginx). Flask/gunicorn listens on `127.0.0.1` only.
- The process runs as a dedicated user `deploy-hook` that is in the `docker` group. This is effectively root on the host, which is why the strict token and allow-list rules matter.
- The DigitalOcean token is scoped as narrowly as possible (registry read).
- Secrets are never echoed in responses or logs. Captured stderr is redacted before it is logged.

## 9. Logging and Observability

- Structured JSON logs to stdout (journald), with fields `request_id`, `app`, `commit_sha`, `step`, `digest`, `duration_ms`, and `outcome`.
- Every deploy attempt is appended to `/var/lib/deploy-hook/history/<app>.jsonl`, the audit trail.
- Optional: a webhook or Slack notification when a deploy fails.

## 10. GitHub Actions Integration

Repository secrets: `DIGITALOCEAN_ACCESS_TOKEN`, `DEPLOY_HOOK_URL`, `DEPLOY_HOOK_TOKEN`.

```yaml
name: Build and Deploy
on:
  push:
    branches: [main]

jobs:
  build-deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: digitalocean/action-doctl@v2
        with:
          token: ${{ secrets.DIGITALOCEAN_ACCESS_TOKEN }}
      - run: doctl registry login --expiry-seconds 600
      - id: push
        uses: docker/build-push-action@v6
        with:
          push: true
          tags: registry.digitalocean.com/acme/my-api:latest
      - name: Trigger deploy
        run: |
          curl --fail-with-body -sS -X POST \
            -H "Authorization: Bearer ${{ secrets.DEPLOY_HOOK_TOKEN }}" \
            -H "Content-Type: application/json" \
            -d '{"expected_digest":"${{ steps.push.outputs.digest }}","commit_sha":"${{ github.sha }}"}' \
            --max-time 360 \
            "${{ secrets.DEPLOY_HOOK_URL }}/deploy/my-api"
```

- `concurrency: deploy-my-api` at the workflow level is recommended, so pushes deploy in order.
- The workflow fails if the response is non-2xx.

## 11. Project Layout

```
deploy-hook/
├── deploy_hook/
│   ├── __init__.py        # create_app() factory
│   ├── config.py          # env + apps.yaml loading/validation
│   ├── auth.py            # bearer token decorator
│   ├── routes.py          # /deploy, /healthz, /status
│   ├── registry.py        # doctl wrapper (remote digest)
│   ├── docker_ops.py      # inspect/pull/run/stop/rename/rollback
│   ├── deployer.py        # orchestration, health checks, rollback
│   ├── state.py           # state files, history, file locks
│   ├── logging_setup.py   # JSON log formatter
│   ├── cli.py             # `deploy-hook check-config`
│   └── runner.py          # subprocess helper (timeouts, redaction)
├── tests/
├── deploy/
│   ├── deploy-hook.service      # systemd unit (gunicorn)
│   ├── deploy-hook.env.example  # EnvironmentFile template
│   └── apps.example.yaml
├── pyproject.toml
└── README.md
```

**Stack**: Python 3.13+, Flask 3, gunicorn, PyYAML, pydantic, pytest. The host needs `doctl` and the Docker CLI on its `PATH`.

**Run**: `gunicorn -w 2 -b 127.0.0.1:8080 --timeout 420 'deploy_hook:create_app()'`.

### 11.1 systemd service

The daemon runs as a systemd service defined in [deploy/deploy-hook.service](deploy/deploy-hook.service).

| Item | Value |
|---|---|
| Install location | `/opt/deploy-hook`, with a virtualenv at `/opt/deploy-hook/.venv` |
| Service user | `deploy-hook` (system user, no login shell), plus the `docker` supplementary group |
| Config | `/etc/deploy-hook/apps.yaml` and `/etc/deploy-hook/deploy-hook.env` (template: [deploy/deploy-hook.env.example](deploy/deploy-hook.env.example)). Both owned by `root:deploy-hook`, mode `0640`. |
| State | `/var/lib/deploy-hook` (`StateDirectory`): locks, history, state files, plus the `doctl` and Docker credentials (`HOME` and `DOCKER_CONFIG` point here). |
| Ordering | Starts after `docker.service` and requires it. |
| Readiness | `Type=notify`. Gunicorn signals ready once it is listening. |
| Reload | `systemctl reload deploy-hook` sends SIGHUP. Gunicorn restarts its workers, which reloads `apps.yaml`. |
| Stop | `--graceful-timeout 360` and `TimeoutStopSec=400` let a running deploy finish before the process is killed. |
| Restart | `Restart=on-failure`, `RestartSec=5`. |
| Hardening | `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, no capabilities, restricted address families. Write access is limited to the state directory. Docker socket access still lets the process control the host, so these settings protect against the Python process itself, not against Docker. |
| Logs | stdout/stderr go to journald: `journalctl -u deploy-hook -f`. |

Install:

```bash
sudo useradd --system --home /var/lib/deploy-hook --shell /usr/sbin/nologin deploy-hook
sudo usermod -aG docker deploy-hook
sudo install -d -o root -g deploy-hook -m 0750 /etc/deploy-hook
sudo install -o root -g deploy-hook -m 0640 deploy/deploy-hook.env.example /etc/deploy-hook/deploy-hook.env
sudo install -o root -g deploy-hook -m 0640 deploy/apps.example.yaml /etc/deploy-hook/apps.yaml
sudo install -m 0644 deploy/deploy-hook.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now deploy-hook
```

If any app's `deploy_timeout_seconds` is raised, raise gunicorn's `--timeout`, `--graceful-timeout`, and `TimeoutStopSec` to match.

## 12. Testing

- **Unit**: auth (missing, malformed, wrong, and correct token; per-app token), `app_name` validation, config validation, `doctl` JSON parsing, `RepoDigests` matching, the compare/decide logic, and rollback paths. `runner.py` is mocked in all of these.
- **Integration (optional, CI)**: a local Docker daemon plus a stubbed `doctl` script on `PATH` that returns fixture JSON. Deploy a tiny HTTP image and check that replacement and rollback work.
- **Acceptance**:
  - The same digest returns `up_to_date` with no Docker changes.
  - A new digest replaces the container, and the new container carries the new digest label.
  - A failing health check restores the previous container.
  - Two concurrent calls return one `deployed` (or `up_to_date`) and one `409`.

## 13. Open Questions

1. Should apps be defined with `docker run` parameters (as above) or with a Docker Compose file per app (`docker compose up -d` with the image pinned by digest)?
2. Is the short downtime during replacement acceptable, or is blue/green behind the reverse proxy needed?
3. Should deploys run asynchronously (return `202` plus a status URL) if some apps take longer than about 5 minutes to become healthy?
4. Is a single global token enough, or are per-app tokens needed?
5. How many old images should be kept locally for manual rollback?
