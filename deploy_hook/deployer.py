"""Deploy orchestration: compare digests, replace container, health check, rollback."""

from __future__ import annotations

import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .config import AppConfig, Settings
from .docker_ops import Docker, DockerError, build_run_args
from .registry import Registry, RegistryError
from .runner import Deadline, DeadlineExceeded
from .state import LockBusy, StateStore

log = logging.getLogger("deploy_hook.deployer")

LOG_TAIL_LINES = 50
ROLLBACK_BUDGET_SECONDS = 90
STATUS_BUDGET_SECONDS = 60


class HealthCheckFailed(Exception):
    pass


@dataclass(frozen=True)
class DeployRequest:
    expected_digest: str | None = None
    commit_sha: str | None = None
    force: bool = False


@dataclass
class DeployResult:
    http_status: int
    body: dict[str, Any]


@dataclass
class _Progress:
    """Tracks what has changed on the host so rollback only undoes those steps."""

    old_exists: bool = False
    old_running: bool = False
    stopped: bool = False
    previous_name: str | None = None
    run_attempted: bool = False
    step: str = "init"
    notes: list[str] = field(default_factory=list)


def http_probe(url: str, timeout: float) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError, ValueError):
        return 0


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Deployer:
    def __init__(
        self,
        settings: Settings,
        docker: Docker,
        registry: Registry,
        state: StateStore,
        probe: Callable[[str, float], int] = http_probe,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.docker = docker
        self.registry = registry
        self.state = state
        self.probe = probe
        self.sleep = sleep
        self.clock = clock

    def _deadline(self, seconds: float) -> Deadline:
        return Deadline(seconds, clock=self.clock)

    # ---- digest lookup -------------------------------------------------

    def deployed_digests(self, app: AppConfig, deadline: Deadline) -> tuple[dict[str, Any] | None, list[str]]:
        """Return the app's container (or None) and the registry digests of its image."""
        container = self.docker.inspect_container(app.container_name, deadline)
        if container is None:
            return None, []
        image_id = container.get("Image") or ""
        prefix = f"{self.settings.image_base(app)}@"
        digests = [d[len(prefix):] for d in self.docker.image_repo_digests(image_id, deadline) if d.startswith(prefix)]
        if not digests:
            saved = self.state.read_state(app.name)
            if saved and saved.get("image_id") == image_id and saved.get("digest"):
                digests = [saved["digest"]]
        return container, digests

    # ---- public entry points -------------------------------------------

    def deploy(self, app: AppConfig, req: DeployRequest, request_id: str) -> DeployResult:
        started = self.clock()
        base = {
            "app": app.name,
            "commit_sha": req.commit_sha,
            "request_id": request_id,
            "rolled_back": False,
        }
        try:
            with self.state.lock(app.name):
                result = self._deploy_locked(app, req, base)
        except LockBusy:
            return DeployResult(409, {**base, "status": "deploy_in_progress",
                                      "error": "a deploy for this app is already running"})

        result.body["duration_ms"] = int((self.clock() - started) * 1000)
        record = {**result.body, "timestamp": _utcnow(), "http_status": result.http_status}
        try:
            self.state.append_history(app.name, record)
        except OSError:
            log.exception("failed to write deploy history", extra={"fields": {"app": app.name}})
        level = logging.INFO if result.http_status < 400 else logging.ERROR
        log.log(level, "deploy finished", extra={"fields": {
            "request_id": request_id, "app": app.name, "commit_sha": req.commit_sha,
            "outcome": result.body["status"], "digest": result.body.get("current_digest"),
            "duration_ms": result.body["duration_ms"], "step": result.body.get("failed_step"),
        }})
        return result

    def status(self, app: AppConfig) -> dict[str, Any]:
        deadline = self._deadline(STATUS_BUDGET_SECONDS)
        body: dict[str, Any] = {"app": app.name, "container_name": app.container_name}
        try:
            container, digests = self.deployed_digests(app, deadline)
            body["deployed_digest"] = digests[0] if digests else None
            state = (container or {}).get("State") or {}
            body["container"] = None if container is None else {
                "status": state.get("Status"),
                "running": state.get("Running"),
                "restart_count": container.get("RestartCount"),
                "started_at": state.get("StartedAt"),
                "labels": {k: v for k, v in ((container.get("Config") or {}).get("Labels") or {}).items()
                           if k.startswith("deploy-hook.")},
            }
        except (DockerError, DeadlineExceeded) as exc:
            body["deployed_digest"] = None
            body["container"] = None
            body["docker_error"] = str(exc)
        try:
            body["remote_digest"] = self.registry.get_digest(app.repository, app.tag, deadline)
        except (RegistryError, DeadlineExceeded) as exc:
            body["remote_digest"] = None
            body["registry_error"] = str(exc)
        if body.get("deployed_digest") and body.get("remote_digest"):
            body["up_to_date"] = body["remote_digest"] in digests
        body["last_deploy"] = self.state.last_history(app.name)
        return body

    # ---- internals -------------------------------------------------------

    def _deploy_locked(self, app: AppConfig, req: DeployRequest, base: dict[str, Any]) -> DeployResult:
        deadline = self._deadline(app.deploy_timeout_seconds)
        image_base = self.settings.image_base(app)

        try:
            remote = self.registry.get_digest(app.repository, app.tag, deadline)
        except RegistryError as exc:
            return DeployResult(502, {**base, "status": "registry_error", "error": str(exc)})
        except DeadlineExceeded:
            return DeployResult(504, {**base, "status": "timeout", "error": "timed out querying the registry"})

        image_ref = f"{image_base}@{remote}"
        base = {**base, "current_digest": remote, "image": image_ref}

        if req.expected_digest and req.expected_digest != remote:
            return DeployResult(409, {
                **base, "status": "digest_mismatch", "previous_digest": None,
                "error": f"registry tag {app.tag!r} points to {remote}, not the expected digest",
            })

        try:
            container, deployed = self.deployed_digests(app, deadline)
        except DockerError as exc:
            return DeployResult(500, {**base, "status": "deploy_failed", "failed_step": "inspect",
                                      "error": str(exc)})
        except DeadlineExceeded:
            return DeployResult(504, {**base, "status": "timeout", "error": "timed out inspecting container"})

        previous = remote if remote in deployed else (deployed[0] if deployed else None)
        base["previous_digest"] = previous
        if remote in deployed and not req.force:
            return DeployResult(200, {**base, "status": "up_to_date"})

        return self._replace(app, req, base, container, image_ref, remote, deadline)

    def _replace(self, app, req, base, container, image_ref, digest, deadline) -> DeployResult:
        name = app.container_name
        progress = _Progress()
        try:
            progress.step = "login"
            self.registry.login(deadline)
            progress.step = "pull"
            self.docker.pull(image_ref, deadline)

            progress.step = "stage"
            for leftover in self.docker.list_container_names(f"{name}-previous-", deadline):
                self.docker.remove(leftover, deadline)
            if container is not None:
                progress.old_exists = True
                progress.old_running = bool((container.get("State") or {}).get("Running"))
                if progress.old_running:
                    # Set before the call: a failed or timed-out stop may still have stopped it.
                    progress.stopped = True
                    self.docker.stop(name, app.stop_timeout_seconds, deadline)
                stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
                previous_name = f"{name}-previous-{stamp}"
                self.docker.rename(name, previous_name, deadline)
                progress.previous_name = previous_name

            progress.step = "run"
            labels = {"deploy-hook.app": app.name, "deploy-hook.digest": digest}
            if req.commit_sha:
                labels["deploy-hook.commit"] = req.commit_sha
            progress.run_attempted = True
            self.docker.run(build_run_args(app, image_ref, labels), deadline)

            progress.step = "health_check"
            self._health_check(app, deadline)
        except RegistryError as exc:
            # Only login can raise here, before the host was changed.
            return DeployResult(502, {**base, "status": "registry_error", "failed_step": progress.step,
                                      "error": str(exc)})
        except DeadlineExceeded:
            rolled_back = self._rollback(app, progress)
            return DeployResult(504, {**base, "status": "timeout", "failed_step": progress.step,
                                      "rolled_back": rolled_back,
                                      "error": f"deploy exceeded {app.deploy_timeout_seconds:.0f}s during {progress.step}"})
        except (DockerError, HealthCheckFailed) as exc:
            rolled_back = self._rollback(app, progress)
            return DeployResult(500, {**base, "status": "deploy_failed", "failed_step": progress.step,
                                      "rolled_back": rolled_back, "error": str(exc)})

        self._finalize(app, progress, digest, req, deadline)
        return DeployResult(200, {**base, "status": "deployed"})

    def _health_check(self, app: AppConfig, deadline: Deadline) -> None:
        hc = app.health_check
        if hc.type == "none":
            return
        end = self.clock() + hc.timeout_seconds
        url = f"http://127.0.0.1:{hc.port}{hc.path}"
        while True:
            container = self.docker.inspect_container(app.container_name, deadline)
            state = (container or {}).get("State") or {}
            if container is None or not state.get("Running") or state.get("Restarting"):
                raise HealthCheckFailed(f"container is not running (status: {state.get('Status', 'missing')})")
            if hc.type == "running":
                if container.get("RestartCount", 0):
                    raise HealthCheckFailed("container restarted during the health check window")
                if self.clock() >= end:
                    return
            elif hc.type == "http":
                status = self.probe(url, max(0.5, min(5.0, deadline.remaining(), end - self.clock())))
                if 200 <= status < 300:
                    return
                if self.clock() >= end:
                    raise HealthCheckFailed(
                        f"health check {hc.path} did not return 2xx within {hc.timeout_seconds:.0f}s"
                        f" (last status: {status or 'no response'})"
                    )
            deadline.check()
            self.sleep(max(0.0, min(hc.interval_seconds, end - self.clock(), deadline.remaining())))

    def _rollback(self, app: AppConfig, progress: _Progress) -> bool:
        """Undo host changes. Returns True if a previous container was restored."""
        name = app.container_name
        deadline = self._deadline(ROLLBACK_BUDGET_SECONDS + app.stop_timeout_seconds)
        fields = {"app": app.name, "failed_step": progress.step}
        try:
            # Only touch `name` once the old container has been moved aside (or never existed);
            # otherwise `name` still refers to the old container.
            if progress.run_attempted and (progress.previous_name or not progress.old_exists):
                tail = self.docker.logs_tail(name, LOG_TAIL_LINES, deadline)
                if tail:
                    log.warning("failed container logs", extra={"fields": {
                        **fields, "logs": self.docker.runner.redact(tail)}})
                self.docker.remove(name, deadline)
            if progress.previous_name:
                self.docker.rename(progress.previous_name, name, deadline)
            if progress.old_exists and progress.stopped:
                self.docker.start(name, deadline)
        except (DockerError, DeadlineExceeded) as exc:
            log.error("rollback failed", extra={"fields": {**fields, "error": str(exc)}})
            return False
        restored = progress.old_exists and (progress.previous_name is not None or progress.stopped)
        if restored:
            log.warning("rolled back to previous container", extra={"fields": fields})
        return restored

    def _finalize(self, app: AppConfig, progress: _Progress, digest: str, req: DeployRequest,
                  deadline: Deadline) -> None:
        """Post-success cleanup. Failures here are logged but do not fail the deploy."""
        cleanup = self._deadline(ROLLBACK_BUDGET_SECONDS)
        fields = {"app": app.name}
        image_id = None
        try:
            if progress.previous_name:
                self.docker.remove(progress.previous_name, cleanup)
            container = self.docker.inspect_container(app.container_name, cleanup)
            image_id = (container or {}).get("Image")
        except (DockerError, DeadlineExceeded) as exc:
            log.warning("cleanup of previous container failed", extra={"fields": {**fields, "error": str(exc)}})

        try:
            self.state.write_state(app.name, {
                "digest": digest, "image_id": image_id, "commit_sha": req.commit_sha,
                "deployed_at": _utcnow(),
            })
        except OSError as exc:
            log.warning("failed to write state file", extra={"fields": {**fields, "error": str(exc)}})

        try:
            self._prune_images(app, image_id, cleanup)
        except (DockerError, DeadlineExceeded) as exc:
            log.warning("image prune failed", extra={"fields": {**fields, "error": str(exc)}})

    def _prune_images(self, app: AppConfig, current_image_id: str | None, deadline: Deadline) -> None:
        ids = self.docker.list_image_ids(self.settings.image_base(app), deadline)
        if len(ids) <= app.keep_images:
            return
        created = self.docker.image_created(ids, deadline)
        ordered = sorted(ids, key=lambda i: created.get(i, ""), reverse=True)
        if current_image_id in ordered:
            ordered.remove(current_image_id)
            ordered.insert(0, current_image_id)
        for image_id in ordered[app.keep_images:]:
            try:
                self.docker.remove_image(image_id, deadline)
            except DockerError:
                # Usually "image is in use"; leave it.
                pass
