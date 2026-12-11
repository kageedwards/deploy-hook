from __future__ import annotations

import json
import textwrap
from dataclasses import dataclass, field

import pytest

from deploy_hook import create_app
from deploy_hook.config import load_settings
from deploy_hook.deployer import Deployer
from deploy_hook.docker_ops import Docker
from deploy_hook.registry import Registry
from deploy_hook.runner import CommandError, CommandResult, Redactor
from deploy_hook.state import StateStore

TOKEN = "t" * 40
APP_TOKEN = "a" * 40
REGISTRY = "acme"
BASE = f"registry.digitalocean.com/{REGISTRY}/my-api"
D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
D3 = "sha256:" + "3" * 64

APPS_YAML = textwrap.dedent("""
    defaults:
      deploy_timeout_seconds: 300
      health_check:
        type: running
        timeout_seconds: 4
        interval_seconds: 1
    apps:
      my-api:
        repository: my-api
        ports: ["127.0.0.1:8001:8000"]
        health_check:
          type: http
          port: 8001
          path: /health
      secure-app:
        repository: secure
        token_env: DEPLOY_TOKEN_SECURE
""")


@dataclass
class FakeContainer:
    name: str
    image_id: str
    running: bool = True
    restart_count: int = 0
    labels: dict = field(default_factory=dict)


class FakeHost:
    """Simulates the doctl and docker CLIs the deployer calls."""

    def __init__(self):
        self.redact = Redactor()
        self.tags: dict[str, dict[str, str]] = {"my-api": {"latest": D1}, "secure": {"latest": D1}}
        self.images: dict[str, list[str]] = {}  # image_id -> RepoDigests
        self.containers: dict[str, FakeContainer] = {}
        self.calls: list[list[str]] = []
        self.fail: dict[str, int] = {}  # command key -> exit code
        self.run_crashes = False  # new container exits immediately
        self.clock_now = 0.0

    # helpers
    def add_image(self, digest: str, repo: str = BASE) -> str:
        image_id = "sha256:img" + digest[-8:]
        self.images[image_id] = [f"{repo}@{digest}"]
        return image_id

    def deploy_existing(self, digest: str, name: str = "my-api") -> FakeContainer:
        c = FakeContainer(name, self.add_image(digest))
        self.containers[name] = c
        return c

    def docker_calls(self, sub: str) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["docker", sub]]

    def _res(self, args, rc=0, out="", err=""):
        return CommandResult(tuple(args), rc, out, err)

    def run(self, args, *, timeout, check=True):
        args = list(args)
        self.calls.append(args)
        res = self._dispatch(args)
        if check and not res.ok:
            raise CommandError(res)
        return res

    def _dispatch(self, a):
        key = " ".join(a[:2]) if a[0] == "docker" else " ".join(a[:3])
        if key in self.fail:
            return self._res(a, self.fail[key], err="simulated failure")
        if a[0] == "doctl":
            if a[1:3] == ["registry", "login"]:
                return self._res(a)
            repo = a[4]
            tags = [{"tag": t, "manifest_digest": d} for t, d in self.tags.get(repo, {}).items()]
            return self._res(a, out=json.dumps(tags))
        sub = a[1]
        if sub == "inspect":
            c = self.containers.get(a[-1])
            if c is None:
                return self._res(a, 1, err=f"Error: No such container: {a[-1]}")
            return self._res(a, out=json.dumps([{
                "Image": c.image_id, "RestartCount": c.restart_count,
                "State": {"Running": c.running, "Restarting": False,
                          "Status": "running" if c.running else "exited"},
                "Config": {"Labels": c.labels},
            }]))
        if sub == "image":
            op = a[2]
            if op == "inspect" and "{{json .RepoDigests}}" in a:
                return self._res(a, out=json.dumps(self.images.get(a[-1], [])))
            if op == "inspect":
                return self._res(a, out="\n".join(f"{i} 2026-01-0{n}" for n, i in enumerate(a[5:], 1)))
            if op == "ls":
                return self._res(a, out="\n".join(self.images))
            if op == "rm":
                if any(c.image_id == a[-1] for c in self.containers.values()):
                    return self._res(a, 1, err="image is in use")
                self.images.pop(a[-1], None)
                return self._res(a)
        if sub == "pull":
            digest = a[-1].split("@")[1]
            self.add_image(digest)
            return self._res(a)
        if sub == "ps":
            prefix = a[a.index("--filter") + 1].split("=", 1)[1]
            return self._res(a, out="\n".join(n for n in self.containers if n.startswith(prefix)))
        if sub == "stop":
            self.containers[a[-1]].running = False
            return self._res(a)
        if sub == "start":
            self.containers[a[-1]].running = True
            return self._res(a)
        if sub == "rename":
            c = self.containers.pop(a[2])
            c.name = a[3]
            self.containers[a[3]] = c
            return self._res(a)
        if sub == "rm":
            if self.containers.pop(a[-1], None) is None:
                return self._res(a, 1, err=f"Error: No such container: {a[-1]}")
            return self._res(a)
        if sub == "logs":
            return self._res(a, out="boom: crashed")
        if sub == "run":
            name = a[a.index("--name") + 1]
            if name in self.containers:
                return self._res(a, 125, err="Conflict. The container name is already in use")
            ref = a[-1]
            image_id = self.add_image(ref.split("@")[1])
            labels = dict(a[i + 1].split("=", 1) for i, x in enumerate(a) if x == "--label")
            self.containers[name] = FakeContainer(name, image_id, running=not self.run_crashes, labels=labels)
            return self._res(a, out="cid123")
        raise AssertionError(f"unexpected command {a}")


@pytest.fixture
def env(tmp_path):
    cfg = tmp_path / "apps.yaml"
    cfg.write_text(APPS_YAML)
    return {
        "DEPLOY_HOOK_TOKEN": TOKEN,
        "DIGITALOCEAN_ACCESS_TOKEN": "dop_v1_secret",
        "DOCR_REGISTRY": REGISTRY,
        "DEPLOY_HOOK_CONFIG": str(cfg),
        "DEPLOY_HOOK_STATE_DIR": str(tmp_path / "state"),
        "DEPLOY_TOKEN_SECURE": APP_TOKEN,
    }


@pytest.fixture
def settings(env):
    return load_settings(env)


@pytest.fixture
def host():
    return FakeHost()


class Probe:
    def __init__(self):
        self.status = 200
        self.calls = 0

    def __call__(self, url, timeout):
        self.calls += 1
        return self.status


@pytest.fixture
def probe():
    return Probe()


@pytest.fixture
def deployer(settings, host, probe):
    def sleep(seconds):
        host.clock_now += seconds

    def clock():
        return host.clock_now

    return Deployer(settings, Docker(host), Registry(host), StateStore(settings.state_dir),
                    probe=probe, sleep=sleep, clock=clock)


@pytest.fixture
def client(settings, deployer):
    app = create_app(settings=settings, deployer=deployer)
    return app.test_client()


def auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}
