"""Docker CLI operations."""

from __future__ import annotations

import json
import re
from typing import Any

from .config import AppConfig
from .runner import CommandError, CommandTimeout, Deadline, DeadlineExceeded, Runner

NOT_FOUND_RE = re.compile(r"no such (container|object|image)", re.IGNORECASE)

INSPECT_TIMEOUT = 30
PULL_TIMEOUT = 900
RUN_TIMEOUT = 120
DEFAULT_TIMEOUT = 60


class DockerError(Exception):
    pass


def build_run_args(app: AppConfig, image_ref: str, labels: dict[str, str]) -> list[str]:
    args = ["docker", "run", "--detach", "--name", app.container_name, "--restart", app.restart_policy]
    for port in app.ports:
        args += ["--publish", port]
    if app.env_file:
        args += ["--env-file", app.env_file]
    for volume in app.volumes:
        args += ["--volume", volume]
    if app.network:
        args += ["--network", app.network]
    for key, value in sorted({**app.labels, **labels}.items()):
        args += ["--label", f"{key}={value}"]
    args += app.extra_args
    args.append(image_ref)
    return args


class Docker:
    def __init__(self, runner: Runner):
        self.runner = runner

    def _run(self, args: list[str], deadline: Deadline, cap: float = DEFAULT_TIMEOUT, check: bool = True):
        try:
            return self.runner.run(["docker", *args], timeout=deadline.timeout(cap), check=check)
        except CommandTimeout as exc:
            if deadline.expired:
                raise DeadlineExceeded(str(exc)) from None
            raise DockerError(str(exc)) from None
        except CommandError as exc:
            raise DockerError(f"docker {args[0]} failed (exit {exc.result.returncode})") from None

    def inspect_container(self, name: str, deadline: Deadline) -> dict[str, Any] | None:
        result = self._run(["inspect", "--type", "container", name], deadline, INSPECT_TIMEOUT, check=False)
        if not result.ok:
            if NOT_FOUND_RE.search(result.stderr):
                return None
            raise DockerError(f"docker inspect failed (exit {result.returncode})")
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            raise DockerError("docker inspect returned invalid JSON") from None
        return data[0] if data else None

    def image_repo_digests(self, image_id: str, deadline: Deadline) -> list[str]:
        result = self._run(
            ["image", "inspect", "--format", "{{json .RepoDigests}}", image_id], deadline, INSPECT_TIMEOUT
        )
        try:
            digests = json.loads(result.stdout.strip() or "null")
        except json.JSONDecodeError:
            raise DockerError("docker image inspect returned invalid JSON") from None
        return [d for d in digests or [] if isinstance(d, str)]

    def pull(self, ref: str, deadline: Deadline) -> None:
        self._run(["pull", "--quiet", ref], deadline, PULL_TIMEOUT)

    def stop(self, name: str, seconds: int, deadline: Deadline) -> None:
        self._run(["stop", "--time", str(seconds), name], deadline, seconds + 30)

    def rename(self, old: str, new: str, deadline: Deadline) -> None:
        self._run(["rename", old, new], deadline)

    def remove(self, name: str, deadline: Deadline) -> None:
        result = self._run(["rm", "--force", name], deadline, check=False)
        if not result.ok and not NOT_FOUND_RE.search(result.stderr):
            raise DockerError(f"docker rm failed (exit {result.returncode})")

    def start(self, name: str, deadline: Deadline) -> None:
        self._run(["start", name], deadline)

    def run(self, args: list[str], deadline: Deadline) -> str:
        if args[:2] != ["docker", "run"]:
            raise ValueError("expected a 'docker run' argument list")
        return self._run(args[1:], deadline, RUN_TIMEOUT).stdout.strip()

    def logs_tail(self, name: str, lines: int, deadline: Deadline) -> str:
        result = self._run(["logs", "--tail", str(lines), name], deadline, check=False)
        return (result.stdout + result.stderr).strip()

    def list_container_names(self, prefix: str, deadline: Deadline) -> list[str]:
        result = self._run(
            ["ps", "--all", "--filter", f"name={prefix}", "--format", "{{.Names}}"], deadline
        )
        return [n for n in result.stdout.split() if n.startswith(prefix)]

    def list_image_ids(self, repository_ref: str, deadline: Deadline) -> list[str]:
        result = self._run(["image", "ls", "--quiet", "--no-trunc", repository_ref], deadline)
        return list(dict.fromkeys(result.stdout.split()))

    def image_created(self, image_ids: list[str], deadline: Deadline) -> dict[str, str]:
        if not image_ids:
            return {}
        result = self._run(
            ["image", "inspect", "--format", "{{.Id}} {{.Created}}", *image_ids], deadline, INSPECT_TIMEOUT
        )
        created = {}
        for line in result.stdout.splitlines():
            image_id, _, ts = line.strip().partition(" ")
            if image_id:
                created[image_id] = ts
        return created

    def remove_image(self, image_id: str, deadline: Deadline) -> None:
        self._run(["image", "rm", image_id], deadline)
