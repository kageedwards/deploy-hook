"""HTTP routes: /deploy/<app>, /status/<app>, /healthz."""

from __future__ import annotations

import re
import uuid

from flask import Blueprint, Response, current_app, g, jsonify, request

from .auth import require_token
from .config import Settings
from .deployer import Deployer, DeployRequest
from .registry import DIGEST_RE

bp = Blueprint("deploy_hook", __name__)

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
BODY_KEYS = {"expected_digest", "commit_sha", "force"}


@bp.before_app_request
def _assign_request_id() -> None:
    incoming = request.headers.get("X-Request-ID", "")
    g.request_id = incoming if REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex


@bp.after_app_request
def _echo_request_id(resp: Response) -> Response:
    resp.headers["X-Request-ID"] = g.get("request_id", "")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def error_response(status: int, code: str, message: str, app_name: str | None) -> Response:
    resp = jsonify({"app": app_name, "status": code, "error": message, "request_id": g.get("request_id")})
    resp.status_code = status
    return resp


def _parse_body() -> DeployRequest | str:
    if not request.get_data(cache=True):
        return DeployRequest()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return "request body must be a JSON object"
    unknown = set(body) - BODY_KEYS
    if unknown:
        return f"unknown fields: {', '.join(sorted(unknown))}"

    expected = body.get("expected_digest")
    if expected is not None and (not isinstance(expected, str) or not DIGEST_RE.match(expected)):
        return "expected_digest must look like sha256:<64 hex chars>"
    commit = body.get("commit_sha")
    if commit is not None and (not isinstance(commit, str) or not COMMIT_SHA_RE.match(commit)):
        return "commit_sha must be a hex git commit SHA"
    force = body.get("force", False)
    if not isinstance(force, bool):
        return "force must be a boolean"
    return DeployRequest(expected_digest=expected or None, commit_sha=commit.lower() if commit else None,
                         force=force)


@bp.post("/deploy/<app_name>")
@require_token
def deploy(app_name: str):
    settings: Settings = current_app.extensions["deploy_hook.settings"]
    deployer: Deployer = current_app.extensions["deploy_hook.deployer"]

    app = settings.apps.get(app_name)
    if app is None:
        return error_response(404, "unknown_app", "app is not managed by deploy-hook", app_name)

    parsed = _parse_body()
    if isinstance(parsed, str):
        return error_response(400, "invalid_request", parsed, app_name)

    result = deployer.deploy(app, parsed, g.request_id)
    resp = jsonify(result.body)
    resp.status_code = result.http_status
    return resp


@bp.get("/status/<app_name>")
@require_token
def status(app_name: str):
    settings: Settings = current_app.extensions["deploy_hook.settings"]
    deployer: Deployer = current_app.extensions["deploy_hook.deployer"]

    app = settings.apps.get(app_name)
    if app is None:
        return error_response(404, "unknown_app", "app is not managed by deploy-hook", app_name)
    return jsonify({**deployer.status(app), "request_id": g.request_id})


@bp.get("/healthz")
def healthz():
    return jsonify({"status": "ok"})
