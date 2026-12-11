# deploy-hook

A small Flask API that redeploys a local Docker container when a new image is pushed to DigitalOcean Container Registry. A GitHub Actions workflow builds and pushes the image, then calls `POST /deploy/<app>`. deploy-hook checks the tag's digest with `doctl` and, if it changed, pulls the image, replaces the container, runs a health check, and rolls back on failure.

See [SPEC.md](SPEC.md) for the full design, API, and configuration reference.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

Tests use a fake `docker`/`doctl` host, so neither tool is needed to run them.

## Running locally

```bash
export DEPLOY_HOOK_TOKEN=$(openssl rand -hex 32)
export DIGITALOCEAN_ACCESS_TOKEN=dop_v1_...
export DOCR_REGISTRY=acme
export DEPLOY_HOOK_CONFIG=deploy/apps.example.yaml
export DEPLOY_HOOK_STATE_DIR=./state
export DEPLOY_HOOK_TRUSTED_PROXIES=0

.venv/bin/deploy-hook check-config
.venv/bin/gunicorn -w 2 -b 127.0.0.1:8080 --timeout 420 'deploy_hook:create_app()'
```

```bash
curl -X POST -H "Authorization: Bearer $DEPLOY_HOOK_TOKEN" http://127.0.0.1:8080/deploy/my-api
curl -H "Authorization: Bearer $DEPLOY_HOOK_TOKEN" http://127.0.0.1:8080/status/my-api
```

## Production install

Install the code to `/opt/deploy-hook`, then:

```bash
sudo python3 -m venv /opt/deploy-hook/.venv
sudo /opt/deploy-hook/.venv/bin/pip install /opt/deploy-hook
```

Then follow the systemd steps in [SPEC.md §11.1](SPEC.md#111-systemd-service). The host needs `doctl` and the Docker CLI in `/usr/local/bin` or `/usr/bin`.
