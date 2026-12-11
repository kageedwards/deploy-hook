"""doctl wrapper for DigitalOcean Container Registry."""

from __future__ import annotations

import json
import re

from .runner import CommandError, CommandTimeout, Deadline, DeadlineExceeded, Runner

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
DOCTL_TIMEOUT = 30


class RegistryError(Exception):
    pass


def parse_tag_digest(stdout: str, tag: str) -> str | None:
    """Find the manifest digest for ``tag`` in ``doctl ... list-tags --output json`` output."""
    try:
        entries = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RegistryError("doctl returned invalid JSON") from exc
    if not isinstance(entries, list):
        raise RegistryError("doctl returned unexpected JSON")
    for entry in entries:
        if isinstance(entry, dict) and entry.get("tag") == tag:
            digest = entry.get("manifest_digest")
            if isinstance(digest, str) and DIGEST_RE.match(digest):
                return digest
            raise RegistryError(f"tag {tag!r} has no valid manifest digest")
    return None


class Registry:
    def __init__(self, runner: Runner):
        self.runner = runner

    def _run(self, args: list[str], deadline: Deadline):
        try:
            return self.runner.run(args, timeout=deadline.timeout(DOCTL_TIMEOUT))
        except CommandTimeout as exc:
            if deadline.expired:
                raise DeadlineExceeded(str(exc)) from None
            raise RegistryError(str(exc)) from None
        except CommandError as exc:
            raise RegistryError(f"doctl failed (exit {exc.result.returncode})") from None

    def get_digest(self, repository: str, tag: str, deadline: Deadline) -> str:
        result = self._run(
            ["doctl", "registry", "repository", "list-tags", repository, "--output", "json"], deadline
        )
        digest = parse_tag_digest(result.stdout, tag)
        if digest is None:
            raise RegistryError(f"tag {tag!r} not found in repository {repository!r}")
        return digest

    def login(self, deadline: Deadline, expiry_seconds: int = 600) -> None:
        self._run(["doctl", "registry", "login", "--expiry-seconds", str(expiry_seconds)], deadline)
