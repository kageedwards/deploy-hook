"""Bearer token authentication with failed-attempt rate limiting."""

from __future__ import annotations

import functools
import hmac
import threading
import time
from collections import defaultdict, deque
from typing import Callable

from flask import current_app, g, request

from .config import APP_NAME_RE, Settings


class FailureLimiter:
    """Per-IP sliding window of failed auth attempts (per worker process)."""

    def __init__(self, limit: int = 10, window_seconds: float = 60, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, ip: str, now: float) -> deque[float]:
        hits = self._hits[ip]
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if not hits:
            del self._hits[ip]
        return hits

    def blocked(self, ip: str) -> bool:
        with self._lock:
            return len(self._prune(ip, self.clock())) >= self.limit

    def record(self, ip: str) -> None:
        with self._lock:
            now = self.clock()
            self._prune(ip, now)
            self._hits[ip].append(now)


def _bearer_token() -> str | None:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def expected_token(settings: Settings, app_name: str) -> str:
    """Per-app token if configured, otherwise the global token."""
    app = settings.apps.get(app_name)
    if app is not None and app.token is not None:
        return app.token.get_secret_value()
    return settings.token


def require_token(view: Callable) -> Callable:
    """Validates app_name format, then the Bearer token. Runs before any app lookup."""

    @functools.wraps(view)
    def wrapper(app_name: str, *args, **kwargs):
        from .routes import error_response

        if not APP_NAME_RE.match(app_name):
            return error_response(400, "invalid_request", "invalid app name", app_name=None)

        limiter: FailureLimiter = current_app.extensions["deploy_hook.limiter"]
        ip = request.remote_addr or "unknown"
        if limiter.blocked(ip):
            resp = error_response(429, "rate_limited", "too many failed authentication attempts", app_name)
            resp.headers["Retry-After"] = str(int(limiter.window))
            return resp

        settings: Settings = current_app.extensions["deploy_hook.settings"]
        token = _bearer_token()
        expected = expected_token(settings, app_name)
        if token is None or not hmac.compare_digest(token.encode(), expected.encode()):
            limiter.record(ip)
            resp = error_response(401, "unauthorized", "missing or invalid bearer token", app_name)
            resp.headers["WWW-Authenticate"] = 'Bearer realm="deploy-hook"'
            return resp

        g.authenticated = True
        return view(app_name, *args, **kwargs)

    return wrapper
