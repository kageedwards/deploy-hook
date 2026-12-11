"""deploy-hook: authenticated webhook that redeploys containers from DOCR."""

from __future__ import annotations

import logging

from flask import Flask, Response, g, jsonify
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from .auth import FailureLimiter
from .config import Settings, load_settings
from .deployer import Deployer
from .docker_ops import Docker
from .logging_setup import configure_logging
from .registry import Registry
from .runner import Redactor, Runner
from .state import StateStore

__all__ = ["create_app"]

MAX_BODY_BYTES = 16 * 1024


def create_app(settings: Settings | None = None, runner: Runner | None = None,
               deployer: Deployer | None = None) -> Flask:
    settings = settings or load_settings()
    redactor = Redactor(settings.secrets)
    configure_logging(settings.log_level, redactor)

    runner = runner or Runner(redactor)
    deployer = deployer or Deployer(settings, Docker(runner), Registry(runner), StateStore(settings.state_dir))

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
    app.json.sort_keys = False
    if settings.trusted_proxies:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=settings.trusted_proxies)

    app.extensions["deploy_hook.settings"] = settings
    app.extensions["deploy_hook.deployer"] = deployer
    app.extensions["deploy_hook.limiter"] = FailureLimiter()

    from .routes import bp
    app.register_blueprint(bp)

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException) -> Response:
        resp = jsonify({"status": "error", "error": exc.description, "request_id": g.get("request_id")})
        resp.status_code = exc.code or 500
        return resp

    @app.errorhandler(Exception)
    def _unhandled(exc: Exception) -> Response:
        logging.getLogger("deploy_hook").exception(
            "unhandled error", extra={"fields": {"request_id": g.get("request_id")}})
        resp = jsonify({"status": "error", "error": "internal server error", "request_id": g.get("request_id")})
        resp.status_code = 500
        return resp

    logging.getLogger("deploy_hook").info(
        "deploy-hook started",
        extra={"fields": {"apps": sorted(settings.apps), "config": str(settings.config_path)}},
    )
    return app
