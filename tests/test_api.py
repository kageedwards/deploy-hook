import threading

import pytest

from deploy_hook import create_app

from .conftest import APP_TOKEN, D1, D2, D3, TOKEN, auth


def test_healthz_no_auth(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json == {"status": "ok"}


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Basic abc"},
    {"Authorization": "Bearer"},
    {"Authorization": "Bearer wrong"},
    {"Authorization": f"Bearer {TOKEN}x"},
])
def test_rejects_bad_tokens(client, host, headers):
    r = client.post("/deploy/my-api", headers=headers)
    assert r.status_code == 401
    assert r.json["status"] == "unauthorized"
    assert r.headers["WWW-Authenticate"].startswith("Bearer")
    assert host.calls == []


def test_invalid_app_name(client):
    r = client.post("/deploy/Bad.Name", headers=auth())
    assert r.status_code == 400 and r.json["status"] == "invalid_request"


def test_unknown_app_requires_auth_first(client):
    assert client.post("/deploy/nope").status_code == 401
    r = client.post("/deploy/nope", headers=auth())
    assert r.status_code == 404 and r.json["status"] == "unknown_app"


def test_per_app_token_only(client, host):
    assert client.post("/deploy/secure-app", headers=auth(TOKEN)).status_code == 401
    r = client.post("/deploy/secure-app", headers=auth(APP_TOKEN))
    assert r.status_code == 200
    # The per-app token does not work for other apps.
    assert client.post("/deploy/my-api", headers=auth(APP_TOKEN)).status_code == 401


def test_rate_limit_after_failures(client):
    for _ in range(10):
        assert client.post("/deploy/my-api", headers=auth("bad")).status_code == 401
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 429 and "Retry-After" in r.headers


@pytest.mark.parametrize("body", [
    "not json",
    "[1]",
    '{"force": "yes"}',
    '{"expected_digest": "abc"}',
    '{"commit_sha": "zzz"}',
    '{"surprise": 1}',
])
def test_bad_body(client, body):
    r = client.post("/deploy/my-api", headers={**auth(), "Content-Type": "application/json"}, data=body)
    assert r.status_code == 400 and r.json["status"] == "invalid_request"


def test_up_to_date(client, host):
    host.deploy_existing(D1)
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 200
    assert r.json["status"] == "up_to_date"
    assert r.json["previous_digest"] == D1 == r.json["current_digest"]
    assert not host.docker_calls("pull") and not host.docker_calls("run")


def test_deploys_new_digest(client, host, probe):
    host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    r = client.post("/deploy/my-api", headers=auth(), json={"commit_sha": "ABCDEF1", "expected_digest": D2})
    assert r.status_code == 200, r.json
    body = r.json
    assert body["status"] == "deployed"
    assert body["previous_digest"] == D1 and body["current_digest"] == D2
    assert body["image"].endswith(f"my-api@{D2}")
    assert body["commit_sha"] == "abcdef1" and body["rolled_back"] is False
    assert "duration_ms" in body and body["request_id"] == r.headers["X-Request-ID"]

    new = host.containers["my-api"]
    assert new.labels["deploy-hook.digest"] == D2
    assert new.labels["deploy-hook.commit"] == "abcdef1"
    assert [n for n in host.containers if "previous" in n] == []
    assert probe.calls >= 1
    pull = host.docker_calls("pull")[0]
    assert pull[-1].endswith(f"@{D2}")


def test_first_deploy_when_no_container(client, host):
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 200 and r.json["status"] == "deployed"
    assert r.json["previous_digest"] is None
    assert not host.docker_calls("stop")


def test_force_redeploys_same_digest(client, host):
    host.deploy_existing(D1)
    r = client.post("/deploy/my-api", headers=auth(), json={"force": True})
    assert r.status_code == 200 and r.json["status"] == "deployed"


def test_digest_mismatch(client, host):
    host.deploy_existing(D1)
    r = client.post("/deploy/my-api", headers=auth(), json={"expected_digest": D3})
    assert r.status_code == 409 and r.json["status"] == "digest_mismatch"
    assert not host.docker_calls("pull")


def test_registry_missing_tag(client, host):
    host.tags["my-api"] = {}
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 502 and r.json["status"] == "registry_error"


def test_registry_doctl_failure(client, host):
    host.fail["doctl registry repository"] = 1
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 502
    assert "simulated" not in r.json["error"]


