"""Per-app state files, deploy history, and cross-process locks."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections import deque
from pathlib import Path
from typing import Any


class LockBusy(Exception):
    pass


class AppLock:
    """Non-blocking exclusive flock; works across gunicorn workers and threads."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def __enter__(self) -> "AppLock":
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            raise LockBusy(str(self.path)) from None
        self._fh = fh
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None


class StateStore:
    def __init__(self, state_dir: Path):
        self.root = state_dir
        self.locks = state_dir / "locks"
        self.history = state_dir / "history"
        for d in (self.root, self.locks, self.history):
            d.mkdir(parents=True, exist_ok=True)

    def lock(self, app: str) -> AppLock:
        return AppLock(self.locks / f"{app}.lock")

    def read_state(self, app: str) -> dict[str, Any] | None:
        try:
            data = json.loads((self.root / f"{app}.json").read_text())
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def write_state(self, app: str, data: dict[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=f".{app}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.root / f"{app}.json")
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def append_history(self, app: str, record: dict[str, Any]) -> None:
        with open(self.history / f"{app}.jsonl", "a") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    def last_history(self, app: str) -> dict[str, Any] | None:
        try:
            with open(self.history / f"{app}.jsonl") as fh:
                last = deque(fh, maxlen=1)
        except OSError:
            return None
        if not last:
            return None
        try:
            return json.loads(last[0])
        except json.JSONDecodeError:
            return None
