"""Subprocess helper with timeouts, deadlines, and output redaction."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, Sequence

log = logging.getLogger("deploy_hook.runner")


class DeadlineExceeded(Exception):
    """The overall operation ran past its time budget."""


class Deadline:
    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return self._end - self._clock()

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0

    def check(self) -> None:
        if self.expired:
            raise DeadlineExceeded("operation exceeded its time budget")

    def timeout(self, cap: float) -> float:
        """Timeout for the next step: the smaller of ``cap`` and the time left."""
        self.check()
        return min(cap, self.remaining())


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class CommandError(Exception):
    def __init__(self, result: CommandResult):
        self.result = result
        super().__init__(f"{' '.join(result.args[:3])} exited with status {result.returncode}")


class CommandTimeout(Exception):
    def __init__(self, args: Sequence[str], timeout: float):
        self.command = tuple(args)
        super().__init__(f"{' '.join(args[:3])} timed out after {timeout:.0f}s")


class Redactor:
    _PATTERNS = (
        (re.compile(r"dop_v1_[A-Za-z0-9]+"), "[REDACTED]"),
        (re.compile(r"(?i)(bearer\s+)\S+"), r"\1[REDACTED]"),
        (re.compile(r'(?i)("?(?:password|passwd|token|secret|auth)"?\s*[:=]\s*"?)[^"\s,}]+'), r"\1[REDACTED]"),
    )

    def __init__(self, secrets: Iterable[str] = ()):
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[REDACTED]")
        for pattern, repl in self._PATTERNS:
            text = pattern.sub(repl, text)
        return text


class Runner:
    """Runs external commands. Never uses a shell."""

    def __init__(self, redactor: Redactor | None = None, env: Mapping[str, str] | None = None):
        self.redact = redactor or Redactor()
        self._env = dict(os.environ if env is None else env)

    def run(self, args: Sequence[str], *, timeout: float, check: bool = True) -> CommandResult:
        argv = [str(a) for a in args]
        log.debug("running command", extra={"fields": {"command": argv[:4]}})
        try:
            proc = subprocess.run(
                argv,
                shell=False,
                capture_output=True,
                text=True,
                timeout=max(timeout, 0.1),
                env=self._env,
                stdin=subprocess.DEVNULL,
            )
            result = CommandResult(tuple(argv), proc.returncode, proc.stdout, proc.stderr)
        except subprocess.TimeoutExpired:
            raise CommandTimeout(argv, timeout) from None
        except FileNotFoundError:
            result = CommandResult(tuple(argv), 127, "", f"{argv[0]}: command not found")

        if not result.ok:
            log.warning(
                "command failed",
                extra={"fields": {
                    "command": argv[:4],
                    "returncode": result.returncode,
                    "stderr": self.redact(result.stderr.strip())[-2000:],
                }},
            )
            if check:
                raise CommandError(result)
        return result