def test_failed_health_check_rolls_back(client, host, probe):
    old = host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    probe.status = 503
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 500
    assert r.json["status"] == "deploy_failed"
    assert r.json["failed_step"] == "health_check"
    assert r.json["rolled_back"] is True
    restored = host.containers["my-api"]
    assert restored is old and restored.running and restored.image_id == old.image_id
    assert list(host.containers) == ["my-api"]


def test_crashing_container_rolls_back(client, host):
    old = host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    host.run_crashes = True
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 500 and r.json["rolled_back"] is True
    assert host.containers["my-api"] is old and old.running


def test_pull_failure_leaves_container_untouched(client, host):
    old = host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    host.fail["docker pull"] = 1
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 500 and r.json["failed_step"] == "pull"
    assert r.json["rolled_back"] is False
    assert host.containers["my-api"] is old and old.running
    assert not host.docker_calls("stop")


def test_run_failure_restores_previous(client, host):
    old = host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    host.fail["docker run"] = 125
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 500 and r.json["failed_step"] == "run" and r.json["rolled_back"] is True
    assert host.containers["my-api"] is old and old.running


def test_timeout_returns_504_and_rolls_back(client, host, settings, probe):
    old = host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    probe.status = 503
    settings.apps["my-api"].deploy_timeout_seconds = 2
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 504 and r.json["status"] == "timeout"
    assert r.json["rolled_back"] is True
    assert host.containers["my-api"] is old and old.running


def test_concurrent_deploy_returns_409(settings, deployer, host):
    host.tags["my-api"]["latest"] = D2
    started, release = threading.Event(), threading.Event()
    original = host.run

    def slow_run(args, **kw):
        if args[:2] == ["docker", "pull"]:
            started.set()
            release.wait(5)
        return original(args, **kw)

    host.run = slow_run
    app = create_app(settings=settings, deployer=deployer)
    results = {}

    def first():
        results["a"] = app.test_client().post("/deploy/my-api", headers=auth())

    t = threading.Thread(target=first)
    t.start()
    assert started.wait(5)
    results["b"] = app.test_client().post("/deploy/my-api", headers=auth())
    release.set()
    t.join(5)
    assert results["b"].status_code == 409 and results["b"].json["status"] == "deploy_in_progress"
    assert results["a"].status_code == 200 and results["a"].json["status"] == "deployed"


def test_state_file_fallback_when_no_repo_digests(client, host, deployer):
    c = host.deploy_existing(D1)
    host.images[c.image_id] = []
    deployer.state.write_state("my-api", {"digest": D1, "image_id": c.image_id})
    r = client.post("/deploy/my-api", headers=auth())
    assert r.json["status"] == "up_to_date"


def test_history_written(client, host, deployer):
    client.post("/deploy/my-api", headers=auth())
    last = deployer.state.last_history("my-api")
    assert last["status"] == "deployed" and last["http_status"] == 200


def test_status_endpoint(client, host):
    host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    assert client.get("/status/my-api").status_code == 401
    r = client.get("/status/my-api", headers=auth())
    assert r.status_code == 200
    assert r.json["deployed_digest"] == D1 and r.json["remote_digest"] == D2
    assert r.json["up_to_date"] is False
    assert r.json["container"]["running"] is True
    assert not host.docker_calls("pull")


def test_secrets_never_in_response(client, host):
    host.fail["doctl registry repository"] = 1
    r = client.post("/deploy/my-api", headers=auth())
    text = r.get_data(as_text=True)
    assert TOKEN not in text and "dop_v1" not in text


def test_unhandled_error_is_generic(settings):
    class Boom:
        def deploy(self, *a):
            raise RuntimeError("secret detail")

    app = create_app(settings=settings, deployer=Boom())
    r = app.test_client().post("/deploy/my-api", headers=auth())
    assert r.status_code == 500 and "secret detail" not in r.get_data(as_text=True)


def test_stop_failure_restarts_old_container(client, host):
    old = host.deploy_existing(D1)
    host.tags["my-api"]["latest"] = D2
    original = host.run

    def stop_then_fail(args, **kw):
        if args[:2] == ["docker", "stop"]:
            old.running = False
            host.fail["docker stop"] = 1
        return original(args, **kw)

    host.run = stop_then_fail
    r = client.post("/deploy/my-api", headers=auth())
    assert r.status_code == 500 and r.json["failed_step"] == "stage" and r.json["rolled_back"] is True
    assert host.containers["my-api"] is old and old.running
