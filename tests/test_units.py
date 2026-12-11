import textwrap

import pytest

from deploy_hook.config import ConfigError, load_settings
from deploy_hook.docker_ops import build_run_args
from deploy_hook.registry import RegistryError, parse_tag_digest
from deploy_hook.runner import Redactor, Runner

from .conftest import D1, D2


def write(env, yaml_text):
    with open(env["DEPLOY_HOOK_CONFIG"], "w") as fh:
        fh.write(textwrap.dedent(yaml_text))


@pytest.mark.parametrize("key,value", [
    ("DEPLOY_HOOK_TOKEN", "short"),
    ("DIGITALOCEAN_ACCESS_TOKEN", ""),
    ("DOCR_REGISTRY", "Bad Name"),
    ("DEPLOY_HOOK_LOG_LEVEL", "LOUD"),
])
def test_env_validation(env, key, value):
    env[key] = value
    with pytest.raises(ConfigError):
        load_settings(env)


def test_missing_per_app_token(env):
    del env["DEPLOY_TOKEN_SECURE"]
    with pytest.raises(ConfigError, match="DEPLOY_TOKEN_SECURE"):
        load_settings(env)


def test_defaults_merge(settings):
    app = settings.apps["my-api"]
    assert app.container_name == "my-api"
    assert app.health_check.type == "http"
    assert app.health_check.timeout_seconds == 4  # from defaults
    assert settings.apps["secure-app"].health_check.type == "running"


@pytest.mark.parametrize("snippet", [
    "extra_args: ['--privileged']",
    "extra_args: ['--pid=host']",
    "extra_args: ['--user']",
    "extra_args: ['-v', '/:/host']",
    "volumes: ['/:/host']",
    "volumes: ['/var/run:/sock']",
    "volumes: ['/var/run/docker.sock:/var/run/docker.sock']",
    "volumes: ['/etc:/etc']",
    "volumes: ['/proc/1:/x']",
    "volumes: ['/var/lib/../lib/docker:/x']",
    "network: host",
    "labels: {deploy-hook.digest: x}",
    "ports: ['8000; rm -rf /']",
    "restart_policy: sometimes",
    "health_check: {type: http}",
    "unknown_key: 1",
])
def test_rejects_unsafe_app_config(env, snippet):
    write(env, f"""
        apps:
          x:
            repository: x
            {snippet}
    """)
    with pytest.raises(ConfigError):
        load_settings(env)


def test_duplicate_container_name(env):
    write(env, """
        apps:
          a: {repository: a, container_name: shared}
          b: {repository: b, container_name: shared}
    """)
    with pytest.raises(ConfigError, match="already used"):
        load_settings(env)


def test_invalid_yaml_and_empty(env):
    write(env, "apps: [")
    with pytest.raises(ConfigError):
        load_settings(env)
    write(env, "apps: {}")
    with pytest.raises(ConfigError):
        load_settings(env)


def test_allowed_extra_args(env):
    write(env, """
        apps:
          x:
            repository: x
            extra_args: ['--init', '--memory=512m', '--env=FOO=bar']
            volumes: ['/srv/x:/data:ro', 'named-vol:/cache']
    """)
    assert load_settings(env).apps["x"].extra_args == ["--init", "--memory=512m", "--env=FOO=bar"]


def test_parse_tag_digest():
    out = f'[{{"tag":"dev","manifest_digest":"{D2}"}},{{"tag":"latest","manifest_digest":"{D1}"}}]'
    assert parse_tag_digest(out, "latest") == D1
    assert parse_tag_digest(out, "missing") is None
    with pytest.raises(RegistryError):
        parse_tag_digest("nope", "latest")
    with pytest.raises(RegistryError):
        parse_tag_digest('[{"tag":"latest","manifest_digest":"bad"}]', "latest")


def test_build_run_args(settings):
    app = settings.apps["my-api"]
    args = build_run_args(app, "img@" + D1, {"deploy-hook.app": "my-api"})
    assert args[:4] == ["docker", "run", "--detach", "--name"]
    assert ["--publish", "127.0.0.1:8001:8000"] == args[args.index("--publish"):args.index("--publish") + 2]
    assert "deploy-hook.app=my-api" in args
    assert args[-1] == "img@" + D1


def test_redactor():
    r = Redactor(["supersecretvalue"])
    text = r('x supersecretvalue dop_v1_abc123 Bearer tok123 {"password":"hunter2"}')
    assert "supersecretvalue" not in text and "dop_v1_abc" not in text
    assert "tok123" not in text and "hunter2" not in text


def test_runner_real_subprocess():
    runner = Runner()
    assert runner.run(["true"], timeout=5).ok
    res = runner.run(["false"], timeout=5, check=False)
    assert res.returncode != 0
    assert runner.run(["definitely-not-a-command-xyz"], timeout=5, check=False).returncode == 127
